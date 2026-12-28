//! What the lowering of the other channels while Chat speaks shares with the
//! ChatMix: both set the volume of the same streams. The lowering is a factor
//! on top, taken out again wherever the mix is read. Its file is kept over a
//! reboot, as WirePlumber keeps the volumes.

use crate::{MIX_STREAM_NAMES, Result, SinkInput, Tools, volume_flat};
use asm_base::{Clock, RealClock, Value, dict};
use std::path::{Path, PathBuf};

pub const DUCKED_CHANNELS: [&str; 3] = ["game", "media", "aux"];
const CHAT_SINK: &str = "Arctis_Chat";
/// The OSD does not take a move of the lowering for one of the dial.
const MOVED_RECENTLY_S: f64 = 1.5;

pub fn ducking_file(config_dir: &Path) -> PathBuf {
    config_dir.join(".ducking_state.json")
}

fn saved(config_dir: &Path) -> Value {
    let text = std::fs::read_to_string(ducking_file(config_dir)).unwrap_or_default();
    Value::loads(&text).unwrap_or_default()
}

/// The factor on the volumes of the channels that are lowered, 1 for none.
pub fn ducking_factor(config_dir: &Path) -> f64 {
    saved(config_dir).get("factor").as_f64().filter(|f| *f > 0.0 && *f <= 1.0).unwrap_or(1.0)
}

/// Whether that changes, or just did.
pub fn ducking_moves(config_dir: &Path) -> bool {
    let changed = saved(config_dir).get("changed_at").as_f64();
    changed.is_some_and(|t| RealClock.wall() - t < MOVED_RECENTLY_S)
}

/// The part of `factor` in the volume of a channel's stream.
pub fn ducking_of(channel: &str, factor: f64) -> f64 {
    if DUCKED_CHANNELS.contains(&channel) { factor } else { 1.0 }
}

impl Tools {
    pub fn ducking(&self) -> f64 {
        ducking_factor(&self.config_dir)
    }

    /// Goes from one factor to another. What the mix gives each channel stays.
    pub fn set_ducking(&self, old: f64, new: f64) -> Result<()> {
        // First the file: who is told of a new volume reads it.
        let state = Value::from(dict! {"factor" => new, "changed_at" => self.clock.wall()}).dumps();
        let (file, tmp) = (ducking_file(&self.config_dir), self.config_dir.join(".ducking_state.tmp"));
        // Some twenty times a second: not worth waiting for the disk.
        let written = std::fs::create_dir_all(&self.config_dir).and_then(|()| std::fs::write(&tmp, state));
        if let Err(e) = written.and_then(|()| std::fs::rename(&tmp, file)) {
            log::warn!("could not note the lowered volumes: {e}");
        }
        let streams = MIX_STREAM_NAMES.iter().filter(|(ch, _)| DUCKED_CHANNELS.contains(ch));
        let streams: Vec<&str> = streams.map(|(_, stream)| *stream).collect();
        for si in self.pulse_sink_inputs()?.iter().filter(|si| streams.contains(&si.prop("node.name"))) {
            let volume = (volume_flat(&si.volume) / old).min(1.0) * new;
            if let Err(e) = self.set_sink_input_volume_all(si, volume.clamp(0.0, 1.0)) {
                log::debug!("ducking: {e}"); // the stream is gone
            }
        }
        Ok(())
    }

    /// Whether an app plays to Chat, and is not paused.
    pub fn chat_is_playing(&self) -> Result<bool> {
        let inputs: Vec<SinkInput> = self.pulse_sink_inputs()?.into_iter().filter(|si| !si.corked).collect();
        if inputs.is_empty() {
            return Ok(false);
        }
        let sinks = self.pulse_sinks()?;
        let chat = sinks.iter().find(|s| s.name == CHAT_SINK).map(|s| s.index);
        Ok(chat.is_some() && inputs.iter().any(|si| si.sink == chat))
    }
}
