//! A profile per output device, applied when that output becomes the active
//! one. Off by default.
//!
//! - [`Config`]: which profile the user tied to which output, kept in
//!   `output_profiles.json`;
//! - [`active_output`]: the device the Game channel reaches;
//! - [`Runner`]: asm-router runs one, so that it also works without a window,
//!   and tells the tray in an [`Event`].
//!
//! Such an apply is lighter than a click on the profile: `asm-cli profile
//! --auto` leaves the channels' devices, the station's display and the
//! visible cards alone.

mod config;
mod runner;

pub use config::{CONFIG_FILE, Config, Tie};
pub use runner::{Event, Runner, STATE_FILE};

use asm_base::{Value, dict};
use asm_pw::{STEELSERIES_VENDOR_ID, Sink, Tools};
use std::path::Path;

/// An output device.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Output {
    /// The sink's name.
    pub key: String,
    pub label: String,
}

impl Output {
    pub fn to_value(&self) -> Value {
        dict! {"key" => &self.key, "label" => &self.label}.into()
    }

    fn of(s: &Sink) -> Output {
        let label = if s.description.is_empty() { &s.name } else { &s.description };
        Output { key: s.name.clone(), label: label.clone() }
    }
}

fn is_asm_node(name: &str) -> bool {
    ["Arctis_", "effect_", "asm"].iter().any(|p| name.starts_with(p))
}

/// The default output; when that is one of ASM's channels, the device the
/// Game channel plays on: its own choice, else the headset.
pub fn active_output(tools: &Tools) -> Option<Output> {
    let default = tools.pulse_server_info().ok()?.default_sink_name.unwrap_or_default();
    let sinks = tools.pulse_sinks().ok()?;
    let named = |name: &str| sinks.iter().find(|s| s.name == name);
    let sink = if !default.is_empty() && !is_asm_node(&default) {
        named(&default)
    } else {
        let devices = read_json(&tools.config_dir.join("channel_output_devices.json"));
        let is_headset =
            |s: &&Sink| !is_asm_node(&s.name) && s.prop("device.vendor.id") == STEELSERIES_VENDOR_ID;
        devices.get("game").as_str().and_then(named).or_else(|| sinks.iter().find(is_headset))
    };
    sink.map(Output::of)
}

/// Null when it cannot be read.
fn read_json(path: &Path) -> Value {
    std::fs::read_to_string(path).ok().and_then(|t| Value::loads(&t).ok()).unwrap_or_default()
}

#[cfg(test)]
mod tests;
