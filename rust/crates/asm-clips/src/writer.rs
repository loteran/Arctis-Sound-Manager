//! Writing a cut to an .mkv: the encoded samples go in as they are.

use crate::buffer::{Frame, SECOND, rate};
use crate::feed::{Cutting, VIDEO};
use crate::paths::size;
use crate::sources::{finish_command, loudest, track_title};
use crate::{complaint, find};
use asm_base::{Cmd, Runner};
use gstreamer as gst;
use gstreamer::glib;
use gstreamer::prelude::*;
use gstreamer_app::AppSrc;
use std::path::Path;

/// Stops a pipeline when dropped, however its user leaves.
pub(crate) struct Stopping(pub gst::Pipeline);

impl Drop for Stopping {
    fn drop(&mut self) {
        let _ = self.0.set_state(gst::State::Null);
    }
}

/// The video's format with the rate the frames really came at, which is what
/// players and the export go by.
fn measured_caps(
    caps: &gst::Caps, frames: &[Frame<gst::Buffer>],
) -> Option<(gst::Caps, f64)> {
    let span = frames.last()?.pts - frames.first()?.pts;
    let fps = rate(frames.len(), span);
    if !(1.0..=240.0).contains(&fps) {
        log::debug!("measured {fps:.1} fps — leaving the caps alone");
        return None;
    }
    log::info!("clip video: {fps:.1} fps measured over {:.1}s", span as f64 / SECOND as f64);
    let mut caps = caps.clone();
    let millis = (fps * 1000.0).round_ties_even() as i32;
    caps.make_mut().set("framerate", gst::Fraction::new(millis, 1000));
    Some((caps, fps))
}

/// Writes `cut` to `path`: the video's measured rate (None without one).
pub(crate) fn write_clip(
    path: &Path, cut: &Cutting, formats: &[(String, gst::Caps)],
) -> Result<Option<f64>, String> {
    let err = |what: &'static str| move |e: glib::BoolError| format!("{what}: {e}");
    let writer = Stopping(gst::Pipeline::with_name("clip-writer"));
    let mux = gst::ElementFactory::make("matroskamux").build().map_err(err("no muxer"))?;
    let sink = gst::ElementFactory::make("filesink")
        .property("location", path)
        .build()
        .map_err(err("no file sink"))?;
    writer.0.add_many([&mux, &sink]).map_err(err("clip writer"))?;
    mux.link(&sink).map_err(err("could not link muxer to file"))?;

    let mut video_fps = None;
    let mut sources = Vec::new();
    for (track, frames) in &cut.tracks {
        let mut caps = formats.iter().find(|(t, _)| t == track).map(|(_, c)| c.clone());
        if track == VIDEO
            && let Some((c, fps)) = caps.as_ref().and_then(|c| measured_caps(c, frames))
        {
            caps = Some(c);
            video_fps = Some(fps);
        }
        let src = AppSrc::builder().format(gst::Format::Time).is_live(false).build();
        src.set_caps(caps.as_ref());
        let queue = gst::ElementFactory::make("queue").build().map_err(err("no queue"))?;
        writer.0.add_many([src.upcast_ref(), &queue]).map_err(err("clip writer"))?;
        src.link(&queue).map_err(err("could not link a track"))?;
        let template = if track == VIDEO { "video_%u" } else { "audio_%u" };
        let pad = mux
            .request_pad_simple(template)
            .ok_or_else(|| format!("muxer refused a '{template}' pad for track '{track}'"))?;
        let out = queue.static_pad("src").ok_or("queue without an output")?;
        out.link(&pad).map_err(|e| format!("could not link track '{track}' to the muxer: {e}"))?;
        sources.push((src, track, frames));
    }

    writer.0.set_state(gst::State::Playing).map_err(|e| format!("refused to start: {e}"))?;
    let base = cut.tracks.iter().filter_map(|(_, f)| f.first()).map(|f| f.pts).min().unwrap_or(0);
    for (src, track, frames) in sources {
        for f in frames {
            if let Err(e) = src.push_buffer(stamped(f, base)) {
                log::error!("track '{track}': push rejected ({e}) — clip truncated");
                break;
            }
        }
        let _ = src.end_of_stream();
    }

    let bus = writer.0.bus().ok_or("clip writer without a bus")?;
    let kinds = [gst::MessageType::Eos, gst::MessageType::Error];
    let last = bus.timed_pop_filtered(gst::ClockTime::from_seconds(30), &kinds);
    match last.as_deref().map(gst::MessageRef::view) {
        Some(gst::MessageView::Error(e)) => {
            log::debug!("{}", e.debug().unwrap_or_default());
            Err(e.error().to_string())
        }
        Some(_) => Ok(video_fps),
        None => Err("timed out before the end".into()),
    }
}

/// The frame as the muxer gets it: same bytes, time counted from `base`.
fn stamped(f: &Frame<gst::Buffer>, base: i64) -> gst::Buffer {
    let time = |ns: i64| gst::ClockTime::from_nseconds(ns.max(0) as u64);
    let mut buf = f.payload.clone();
    let b = buf.make_mut(); // a new header over the same memory
    b.set_pts(time(f.pts - base));
    b.set_duration(time(f.duration));
    if !f.keyframe {
        b.set_flags(gst::BufferFlags::DELTA_UNIT);
    }
    buf
}

/// Names the clip's audio tracks and makes the busiest one the default.
/// A clip this fails on is still good.
pub(crate) fn finish(run: &dyn Runner, path: &Path, cut: &Cutting) {
    let audio: Vec<(String, usize)> = cut
        .tracks
        .iter()
        .filter(|(t, _)| t != VIDEO)
        .map(|(t, f)| (t.clone(), f.iter().map(|f| f.payload.size()).sum()))
        .collect();
    let command = find(run, "ffmpeg")
        .and_then(|ff| finish_command(&ff, &path.to_string_lossy(), &audio));
    let Some((argv, temp)) = command else { return };
    let temp = Path::new(&temp);
    let done = match run.run(&Cmd::new(&argv).timeout(60.0)) {
        Ok(r) if r.ok() && size(temp) > 0 => std::fs::rename(temp, path).map_err(|e| e.to_string()),
        Ok(r) => Err(complaint(&r, 200)),
        Err(e) => Err(e.to_string()),
    };
    if let Err(e) = done {
        log::debug!("could not name the clip's tracks: {e}");
        let _ = std::fs::remove_file(temp);
        return;
    }
    let titles: Vec<String> = audio.iter().map(|(t, _)| track_title(t)).collect();
    let default = match titles.len() {
        1 => String::new(),
        _ => format!(" (default: {})", titles[loudest(&audio)]),
    };
    log::info!("clip tracks: {}{default}", titles.join(", "));
}
