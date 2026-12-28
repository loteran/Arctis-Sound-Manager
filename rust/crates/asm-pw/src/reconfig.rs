//! Rebuilding the audio graph without losing where the applications play.
//!
//! The marker file tells the media router that streams are being moved by a
//! rebuild, not by the user: its time is until when.

use crate::routing::{sink_index, sink_name, stream_identity};
use crate::{OUTPUT_EQ_SINK, Placed, Tools, asks_for_gamepad};
use asm_base::{assets, pyfmt};
use std::io;
use std::path::{Path, PathBuf};

pub const DEFAULT_RECONFIG_WINDOW_S: f64 = 25.0;
/// How long the window stays open after the end: moves arrive late.
const CLOSE_TAIL_S: f64 = 3.0;

/// `$XDG_RUNTIME_DIR/arctis_manager/audio_reconfig`, or in the config
/// directory without a runtime directory.
pub fn reconfig_marker_path() -> PathBuf {
    match std::env::var_os("XDG_RUNTIME_DIR").filter(|d| !d.is_empty()) {
        Some(d) => PathBuf::from(d).join("arctis_manager/audio_reconfig"),
        None => assets::config_dir().join(".audio_reconfig"),
    }
}

fn read_expiry(path: &Path) -> Option<f64> {
    pyfmt::parse_float(&std::fs::read_to_string(path).ok()?)
}

fn write_expiry(path: &Path, expiry: f64) -> io::Result<()> {
    std::fs::write(path, format!("{expiry:.3}\n"))
}

fn channel_of(sink: &str) -> Option<&str> {
    Some(match sink {
        "effect_input.sonar-game-eq" => "Arctis_Game",
        "effect_input.sonar-chat-eq" => "Arctis_Chat",
        "effect_input.sonar-media-eq" => "Arctis_Media",
        "effect_input.sonar-aux-eq" => "Arctis_Aux",
        "Arctis_Game" | "Arctis_Chat" | "Arctis_Media" | "Arctis_Aux" | OUTPUT_EQ_SINK => sink,
        _ => return None,
    })
}

impl Tools {
    /// Opens the window for `duration` seconds, or lengthens it.
    pub fn reconfig_begin(&self, marker: &Path, duration: f64) -> io::Result<()> {
        let expiry = self.clock.wall() + duration;
        if read_expiry(marker).is_some_and(|cur| cur > expiry) {
            return Ok(());
        }
        if let Some(dir) = marker.parent() {
            std::fs::create_dir_all(dir)?;
        }
        write_expiry(marker, expiry)
    }

    /// Closes the window, a few seconds from now.
    pub fn reconfig_end(&self, marker: &Path) -> io::Result<()> {
        let tail = self.clock.wall() + CLOSE_TAIL_S;
        match read_expiry(marker) {
            Some(cur) if cur > tail => write_expiry(marker, tail),
            _ => Ok(()),
        }
    }

    pub fn reconfig_in_progress(&self, marker: &Path) -> bool {
        read_expiry(marker).is_some_and(|e| self.clock.wall() < e)
    }

    /// The channel of every application, the Output channel included.
    pub fn reconfig_snapshot(&self) -> Placed {
        let Ok(sinks) = self.pulse_sinks() else { return Placed::new() };
        let Ok(inputs) = self.pulse_sink_inputs() else { return Placed::new() };
        inputs
            .iter()
            .filter_map(|si| {
                let ch = channel_of(sink_name(&sinks, si.sink))?;
                Some((stream_identity(si)?, ch.to_string()))
            })
            .collect()
    }

    /// Moves the applications of a snapshot back once their channels exist,
    /// except pinned ones. Returns how many moved.
    pub fn reconfig_restore(&self, placed: &Placed, timeout: f64) -> usize {
        if placed.is_empty() {
            return 0;
        }
        let pinned = self.load_overrides();
        let wanted: Vec<&str> =
            placed.values().map(String::as_str).filter(|v| v.starts_with("Arctis_")).collect();
        let Some(sinks) = self.sinks_when_up(&wanted, timeout) else { return 0 };
        let Ok(inputs) = self.pulse_sink_inputs() else { return 0 };
        inputs
            .iter()
            .filter(|si| {
                stream_identity(si)
                    .filter(|key| !pinned.contains_key(key) && asks_for_gamepad(&si.props, &sinks).is_none())
                    .and_then(|key| sink_index(&sinks, placed.get(&key)?))
                    .is_some_and(|i| {
                        si.sink != Some(i) && self.move_sink_input(si.index, i).is_ok()
                    })
            })
            .count()
    }

    /// Runs `body` with the window open, and puts the applications back on
    /// their channels afterwards (also when it panics). Without `restore`
    /// only the window is kept.
    pub fn audio_reconfiguration<T>(
        &self, marker: &Path, duration: f64, restore: bool, body: impl FnOnce(&Placed) -> T,
    ) -> T {
        struct Finish<'a>(&'a Tools, &'a Path, Option<Placed>);
        impl Drop for Finish<'_> {
            fn drop(&mut self) {
                if let Some(placed) = &self.2 {
                    self.0.reconfig_restore(placed, 8.0);
                    self.0.reapply_routing_overrides(6.0);
                }
                if let Err(e) = self.0.reconfig_end(self.1) {
                    log::warn!("{}: {e}", self.1.display());
                }
            }
        }
        let placed = restore.then(|| self.reconfig_snapshot());
        if let Err(e) = self.reconfig_begin(marker, duration) {
            log::warn!("{}: {e}", marker.display());
        }
        let finish = Finish(self, marker, placed);
        body(finish.2.as_ref().unwrap_or(&Placed::new()))
    }
}
