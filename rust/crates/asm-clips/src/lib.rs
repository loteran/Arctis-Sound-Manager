//! Clips: a rolling capture of a window with its audio on separate tracks,
//! the library of what was saved from it, and exports to share.
//!
//! [`Recorder`] is what the Clips page drives; [`Capture`] the capture
//! underneath, usable alone. The rest are the library's functions.
// Only what names games is of use there.
#![cfg_attr(not(target_os = "linux"), allow(dead_code))]

pub mod buffer;
mod bus;
#[cfg(target_os = "linux")]
mod capture;
#[cfg(not(target_os = "linux"))]
#[path = "absent.rs"]
mod capture;
mod chooser;
mod detect;
mod export;
mod feedback;
#[cfg(target_os = "linux")]
mod feed;
mod keys;
mod library;
mod paths;
mod pipeline;
mod recorder;
mod screencast;
mod setup;
mod shortcut;
mod sources;
mod thumbs;
mod view;
#[cfg(target_os = "linux")]
mod writer;

pub use capture::{Capture, CaptureError, GameName, gst_init, have_element};
pub use chooser::pick_folder;
pub use detect::{Detector, Program, has_game_runtime_hint, is_not_a_game};
pub use export::*;
pub use feedback::clip_saved;
pub use library::*;
pub use paths::{sidecar_dir, thumb_cache_dir};
pub use pipeline::{FPS_CHOICES, convert_chain, video_branch};
pub use recorder::*;
pub use screencast::{forget, load_token, save_token, token_file};
pub use setup::*;
pub use keys::portal_trigger;
pub use shortcut::{Action, Shortcuts};
pub use sources::{
    AudioTrack, resolve_audio_sources, track_label, track_title,
    unique_tracks,
};
#[cfg(target_os = "linux")]
pub use sources::capture_stream_properties;
pub use thumbs::*;
pub use view::*;

use asm_base::{Output, Runner, Value, pyfmt};
use std::io;
use std::path::PathBuf;
use std::process::{Command, Stdio};

pub(crate) fn general_get(name: &str) -> Value {
    asm_general::Settings::load(None).get(name)
}

pub(crate) fn general_set(name: &str, value: Value) -> io::Result<()> {
    asm_general::Settings::load(None).set(name, value)
}

/// Where clips are read from and written to.
pub fn clip_dir() -> PathBuf {
    paths::clip_dir_for(&general_get("clips_directory"))
}

/// The folder the user picked, if any.
pub fn configured_clip_dir() -> Option<PathBuf> {
    paths::configured(&general_get("clips_directory"))
}

/// Where exports are written.
pub fn share_dir() -> PathBuf {
    clip_dir().join(SHARE_DIR_NAME)
}

/// The path of a program the runner says is there.
pub(crate) fn find(run: &dyn Runner, name: &str) -> Option<String> {
    run.look_path(name).then(|| {
        asm_base::run::which(name).map_or_else(|| name.into(), |p| p.to_string_lossy().into_owned())
    })
}

/// The start of what a failed command said.
pub(crate) fn complaint(r: &Output, chars: usize) -> String {
    pyfmt::strip(&r.err()).chars().take(chars).collect()
}

/// Starts a program in its own session, without waiting for it or its output.
pub fn spawn<S: AsRef<str>>(argv: &[S]) -> io::Result<()> {
    use std::os::unix::process::CommandExt;
    let (program, args) = argv.split_first().ok_or(io::ErrorKind::InvalidInput)?;
    let mut cmd = Command::new(program.as_ref());
    cmd.args(args.iter().map(AsRef::as_ref));
    cmd.stdin(Stdio::null()).stdout(Stdio::null()).stderr(Stdio::null());
    asm_base::run::unblock_signals_in(&mut cmd);
    // SAFETY: setsid is async-signal-safe and touches nothing of ours.
    unsafe {
        cmd.pre_exec(|| {
            libc::setsid();
            Ok(())
        });
    }
    let mut child = cmd.spawn()?;
    std::thread::spawn(move || child.wait());
    Ok(())
}
