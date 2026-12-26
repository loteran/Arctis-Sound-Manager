//! The running capture: opens the source the user chose, records it into the
//! rolling buffer, and saves the last seconds of it on request.
//!
//! Lifecycle: every start and stop opens a new *epoch*. Whatever takes time
//! (the picker, listing sources, starting GStreamer) runs without the lock
//! and gives up when its epoch is over.

use crate::bus::{Cancel, PortalError};
use crate::feed::{Feed, VIDEO};
use crate::paths::size;
use crate::pipeline::{self, default_fps, pick_encoder, portal_source, video_branch};
use crate::screencast::{ScreenCast, portal_available};
use crate::sources::{AudioTrack, capture_stream_properties, resolve_audio_sources, source_ids};
use crate::writer::{Stopping, finish, write_clip};
use crate::{convert_chain, library};
use asm_pw::Tools;
use gstreamer as gst;
use gstreamer::prelude::*;
use gstreamer_app::{AppSink, AppSinkCallbacks};
use std::collections::HashMap;
use std::os::fd::{AsRawFd, OwnedFd};
use std::path::{Path, PathBuf};
use std::sync::{Arc, Condvar, Mutex, MutexGuard, OnceLock, PoisonError, Weak};
use std::time::Duration;

const NO_GSTREAMER: &str =
    "Clip capture needs GStreamer (gst-plugins-base/good/bad, gst-plugin-pipewire).";

/// Longer than PipeWire takes to give up on a server that hangs.
const CLOSE_LIMIT: Duration = Duration::from_secs(40);

/// Names the game playing now, for the file name; `strict`: only a sure one.
pub type GameName = Arc<dyn Fn(bool) -> Option<String> + Send + Sync>;

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum CaptureError {
    /// This machine or desktop cannot, or the user said no.
    Unavailable(String),
    Failed(String),
    /// Stopped or started again before it was up.
    Superseded,
}

impl std::fmt::Display for CaptureError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            CaptureError::Unavailable(m) | CaptureError::Failed(m) => f.write_str(m),
            CaptureError::Superseded => f.write_str("the capture was stopped while starting"),
        }
    }
}
impl std::error::Error for CaptureError {}

impl From<PortalError> for CaptureError {
    fn from(e: PortalError) -> Self {
        match e {
            PortalError::Cancelled => CaptureError::Superseded,
            e => CaptureError::Unavailable(e.to_string()),
        }
    }
}

/// Starts GStreamer; false when it cannot.
pub fn gst_init() -> bool {
    static OK: OnceLock<bool> = OnceLock::new();
    *OK.get_or_init(|| gst::init().inspect_err(|e| log::warn!("GStreamer: {e}")).is_ok())
}

pub fn have_element(name: &str) -> bool {
    gst_init() && gst::ElementFactory::find(name).is_some()
}

/// A pipeline and what it needs to run. Dropping it stops it and ends its
/// watcher. That can take PipeWire half a minute when its server hangs, so
/// the portal session is dropped first.
struct Running {
    pipeline: Stopping,
    /// The PipeWire connection the source reads from.
    _remote: Option<OwnedFd>,
}

impl Drop for Running {
    fn drop(&mut self) {
        let p = &self.pipeline.0;
        let _ = p.set_state(gst::State::Null);
        if let Some(bus) = p.bus() {
            // What is still queued refers to the pipeline, which owns the bus:
            // unread, it would keep both, and the GPU memory, for good.
            bus.set_flushing(true);
            bus.set_flushing(false);
            let _ = bus.post(gst::message::Application::new(gst::Structure::new_empty("stopped")));
        }
    }
}

/// How many pipelines are being taken down, in the whole process.
static CLOSING: (Mutex<usize>, Condvar) = (Mutex::new(0), Condvar::new());

/// Counts as a pipeline being taken down until dropped.
struct Closing;

impl Closing {
    fn new() -> Closing {
        *CLOSING.0.lock().unwrap_or_else(PoisonError::into_inner) += 1;
        Closing
    }

    /// NVIDIA's encoder library crashes the process when that ends while an
    /// encoder is being closed, and did so in tests with several encoders at
    /// once. False when they do not get done.
    fn wait() -> bool {
        let n = CLOSING.0.lock().unwrap_or_else(PoisonError::into_inner);
        let waited = CLOSING.1.wait_timeout_while(n, CLOSE_LIMIT, |n| *n > 0);
        !waited.unwrap_or_else(PoisonError::into_inner).1.timed_out()
    }
}

