//! Device profiles: the YAML files describing each headset
//! (src/arctis_sound_manager/devices, overridden by the user's own in
//! ~/.config/arctis_manager/devices) and the status bytes they decode.

mod load;
mod parse;

pub use load::{load_all, load_file, load_str};
pub use parse::{Field, Parser, ResponseMapping, Rule, Status};

use asm_base::{Dict, Value, dict};
use std::path::{Path, PathBuf};
use std::sync::Arc;

/// One entry of a command frame in a profile.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Token {
    Byte(i64),
    /// 'value', 'status.request', 'settings.<name>', 'sleep', …
    Symbol(String),
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct Padding {
    pub length: usize,
    pub filler: u8,
}

/// A setting of the headset, as the GUI shows it and as it is sent.
#[derive(Clone, Debug, Default)]
pub struct Setting {
    pub name: String,
    pub section: String,
    /// slider, toggle, select or button_group.
    pub kind: String,
    pub default: Value,
    pub update_sequence: Vec<Token>,
    /// Everything else in the entry (min, max, labels, …), for the GUI.
    pub extra: Dict,
}

impl Setting {
    /// As `GetSettings` describes it in settings_config.
    pub fn config(&self) -> Dict {
        let mut d = dict! {
            "type" => self.kind.as_str(),
            "default_value" => self.default.clone(),
            "section" => self.section.as_str(),
        };
        d.extend(self.extra.clone());
        d
    }

    /// Whether `v` is within the bounds the profile states.
    pub fn accepts(&self, v: i64) -> bool {
        let bound = |k: &str| self.extra.get(k).and_then(Value::as_i64);
        if bound("min").is_some_and(|lo| v < lo) || bound("max").is_some_and(|hi| v > hi) {
            return false;
        }
        match self.extra.get("values_mapping") {
            Some(Value::Dict(m)) if m.keys().all(|k| k.parse::<i64>().is_ok()) => {
                m.is_empty() || m.contains_key(&v.to_string())
            }
            _ => true,
        }
    }

    /// Only there to be written inside another setting's frame.
    pub fn hidden(&self) -> bool {
        self.extra.get("hidden").and_then(Value::as_bool).unwrap_or(false)
    }
}

/// A read-only query for diagnostics.
#[derive(Clone, Debug)]
pub struct ProbeQuery {
    pub name: String,
    pub frame: Vec<i64>,
    /// The reply is a feature report of `size` bytes under `report_id`.
    pub feature: bool,
    pub size: usize,
    pub report_id: u8,
    pub fields: Dict,
}

/// A query whose reply carries the headset's current settings.
#[derive(Clone, Debug, Default)]
pub struct Readback {
    pub request: Vec<u8>,
    pub prefix: Vec<u8>,
    /// Setting -> its offset, or [on/off offset, level offset].
    pub mapping: Vec<(String, Vec<usize>)>,
    /// (report id, size) when the reply is a feature report.
    pub feature: Option<(u8, usize)>,
    pub skip_if_all_zero: Option<(usize, usize)>,
    /// The settings share one frame: adopting them must not write it back.
    pub silent: bool,
}

impl Readback {
    pub fn matches(&self, frame: &[u8]) -> bool {
        frame.starts_with(&self.prefix)
    }

    /// The settings found in a reply, by name.
    pub fn values(&self, frame: &[u8]) -> Vec<(&str, i64)> {
        if let Some((first, last)) = self.skip_if_all_zero
            && frame.get(first..=last).is_some_and(|r| r.iter().all(|b| *b == 0))
        {
            return Vec::new();
        }
        let at = |o: usize| frame.get(o).map(|b| i64::from(*b));
        let mut out: Vec<(&str, i64)> = self
            .mapping
            .iter()
            .filter_map(|(name, offsets)| {
                let v = match offsets[..] {
                    [o] => at(o)?,
                    [on, level] => {
                        let (on, level) = (at(on)?, at(level)?);
                        if on != 0 { level } else { 0 }
                    }
                    _ => return None,
                };
                Some((name.as_str(), v))
            })
            .collect();
        out.sort_unstable();
        out
    }
}

/// Which status value tells that the headset itself is on.
#[derive(Clone, Debug, PartialEq)]
pub struct OnlineStatus {
    pub variable: String,
    pub value: Value,
}

