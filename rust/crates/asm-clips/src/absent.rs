//! [`Capture`] where there is no GStreamer capture: none can be made.

use crate::bus::PortalError;
use crate::sources::AudioTrack;
use asm_pw::Tools;
use std::path::{Path, PathBuf};
use std::sync::Arc;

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

pub fn gst_init() -> bool {
    false
}

pub fn have_element(_: &str) -> bool {
    false
}

/// There is none.
pub enum Capture {}

impl Capture {
    pub fn new(
        _: Arc<Tools>, _: GameName, _history_s: f64, _fps: Option<u32>, _bitrate_kbps: u32, _window: bool,
        _game: Option<String>,
    ) -> Result<Capture, CaptureError> {
        Err(CaptureError::Unavailable("clips are not available on this system".into()))
    }
    pub fn save_clip(&self, _seconds: f64, _path: Option<&Path>) -> Option<PathBuf> {
        match *self {}
    }
    pub fn set_max_fps(&self, _: u32) {
        match *self {}
    }
    pub fn set_window(&self, _: bool) {
        match *self {}
    }
}

macro_rules! none {
    ($($f:ident() $(-> $r:ty)?;)*) => {
        impl Capture { $(pub fn $f(&self) $(-> $r)? { match *self {} })* }
    };
}

none! {
    start() -> Result<(), CaptureError>;
    stop();
    last_clip_fps() -> Option<f64>;
    ready_s() -> f64;
    fps() -> f64;
    buffered_fps() -> f64;
    video_path_label() -> &'static str;
    audio_tracks() -> Vec<AudioTrack>;
    audio_sources_changed() -> bool;
    recording_without_sonar() -> bool;
    video_stalled_s() -> f64;
    stream_lost() -> bool;
    failure() -> Option<String>;
    max_fps() -> u32;
    is_window() -> bool;
}