impl Drop for Closing {
    fn drop(&mut self) {
        *CLOSING.0.lock().unwrap_or_else(PoisonError::into_inner) -= 1;
        CLOSING.1.notify_all();
    }
}

/// A pipeline to take down: by dropping this, without the lock.
struct Retired {
    // Dropped in this order.
    _running: Running,
    _closing: Closing,
}

struct State {
    max_fps: u32,
    window: bool,
    epoch: u64,
    /// Aborts the start in progress.
    starting: Option<Arc<Cancel>>,
    running: Option<Running>,
    cast: Option<ScreenCast>,
    feed: Arc<Feed>,
    /// The colour conversions to try, and the one in use.
    converts: Vec<String>,
    convert: usize,
    tracks: Vec<AudioTrack>,
    source_ids: HashMap<String, i64>,
    /// The stream broke after it had delivered pictures.
    lost: bool,
    /// Why it never delivered any.
    failure: Option<String>,
    last_clip_fps: Option<f64>,
}

impl State {
    /// Counted as closing before the lock is released, so that whoever
    /// starts next waits for it.
    fn retire(&mut self) -> Option<Retired> {
        self.running.take().map(|r| Retired { _running: r, _closing: Closing::new() })
    }
}

struct Inner {
    tools: Arc<Tools>,
    game_name: GameName,
    /// What is being recorded, if known: remembers the picker's choice by it.
    game: Option<String>,
    history_s: f64,
    bitrate_kbps: u32,
    state: Mutex<State>,
}

/// A rolling capture; dropping it stops it.
pub struct Capture(Arc<Inner>);

impl Drop for Capture {
    fn drop(&mut self) {
        self.stop();
    }
}

/// What to build a pipeline from.
struct Plan {
    video: String,
    /// Each track's branch of the pipeline, ending in the sink `audio_<n>`.
    audio: Vec<(AudioTrack, String)>,
    remote: Option<OwnedFd>,
    cast: Option<ScreenCast>,
}

impl Capture {
    /// `fps` None lets the encoder decide.
    pub fn new(
        tools: Arc<Tools>, game_name: GameName, history_s: f64, fps: Option<u32>,
        bitrate_kbps: u32, window: bool, game: Option<String>,
    ) -> Result<Capture, CaptureError> {
        if !gst_init() {
            return Err(CaptureError::Unavailable(NO_GSTREAMER.into()));
        }
        let state = Mutex::new(State {
            max_fps: fps.unwrap_or_else(|| default_fps(have_element)),
            window,
            epoch: 0,
            starting: None,
            running: None,
            cast: None,
            feed: Arc::new(Feed::new(history_s)),
            converts: Vec::new(),
            convert: 0,
            tracks: Vec::new(),
            source_ids: HashMap::new(),
            lost: false,
            failure: None,
            last_clip_fps: None,
        });
        Ok(Capture(Arc::new(Inner { tools, game_name, game, history_s, bitrate_kbps, state })))
    }

    /// Opens the source, asking the user which if it is not known, and
    /// starts recording. Dropping what was recorded, if already running.
    pub fn start(&self) -> Result<(), CaptureError> {
        let claim = self.0.claim(&mut self.0.lock());
        self.0.start(claim)
    }

    /// Stops recording, or starting to. What is buffered can still be saved.
    pub fn stop(&self) {
        let mut st = self.0.lock();
        st.epoch += 1;
        let old = (st.starting.take(), st.cast.take(), st.retire());
        drop(st);
        if let Some(c) = &old.0 {
            c.cancel();
        }
        drop(old);
        // One that was lost may still be closing on its watcher's thread, and
        // the process must not end during that.
        Closing::wait();
    }

