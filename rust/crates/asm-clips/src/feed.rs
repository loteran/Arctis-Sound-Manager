//! What the capture pipeline's sinks fill: the rolling buffer and each
//! track's format.

use crate::buffer::{ClipBuffer, Cut, Frame};
use gstreamer as gst;
use std::sync::{Mutex, MutexGuard};
use std::time::Instant;

pub(crate) const VIDEO: &str = "video";

/// A track's encoded data. The bytes are GStreamer's own, held by reference.
pub(crate) type Cutting = Cut<gst::Buffer>;

pub(crate) struct Data {
    pub buffer: ClipBuffer<gst::Buffer>,
    /// Per track: its format, and its first timestamp's distance from the
    /// pipeline's running time.
    formats: Vec<(String, Option<gst::Caps>, i64)>,
    pub last_video: Option<Instant>,
}

/// One pipeline's data. A new pipeline gets a new one, so nothing late from
/// an old one can end up in it.
pub(crate) struct Feed(Mutex<Data>);

impl Feed {
    pub fn new(history_s: f64) -> Self {
        let buffer = ClipBuffer::new(history_s);
        Feed(Mutex::new(Data { buffer, formats: Vec::new(), last_video: None }))
    }

    pub fn lock(&self) -> MutexGuard<'_, Data> {
        self.0.lock().unwrap_or_else(|e| e.into_inner())
    }

    /// Takes in one encoded sample. `running` is the pipeline's running time.
    pub fn push(&self, track: &str, sample: &gst::SampleRef, running: Option<gst::ClockTime>) {
        let Some(buf) = sample.buffer() else { return };
        let running = running.map_or(0, ns);
        let pts = buf.pts().map_or(running, ns);
        let payload = detach(buf);
        let video = track == VIDEO;

        let mut d = self.lock();
        let offset = match d.formats.iter().find(|(t, ..)| t == track) {
            Some((_, _, offset)) => *offset,
            None => {
                // Sources stamp from clocks of their own: put every track on
                // the pipeline's time from where it starts.
                let offset = pts - running;
                if offset != 0 {
                    let s = offset as f64 / 1e9;
                    log::debug!("track {track}: rebasing timestamps by {s:.3}s");
                }
                d.formats.push((track.into(), sample.caps_owned(), offset));
                offset
            }
        };
        if video {
            d.last_video = Some(Instant::now());
        }
        let frame = Frame {
            pts: (pts - offset).max(0),
            duration: buf.duration().map_or(0, ns),
            keyframe: !video || !buf.flags().contains(gst::BufferFlags::DELTA_UNIT),
            payload,
        };
        if let Some(t) = d.buffer.track_mut(track) {
            t.push(frame);
        }
    }

    /// The last `seconds`, and the format of every track.
    pub fn cut(&self, seconds: f64) -> Option<(Cutting, Vec<(String, gst::Caps)>)> {
        let d = self.lock();
        let formats =
            d.formats.iter().filter_map(|(t, c, _)| Some((t.clone(), c.clone()?))).collect();
        Some((d.buffer.take(seconds)?, formats))
    }
}

fn ns(t: gst::ClockTime) -> i64 {
    t.nseconds().min(i64::MAX as u64) as i64
}

/// The sample's bytes alone, for keeping. Its metadata can hold on to the raw
/// picture. A buffer from a pool, or one much larger than what is in it
/// (opusenc takes 4000 bytes for a packet of 350), is copied to its size.
fn detach(buf: &gst::BufferRef) -> gst::Buffer {
    let held: usize = buf.iter_memories().map(|m| m.maxsize()).sum();
    // SAFETY: reading the pool pointer of a buffer we hold a reference to.
    let pooled = unsafe { !(*buf.as_ptr()).pool.is_null() };
    if pooled || held > buf.size() + buf.size() / 2 + 256 {
        let mut bytes = vec![0; buf.size()];
        let _ = buf.copy_to_slice(0, &mut bytes);
        return gst::Buffer::from_slice(bytes);
    }
    let mut out = gst::Buffer::new();
    if let Some(b) = out.get_mut() {
        for m in buf.iter_memories_owned() {
            b.append_memory(m);
        }
    }
    out
}

/// The bytes the feed keeps alive, allocation included.
#[cfg(test)]
pub(crate) fn held_bytes(d: &Data) -> usize {
    let frames = d.buffer.tracks().flat_map(|t| t.frames());
    frames.flat_map(|f| f.payload.iter_memories()).map(|m| m.maxsize()).sum()
}