#[derive(Clone, Debug, Default)]
pub struct Profile {
    pub file: PathBuf,
    pub name: String,
    pub vendor_id: i64,
    pub product_ids: Vec<i64>,
    /// Stands for any audio device; claims no USB id.
    pub generic: bool,
    /// No control interface: only the sound card is used.
    pub audio_only: bool,
    pub command_interface: i64,
    /// Commands go out as feature reports.
    pub command_feature: bool,
    pub listen_interfaces: Vec<i64>,
    /// Where the ChatMix dial may report.
    pub dial_interface_index: i64,
    pub dial_interface_candidates: Vec<i64>,
    pub padding: Padding,
    pub device_init: Vec<Vec<Token>>,
    /// Sent before the device is released.
    pub shutdown_commands: Vec<Vec<Token>>,
    pub status: Option<Status>,
    pub online: Option<OnlineStatus>,
    pub settings: Vec<Setting>,
    pub settings_readback: Vec<Readback>,
    /// The headset's own values replace the saved ones at connect.
    pub settings_readback_wins: bool,
    /// Stores the headset's settings in its flash.
    pub save_command: Vec<i64>,
    pub probe_queries: Vec<ProbeQuery>,
    /// Seconds; 0: never polled after connect.
    pub status_poll_interval: f64,
    pub time_between_commands_ms: i64,
    pub init_sleep_ms: i64,
    pub radio_reconnect_probe_delay_ms: i64,
    pub hardware_eq: Dict,
    /// Replaces the device name in the channel descriptions.
    pub channel_label: String,
    /// The audio-only USB device of the same headset.
    pub audio_product_ids: Vec<i64>,
    pub spatial_engine: String,
    /// The WirePlumber headroom quirk.
    pub alsa_headroom: Option<i64>,
    /// Always USB-reset after a system resume.
    pub reset_on_resume: bool,
    status_parse: std::collections::HashMap<String, Parser>,
}

impl Profile {
    pub fn setting(&self, name: &str) -> Option<&Setting> {
        self.settings.iter().find(|s| s.name == name)
    }

    /// A setting's default when it is an integer, else 0.
    pub fn default_int(&self, name: &str) -> i64 {
        self.setting(name).and_then(|s| s.default.as_i64()).unwrap_or(0)
    }

    pub fn has_hardware_eq(&self) -> bool {
        let get = |k: &str| self.hardware_eq.get(k);
        get("command").and_then(Value::as_list).is_some_and(|l| !l.is_empty())
            || get("format").and_then(Value::as_str).is_some_and(|s| !s.is_empty())
    }

    /// How far the on-device EQ goes either way, in dB.
    pub fn hardware_eq_range_db(&self) -> i64 {
        self.hardware_eq.get("range_db").map_or(10, load::num)
    }

    /// The parser type of a status value, as `GetStatus` names it; empty
    /// when it has none.
    pub fn status_type(&self, name: &str) -> &str {
        self.status_parse.get(name).map_or("", |p| &p.kind)
    }

    /// Raw status values as the GUI shows them. Labels and values without a
    /// parser stay as they are.
    pub fn parse_all(&self, raw: &Dict) -> Dict {
        raw.iter()
            .map(|(k, v)| match (self.status_parse.get(k), v) {
                (Some(p), Value::Int(n)) => (k.clone(), p.parse(*n)),
                _ => (k.clone(), v.clone()),
            })
            .collect()
    }
}

/// The profile folders by priority: the user's overrides, then the bundled.
pub fn default_dirs(bundled: impl AsRef<Path>) -> Vec<PathBuf> {
    let config = std::env::var_os("XDG_CONFIG_HOME")
        .filter(|d| !d.is_empty())
        .map_or_else(|| asm_base::assets::home().join(".config"), PathBuf::from);
    vec![config.join("arctis_manager/devices"), bundled.as_ref().to_path_buf()]
}

/// The first profile claiming vid:pid.
pub fn match_device(profiles: &[Arc<Profile>], vid: i64, pid: i64) -> Option<&Arc<Profile>> {
    profiles.iter().find(|p| p.vendor_id == vid && p.product_ids.contains(&pid))
}

/// How a command value is spelled on the wire: 0x20 -> 20, 0x0620 -> 06 20.
/// A negative value is its low byte.
pub fn hex_bytes(v: i64) -> Vec<u8> {
    if v < 0 {
        return vec![v as u8];
    }
    let b = v.to_be_bytes();
    let from = b.iter().position(|x| *x != 0).unwrap_or(b.len() - 1);
    b[from..].to_vec()
}