    /// Writes the last seconds to `path`, or a new file in the library.
    pub fn save_clip(&self, seconds: f64, path: Option<&Path>) -> Option<PathBuf> {
        let feed = self.0.lock().feed.clone();
        let Some((cut, formats)) = feed.cut(seconds) else {
            log::warn!("nothing buffered yet — clip not saved");
            return None;
        };
        drop(feed);
        let game = (self.0.game_name)(false);
        let path =
            path.map_or_else(|| library::new_clip_path(game.as_deref()), Path::to_path_buf);
        let written = write_clip(&path, &cut, &formats).and_then(|fps| match size(&path) {
            0 => Err("empty file".into()),
            _ => Ok(fps),
        });
        match written {
            Ok(fps) => self.0.lock().last_clip_fps = fps,
            Err(e) => {
                log::error!("could not write the clip {}: {e}", path.display());
                let _ = std::fs::remove_file(&path);
                return None;
            }
        }
        finish(&*self.0.tools.runner, &path, &cut);
        log::info!(
            "clip saved: {} ({:.1}s, {} tracks, {:.1} MB{})",
            path.display(), cut.seconds, cut.tracks.len(), size(&path) as f64 / (1024.0 * 1024.0),
            game.map_or(String::new(), |g| format!(", {g}"))
        );
        Some(path)
    }

    /// Takes effect at the next start.
    pub fn set_window(&self, window: bool) {
        self.0.lock().window = window;
    }

    /// Takes effect at the next start.
    pub fn set_max_fps(&self, fps: u32) {
        let mut st = self.0.lock();
        st.max_fps = fps;
        st.converts.clear(); // they carry the rate
    }

    pub fn max_fps(&self) -> u32 {
        self.0.lock().max_fps
    }

    pub fn is_window(&self) -> bool {
        self.0.lock().window
    }

    /// The seconds of history there are.
    pub fn ready_s(&self) -> f64 {
        self.feed().lock().buffer.ready_s()
    }

    fn feed(&self) -> Arc<Feed> {
        self.0.lock().feed.clone()
    }

    /// The rate over the last 3 seconds.
    pub fn fps(&self) -> f64 {
        let feed = self.feed();
        let d = feed.lock();
        d.buffer.video.as_ref().map_or(0.0, |v| v.rate_hz(3 * crate::buffer::SECOND))
    }

    /// The average rate over everything buffered.
    pub fn buffered_fps(&self) -> f64 {
        let feed = self.feed();
        let d = feed.lock();
        d.buffer.video.as_ref().map_or(0.0, |v| v.average_hz())
    }

    /// Seconds since the last picture; 0 while there was none yet.
    pub fn video_stalled_s(&self) -> f64 {
        let feed = {
            let st = self.0.lock();
            if st.running.is_none() {
                return 0.0;
            }
            st.feed.clone()
        };
        let last = feed.lock().last_video;
        last.map_or(0.0, |t| t.elapsed().as_secs_f64())
    }

    /// Whether a stream that had delivered pictures broke or was ended.
    pub fn stream_lost(&self) -> bool {
        let st = self.0.lock();
        st.lost || st.cast.as_ref().is_some_and(|c| !c.is_open())
    }

    /// Why the capture died before its first picture.
    pub fn failure(&self) -> Option<String> {
        self.0.lock().failure.clone()
    }

    /// The rate the last clip saved was measured at.
    pub fn last_clip_fps(&self) -> Option<f64> {
        self.0.lock().last_clip_fps
    }

    /// Where the picture is converted: "GPU", "CPU", "" before a start.
    pub fn video_path_label(&self) -> &'static str {
        let st = self.0.lock();
        match st.converts.get(st.convert) {
            Some(c) if c.starts_with("glupload") => "GPU",
            Some(_) => "CPU",
            None => "",
        }
    }

    pub fn audio_tracks(&self) -> Vec<AudioTrack> {
        self.0.lock().tracks.clone()
    }

    /// Whether a source being recorded was replaced by a new one of the same
    /// name, or is gone.
    pub fn audio_sources_changed(&self) -> bool {
        let known = self.0.lock().source_ids.clone();
        // Could not ask: no reason to drop what is buffered.
        let Some(now) = source_ids(&self.0.tools) else { return false };
        known.iter().any(|(source, id)| now.get(source) != Some(id))
    }

    /// Whether no Sonar channel was there at the start.
    pub fn recording_without_sonar(&self) -> bool {
        !self.0.lock().tracks.iter().any(AudioTrack::is_sonar)
    }
}

/// The right to carry out one start.
struct Claim {
    epoch: u64,
    cancel: Arc<Cancel>,
    /// What the start replaces, to be dropped once the lock is released.
    _old: (Option<ScreenCast>, Option<Retired>),
    superseded: Option<Arc<Cancel>>,
}

