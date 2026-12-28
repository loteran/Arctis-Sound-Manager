//! What the menu lists from `~/.config/arctis_manager`: profiles, equalizer
//! presets and each channel's output. `cfg` is that directory.

use asm_base::{Dict, Value, pyfmt};
use std::path::Path;

/// The menu stays a menu.
const MAX_PRESETS: usize = 15;

pub const SONAR_CHANNELS: [&str; 5] = ["game", "media", "chat", "micro", "output"];

fn text(path: &Path) -> Option<String> {
    std::fs::read_to_string(path).ok().map(|s| pyfmt::strip(&s).to_string())
}

fn json(path: &Path) -> Value {
    std::fs::read_to_string(path).ok().and_then(|t| Value::loads(&t).ok()).unwrap_or_default()
}

/// The Sonar equalizer is in use rather than the headset's own one.
pub fn sonar_mode(cfg: &Path) -> bool {
    text(&cfg.join(".eq_mode")).as_deref() == Some("sonar")
}

pub fn custom_presets(cfg: &Path) -> Vec<String> {
    json(&cfg.join("eq_presets.json"))
        .as_dict()
        .map(|d| d.keys().take(MAX_PRESETS).cloned().collect())
        .unwrap_or_default()
}

/// A custom preset's bands as the daemon's SendEqCommand takes them.
pub fn custom_preset_json(cfg: &Path, name: &str) -> Option<String> {
    let presets = json(&cfg.join("eq_presets.json"));
    let bands = presets.get(name);
    bands.as_list().map(|_| bands.dumps())
}

/// A channel's favourite Sonar presets.
pub fn sonar_presets(cfg: &Path, channel: &str) -> Vec<String> {
    let all = json(&cfg.join(format!(".sonar_favorites_{channel}.json")));
    let names = all.as_list().unwrap_or_default().iter().filter_map(Value::as_str);
    names.filter(|n| !n.is_empty()).take(MAX_PRESETS).map(String::from).collect()
}

pub fn active_sonar_preset(cfg: &Path, channel: &str) -> Option<String> {
    text(&cfg.join(format!(".sonar_preset_{channel}")))
}

/// The names of the saved profiles, by file name. A file with a field missing
/// or unknown is not a profile.
pub fn profiles(cfg: &Path) -> Vec<String> {
    const REQUIRED: [&str; 5] = ["name", "presets", "macros", "spatial_audio", "volumes"];
    const OPTIONAL: [&str; 5] =
        ["eq_mode", "dac", "custom_eq_bands", "output_devices", "channels"];
    let mut files: Vec<_> = std::fs::read_dir(cfg.join("profiles"))
        .into_iter()
        .flatten()
        .flatten()
        .map(|e| e.path())
        .filter(|p| p.extension().is_some_and(|e| e == "json"))
        .collect();
    files.sort();
    files
        .iter()
        .filter_map(|f| {
            let data = json(f);
            let d = data.as_dict()?;
            let known = |k: &String| [REQUIRED, OPTIONAL].concat().contains(&k.as_str());
            (REQUIRED.iter().all(|k| d.contains_key(*k)) && d.keys().all(known))
                .then(|| pyfmt::str(data.get("name")))
        })
        .collect()
}

pub fn active_profile(cfg: &Path) -> Option<String> {
    text(&cfg.join(".active_profile")).filter(|n| !n.is_empty())
}

fn outputs_file(cfg: &Path) -> std::path::PathBuf {
    cfg.join("channel_output_devices.json")
}

/// The sink each channel is sent to, for those not on the default output.
pub fn channel_outputs(cfg: &Path) -> Dict {
    match json(&outputs_file(cfg)) {
        Value::Dict(d) => d,
        _ => Dict::new(),
    }
}

/// Sends a channel to `sink`, None for the default output.
pub fn set_channel_output(cfg: &Path, channel: &str, sink: Option<&str>) -> std::io::Result<()> {
    let mut d = channel_outputs(cfg);
    match sink {
        Some(s) => drop(d.insert(channel.into(), s.into())),
        None => drop(d.shift_remove(channel)),
    }
    std::fs::create_dir_all(cfg)?;
    asm_general::atomic_write(&outputs_file(cfg), Value::Dict(d).dumps().as_bytes())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn channel_output_file() {
        let dir = tempfile::tempdir().unwrap();
        let cfg = dir.path().join("new");
        assert!(channel_outputs(&cfg).is_empty());
        set_channel_output(&cfg, "chat", Some("bluez_output.é")).unwrap();
        set_channel_output(&cfg, "aux", Some("a<b")).unwrap();
        let read = || std::fs::read_to_string(outputs_file(&cfg)).unwrap();
        assert_eq!(read(), r#"{"chat": "bluez_output.\u00e9", "aux": "a<b"}"#);
        set_channel_output(&cfg, "chat", None).unwrap();
        assert_eq!(read(), r#"{"aux": "a<b"}"#);
        std::fs::write(outputs_file(&cfg), "[broken").unwrap();
        set_channel_output(&cfg, "game", Some("x")).unwrap();
        assert_eq!(read(), r#"{"game": "x"}"#);
    }

    #[test]
    fn custom_bands() {
        let dir = tempfile::tempdir().unwrap();
        let file = dir.path().join("eq_presets.json");
        std::fs::write(file, r#"{"Flat": [0, 1.0,-2.5], "none": null}"#).unwrap();
        assert_eq!(custom_preset_json(dir.path(), "Flat").unwrap(), "[0, 1.0, -2.5]");
        assert_eq!(custom_preset_json(dir.path(), "none"), None);
        assert_eq!(custom_preset_json(dir.path(), "x"), None);
        assert_eq!(custom_presets(dir.path()), ["Flat", "none"]);
    }
}