impl Inner {
    fn lock(&self) -> MutexGuard<'_, State> {
        self.state.lock().unwrap_or_else(|e| e.into_inner())
    }

    fn claim(&self, st: &mut State) -> Claim {
        st.epoch += 1;
        st.lost = false;
        st.failure = None;
        st.feed = Arc::new(Feed::new(self.history_s));
        let cancel = Arc::new(Cancel::default());
        Claim {
            epoch: st.epoch,
            superseded: st.starting.replace(cancel.clone()),
            cancel,
            _old: (st.cast.take(), st.retire()),
        }
    }

    fn start(self: &Arc<Self>, claim: Claim) -> Result<(), CaptureError> {
        let Claim { epoch, cancel, _old: old, superseded } = claim;
        if let Some(c) = superseded {
            c.cancel();
        }
        drop(old);
        let (window, fps) = {
            let st = self.lock();
            (st.window, st.max_fps)
        };
        // Before the user is asked for anything.
        if pick_encoder(have_element, fps, self.bitrate_kbps).is_none() {
            return Err(CaptureError::Unavailable(
                "No usable H.264 encoder (looked for nvh264enc, vah264enc, x264enc).".into(),
            ));
        }
        let cast = match portal_available() {
            Ok(()) => Some(ScreenCast::open(window, self.game.as_deref(), &cancel)?),
            Err(e) => {
                without_portal(window, &e)?;
                None
            }
        };
        self.record(epoch, cast)
    }

    /// Builds and runs the pipeline on an open source.
    fn record(self: &Arc<Self>, epoch: u64, cast: Option<ScreenCast>) -> Result<(), CaptureError> {
        let fps = self.lock().max_fps;
        let (video, remote) = match &cast {
            Some(c) => {
                let fd = c.remote()?;
                log::info!("screencast node {} on fd {}", c.node, fd.as_raw_fd());
                (portal_source(fd.as_raw_fd(), c.node), Some(fd))
            }
            None => {
                let region = pipeline::x11_capture_region(&*self.tools.runner);
                log::info!("no ScreenCast portal — capturing the X screen ({region:?})");
                (pipeline::x11_source(region, fps), None)
            }
        };
        let tracks = resolve_audio_sources(&self.tools);
        let ids = source_ids(&self.tools).unwrap_or_default();
        let names: Vec<&str> = tracks.iter().map(|t| t.name.as_str()).collect();
        log::info!("audio tracks: {}", names.join(", "));
        {
            let mut st = self.lock();
            if st.epoch == epoch {
                st.source_ids = tracks
                    .iter()
                    .filter_map(|t| Some((t.source.clone(), *ids.get(&t.source)?)))
                    .collect();
            }
        }
        let audio =
            tracks.into_iter().enumerate().map(|(i, t)| (t, AudioTrack::branch(i))).collect();
        self.launch(epoch, Plan { video, audio, remote, cast })
    }

    fn launch(self: &Arc<Self>, epoch: u64, plan: Plan) -> Result<(), CaptureError> {
        let failed = |e: String| CaptureError::Failed(e);
        let fps = self.lock().max_fps;
        let encoder = pick_encoder(have_element, fps, self.bitrate_kbps)
            .ok_or_else(|| failed("no H.264 encoder".into()))?;
        let (convert, feed) = {
            let mut st = self.lock();
            if st.epoch != epoch {
                return Err(CaptureError::Superseded);
            }
            if st.converts.is_empty() {
                st.converts = convert_chain(encoder.needs_gl, fps);
                st.convert = st.convert.min(st.converts.len() - 1);
            }
            (st.converts[st.convert].clone(), st.feed.clone())
        };
        let mut parts = video_branch(&plan.video, &convert, &encoder.description);
        parts.extend(plan.audio.iter().map(|(_, branch)| branch.clone()));
        let description = parts.join(" ");
        let path = convert.split(" !").next().unwrap_or_default();
        log::info!("video path: {path} | encoder: {}", encoder.element);
        log::debug!("capture pipeline: {description}");

        if !Closing::wait() {
            return Err(failed("the previous capture does not stop".into()));
        }
        let pipeline = gst::parse::launch(&description)
            .map_err(|e| failed(e.to_string()))?
            .downcast::<gst::Pipeline>()
            .map_err(|_| failed("not a pipeline".into()))?;
        pipeline.use_clock(Some(&gst::SystemClock::obtain()));
        // The watcher is woken through the bus after the pipeline stopped.
        pipeline.set_auto_flush_bus(false);
        for (i, (t, _)) in plan.audio.iter().enumerate() {
            if let Some(src) = pipeline.by_name(&format!("source_{i}")) {
                src.set_property("device", &t.source);
                src.set_property("stream-properties", capture_stream_properties(&t.name));
            }
        }
        {
            let mut d = feed.lock();
            d.buffer.add_video(VIDEO);
            plan.audio.iter().for_each(|(t, _)| d.buffer.add_audio(&t.name));
        }
        fill(&pipeline, "video", VIDEO, &feed);
        for (i, (t, _)) in plan.audio.iter().enumerate() {
            fill(&pipeline, &format!("audio_{i}"), &t.name, &feed);
        }

        let running = Running { pipeline: Stopping(pipeline.clone()), _remote: plan.remote };
        {
            let mut st = self.lock();
            if st.epoch != epoch {
                drop(st);
                return Err(CaptureError::Superseded);
            }
            st.running = Some(running);
            st.cast = plan.cast;
            st.tracks = plan.audio.into_iter().map(|(t, _)| t).collect();
        }
        let refused = pipeline.set_state(gst::State::Playing).is_err();
        {
            let mut st = self.lock();
            if st.epoch != epoch {
                drop(st);
                // Stopped between the two: it must not come back.
                let running = Running { pipeline: Stopping(pipeline), _remote: None };
                drop(Retired { _running: running, _closing: Closing::new() });
                return Err(CaptureError::Superseded);
            }
            st.starting = None;
        }
        if let Some(bus) = pipeline.bus() {
            let me = Arc::downgrade(self);
            let watch = move || watch(&bus, &me, epoch, refused);
            std::thread::Builder::new()
                .name("clip-watch".into())
                .spawn(watch)
                .map_err(|e| failed(e.to_string()))?;
        }
        Ok(())
    }

    /// The pipeline of `epoch` broke.
    fn on_error(self: &Arc<Self>, epoch: u64, why: &str) {
        let mut st = self.lock();
        if st.epoch != epoch {
            return;
        }
        if st.feed.lock().last_video.is_some() {
            log::warn!("screencast stream lost after it had been running");
            st.lost = true;
            let old = st.retire();
            drop(st);
            drop(old);
            return;
        }
        if st.convert + 1 >= st.converts.len() {
            st.failure = Some(why.into());
            let old = (st.cast.take(), st.retire());
            drop(st);
            drop(old);
            return;
        }
        st.convert += 1;
        log::warn!(
            "video path failed — retrying on the system-memory path ({})", st.converts[st.convert]
        );
        // On the session already open: the user has chosen once.
        let cast = st.cast.take();
        let Claim { epoch, _old: old, .. } = self.claim(&mut st);
        drop(st);
        drop(old);
        if let Err(e) = self.record(epoch, cast)
            && e != CaptureError::Superseded
        {
            log::error!("could not restart capture on the fallback path: {e}");
            let mut st = self.lock();
            if st.epoch == epoch {
                st.failure = Some(e.to_string());
            }
        }
    }
}

/// Whether recording the X screen will do on a desktop without the portal.
/// It has no picker, so it only stands in for "the screen", and only where
/// there is an X screen to speak of.
fn without_portal(window: bool, why: &PortalError) -> Result<(), CaptureError> {
    let set = |v: &str| std::env::var_os(v).is_some_and(|v| !v.is_empty());
    let wayland = set("WAYLAND_DISPLAY")
        || std::env::var("XDG_SESSION_TYPE").is_ok_and(|t| t.eq_ignore_ascii_case("wayland"));
    if window || wayland || !set("DISPLAY") {
        return Err(CaptureError::Unavailable(format!(
            "This desktop's ScreenCast portal is not available ({why})"
        )));
    }
    Ok(())
}

/// Makes the appsink named `sink` fill `track`. gstreamer-rs turns a panic in
/// the callback into an error on the pipeline.
fn fill(pipeline: &gst::Pipeline, sink: &str, track: &str, feed: &Arc<Feed>) {
    let Some(sink) = pipeline.by_name(sink).and_then(|s| s.downcast::<AppSink>().ok()) else {
        log::warn!("the pipeline has no sink {sink}");
        return;
    };
    let (pipeline, track, feed) = (pipeline.downgrade(), track.to_string(), feed.clone());
    let new_sample = move |sink: &AppSink| {
        if let Ok(sample) = sink.pull_sample() {
            let running = pipeline.upgrade().and_then(|p| p.current_running_time());
            feed.push(&track, &sample, running);
        }
        Ok(gst::FlowSuccess::Ok)
    };
    sink.set_callbacks(AppSinkCallbacks::builder().new_sample(new_sample).build());
}

/// Waits for the pipeline to break or be stopped.
fn watch(bus: &gst::Bus, inner: &Weak<Inner>, epoch: u64, refused: bool) {
    let why = broken(bus, refused);
    if let (Some(why), Some(inner)) = (why, inner.upgrade()) {
        inner.on_error(epoch, &why);
    }
}

/// Why the pipeline broke, None when it was stopped. A function of its own so
/// that the message is gone before the pipeline is closed: it refers to it.
fn broken(bus: &gst::Bus, refused: bool) -> Option<String> {
    use gst::MessageType as T;
    use gst::MessageView as V;
    loop {
        // One that refused to start may not say why.
        let patience = refused.then(|| gst::ClockTime::from_seconds(1));
        let message =
            bus.timed_pop_filtered(patience, &[T::Error, T::Warning, T::Eos, T::Application]);
        let Some(m) = message else { return Some("the capture pipeline did not start".into()) };
        let source = m.src().map_or_else(|| "?".into(), |s| s.name());
        match m.view() {
            V::Warning(w) => log::warn!("capture warning from {source}: {}", w.error()),
            V::Error(e) => {
                log::error!("capture error from {source}: {}", e.error());
                if let Some(d) = e.debug() {
                    log::debug!("{d}");
                }
                return Some(e.error().to_string());
            }
            V::Eos(_) => return Some("the capture's source ended".into()),
            _ => return None,
        }
    }
}

#[cfg(test)]
#[path = "../tests/fake_portal/mod.rs"]
#[allow(dead_code)]
mod fake_portal;

#[cfg(test)]
mod tests {
    use super::{fake_portal, *};
    use crate::feed::held_bytes;
    use asm_base::{ExecRunner, Value, run};
    use std::process::Command;
    use std::time::Instant;

    fn capture(history_s: f64, fps: u32) -> Capture {
        let tools = Arc::new(Tools::new("/nonexistent"));
        let name: GameName = Arc::new(|_| None);
        Capture::new(tools, name, history_s, Some(fps), 2000, true, None).unwrap()
    }

    /// Test pictures and tones instead of a screen and sinks: as fast as
    /// they can be encoded, unless `live`.
    fn test_plan(live: bool, buffers: u32, fps: u32, names: &[&str]) -> Plan {
        let video = format!(
            "videotestsrc is-live={live} num-buffers={buffers} pattern=ball \
             ! video/x-raw,width=320,height=240,framerate={fps}/1"
        );
        let tone = |(i, n): (usize, &&str)| {
            let branch = AudioTrack::branch(i);
            let rest = branch.split_once(" ! ").unwrap().1;
            let samples = 960;
            let packets = u64::from(buffers) * 48000 / 960 / u64::from(fps);
            let branch = format!(
                "audiotestsrc is-live={live} num-buffers={packets} samplesperbuffer={samples} \
                 freq={} volume=0.{} ! {rest}", 300 + 200 * i, i + 1
            );
            (AudioTrack { name: n.to_string(), source: format!("{n}.monitor") }, branch)
        };
        let audio = names.iter().enumerate().map(tone).collect();
        Plan { video, audio, remote: None, cast: None }
    }

    impl Capture {
        fn launch(&self, plan: Plan) {
            let mut st = self.0.lock();
            // The test pictures are in system memory.
            st.converts = convert_chain(false, st.max_fps);
            let claim = self.0.claim(&mut st);
            drop(st);
            drop(claim._old);
            self.0.launch(claim.epoch, plan).unwrap();
        }
    }

    /// A pipeline that is kept keeps its encoder's memory on the GPU.
    #[test]
    fn a_lost_stream_frees_its_pipeline() {
        let _turn = alone();
        gst_init();
        for lost in [true, false] {
            let c = capture(5.0, 30);
            c.launch(test_plan(true, if lost { 15 } else { 9000 }, 30, &["game"]));
            let pipeline = c.0.lock().running.as_ref().map(|r| r.pipeline.0.downgrade());
            until("pictures", 10, || c.0.lock().feed.lock().last_video.is_some());
            if lost {
                until("the end of the stream", 10, || c.0.lock().lost);
            }
            c.stop();
            until("the pipeline's end", 5, || pipeline.as_ref().is_none_or(|p| p.upgrade().is_none()));
        }
    }

    /// One test's encoders at a time, as in the application: see [`Closing`].
    fn alone() -> MutexGuard<'static, ()> {
        static TURN: Mutex<()> = Mutex::new(());
        TURN.lock().unwrap_or_else(PoisonError::into_inner)
    }

    fn until(what: &str, limit: u64, f: impl Fn() -> bool) {
        let t = Instant::now();
        while !f() {
            assert!(t.elapsed() < Duration::from_secs(limit), "{what} took over {limit}s");
            std::thread::sleep(Duration::from_millis(10));
        }
    }

    /// Started again right after it was lost, as with a game that reopens
    /// its window.
    #[test]
    fn starts_again_while_the_lost_one_closes() {
        let _turn = alone();
        let c = capture(5.0, 30);
        for _ in 0..8 {
            c.launch(test_plan(true, 10, 30, &[]));
            until("the end of the stream", 10, || c.0.lock().lost);
        }
        assert!(c.failure().is_none());
    }

    /// What ffprobe says of a file.
    fn probe(path: &Path) -> Value {
        let out = Command::new("ffprobe")
            .args(["-v", "error", "-count_packets", "-show_streams", "-show_format", "-of", "json"])
            .arg(path)
            .output()
            .unwrap();
        assert!(out.stderr.is_empty(), "{}", String::from_utf8_lossy(&out.stderr));
        Value::loads(&String::from_utf8(out.stdout).unwrap()).unwrap()
    }

    fn can_encode() -> bool {
        let ok = have_element("x264enc") && have_element("opusenc") && run::which("ffprobe").is_some();
        if !ok {
            eprintln!("skipped: needs x264enc, opusenc and ffprobe");
        }
        ok
    }

    #[test]
    fn saves_what_was_captured() {
        let _turn = alone();
        if !can_encode() {
            return;
        }
        let dir = tempfile::tempdir().unwrap();
        let c = capture(90.0, 30);
        c.launch(test_plan(true, 100_000, 30, &["Game", "Chat", "Mic"]));
        until("5 seconds of capture", 20, || c.ready_s() >= 5.0);
        assert!((25.0..35.0).contains(&c.fps()), "{} fps", c.fps());
        assert!(!c.stream_lost() && c.video_stalled_s() < 1.0);
        let path = dir.path().join("a b.mkv");
        assert_eq!(c.save_clip(3.0, Some(&path)), Some(path.clone()));
        // Stopped, the history can still be saved.
        c.stop();
        let after = dir.path().join("after.mkv");
        assert!(c.save_clip(3.0, Some(&after)).is_some() && c.ready_s() >= 5.0);
        assert_eq!(std::fs::read_dir(dir.path()).unwrap().count(), 2, "left-overs");

        let v = probe(&path);
        let streams = v.get("streams").as_list().unwrap();
        let about = |s: &Value| {
            let t = |k: &str| s.get(k).as_str().unwrap_or_default().to_string();
            (t("codec_name"), s.get("tags").get("title").as_str().unwrap_or_default().to_string(),
             s.get("disposition").get("default").as_i64().unwrap())
        };
        let all: Vec<_> = streams.iter().map(about).collect();
        assert_eq!(all[0].0, "h264");
        assert_eq!(all[1..].iter().map(|s| (&*s.0, &*s.1)).collect::<Vec<_>>(),
            [("opus", "Game"), ("opus", "Chat"), ("opus", "Mic")]);
        assert_eq!(all[1..].iter().filter(|s| s.2 == 1).count(), 1, "{all:?}");
        let rate = streams[0].get("avg_frame_rate").as_str().unwrap().split_once('/').unwrap();
        let rate = rate.0.parse::<f64>().unwrap() / rate.1.parse::<f64>().unwrap();
        assert!((29.0..31.0).contains(&rate), "{rate} fps");
        assert!((c.last_clip_fps().unwrap() - 30.0).abs() < 1.0);
        let seconds: f64 = v.get("format").get("duration").as_str().unwrap().parse().unwrap();
        // From the keyframe before: one comes every 2 seconds.
        assert!((3.0..5.3).contains(&seconds), "{seconds}s");
        // Every frame of it decodes.
        let ff = Command::new("ffmpeg")
            .args(["-v", "error", "-i"]).arg(&path).args(["-map", "0", "-f", "null", "-"])
            .output().unwrap();
        assert!(ff.status.success() && ff.stderr.is_empty(), "{}", String::from_utf8_lossy(&ff.stderr));
        // And the library's own readings of it.
        let run = &ExecRunner;
        assert_eq!(crate::probe_tracks(run, &path), ["Game", "Chat", "Mic"]);
        assert!((crate::duration_s(run, &path) - seconds).abs() < 0.01);
        assert!((crate::recorded_fps(run, &path, seconds).unwrap() - 30.0).abs() < 1.5);
        assert_eq!(crate::silent_tracks(run, &path, 3), [false; 3]);
    }

    fn rss_mb() -> f64 {
        let s = std::fs::read_to_string("/proc/self/statm").unwrap();
        s.split(' ').nth(1).unwrap().parse::<f64>().unwrap() * 4096.0 / 1e6
    }

    /// Twenty minutes at once: what is kept is the history, no more.
    #[test]
    fn memory_stays_bounded() {
        let _turn = alone();
        if !can_encode() {
            return;
        }
        let (fps, seconds) = (30, 20 * 60);
        let c = capture(90.0, fps);
        c.launch(test_plan(false, fps * seconds, fps, &["Game", "Mic"]));
        let mut samples = Vec::new();
        let t = Instant::now();
        loop {
            std::thread::sleep(Duration::from_millis(50));
            let feed = c.feed();
            let d = feed.lock();
            let at = d.buffer.now_ns() / crate::buffer::SECOND;
            let payload: usize =
                d.buffer.tracks().flat_map(|t| t.frames()).map(|f| f.payload.size()).sum();
            samples.push((at, d.buffer.ready_s(), payload, held_bytes(&d), rss_mb()));
            if at >= i64::from(seconds) - 2 || c.stream_lost() {
                break;
            }
            drop(d);
            assert!(t.elapsed() < Duration::from_secs(100), "stuck at {at}s");
        }
        for s in samples.iter().step_by(samples.len() / 12 + 1) {
            eprintln!("{:>5}s: {:.0}s kept, {} B in {} B, rss {:.0} MB", s.0, s.1, s.2, s.3, s.4);
        }
        let full: Vec<_> = samples.iter().filter(|s| s.0 > 150).collect();
        let (first, last) = (full[0], full[full.len() - 1]);
        assert!(last.0 > 1000, "ended at {}s", last.0);
        for s in &full {
            assert!(s.1 < 95.0, "{}s kept", s.1);
            assert!(s.3 < s.2 * 3 / 2 + 1_000_000, "{} bytes held for {}", s.3, s.2);
        }
        assert!(last.4 < first.4 + 30.0, "grew from {:.0} to {:.0} MB", first.4, last.4);
    }

    #[test]
    fn a_source_that_never_delivers_is_a_failure() {
        let _turn = alone();
        let c = capture(90.0, 30);
        let plan = |source: &str| Plan {
            video: source.into(), audio: Vec::new(), remote: None, cast: None,
        };
        c.launch(plan("filesrc location=/nonexistent ! decodebin"));
        until("the failure", 10, || c.failure().is_some());
        assert!(!c.stream_lost());
        // After pictures it is a lost stream, and the history is kept.
        c.launch(test_plan(false, 90, 30, &[]));
        until("the end", 10, || c.stream_lost());
        assert!(c.failure().is_none() && c.ready_s() > 2.0);
    }

    /// In the sandbox only, like tests/portal.rs.
    #[test]
    fn falls_back_on_the_session_already_open() {
        let _turn = alone();
        use fake_portal::{Portal, in_sandbox, test_screen};
        if !in_sandbox() {
            eprintln!("skipped: only runs in tools/sandbox.sh, see tests/portal.rs");
            return;
        }
        let portal = Portal::start();
        let (_screen, node) = test_screen();
        portal.script.lock().unwrap().node = node;
        let c = capture(90.0, 30);
        let good = convert_chain(false, 30).remove(0);
        c.0.lock().converts = vec![format!("identity error-after=1 ! {good}"), good];
        c.start().unwrap();
        until("pictures", 10, || c.ready_s() > 1.0);
        assert!(c.failure().is_none() && !c.stream_lost());
        let calls = portal.calls();
        let count = |n: &str| calls.iter().filter(|c| c.starts_with(n)).count();
        assert_eq!((count("ScreenCast.Start"), count("ScreenCast.OpenPipeWireRemote")), (1, 2));
        assert_eq!(count("Session.Close"), 0, "{calls:?}");
    }
}
