//! ASM's settings and the user's device profiles.

use crate::{Machine, os_error};
use asm_base::{Dict, Value};
use asm_svc::Lookup;
use std::ffi::CStr;

/// Whether the value of a setting is nobody's business.
fn is_private(key: &str) -> bool {
    let key = key.to_lowercase();
    let words = ["location", "city", "token", "password", "email"];
    words.iter().any(|w| key.contains(w)) || key == "weather_lat" || key == "weather_lon"
}

fn redact(value: &Value) -> Value {
    match value {
        Value::Dict(d) => {
            let shown = |(k, v): (&String, &Value)| {
                (k.clone(), if is_private(k) { "<redacted>".into() } else { redact(v) })
            };
            Value::Dict(d.iter().map(shown).collect())
        }
        Value::List(l) => Value::List(l.iter().map(redact).collect()),
        other => other.clone(),
    }
}

/// The home directory of a user id.
fn home_of(uid: u32) -> Option<String> {
    let mut buffer = vec![0; 16384];
    let mut result = std::ptr::null_mut();
    // SAFETY: getpwuid_r writes the entry to `entry`, its texts to `buffer`,
    // which outlive the use of `pw_dir`, and sets `result` when it found one.
    unsafe {
        let mut entry = std::mem::zeroed();
        libc::getpwuid_r(uid, &mut entry, buffer.as_mut_ptr(), buffer.len(), &mut result);
        if result.is_null() || entry.pw_dir.is_null() {
            return None;
        }
        Some(CStr::from_ptr(entry.pw_dir).to_string_lossy().into_owned())
    }
}

/// Where the user's own device profiles are: also those of the user who
/// called root with sudo or pkexec, which come first.
pub fn user_device_dirs(home: &str, euid: u32, lookup: &Lookup) -> Vec<String> {
    let config = lookup("XDG_CONFIG_HOME").filter(|d| !d.is_empty()).unwrap_or(format!("{home}/.config"));
    let mut configs = vec![config];
    if euid == 0 {
        let caller = lookup("PKEXEC_UID").filter(|u| !u.is_empty()).or_else(|| lookup("SUDO_UID"));
        let caller = caller.and_then(|uid| uid.trim().parse().ok()).and_then(home_of);
        if let Some(theirs) = caller.filter(|h| h.trim_end_matches('/') != home.trim_end_matches('/')) {
            configs.insert(0, format!("{theirs}/.config"));
        }
    }
    configs.into_iter().map(|c| format!("{c}/arctis_manager/devices")).collect()
}

impl Machine {
    /// The general settings as JSON, without what is private.
    pub fn settings(&self) -> String {
        let config = or_home(self.env("XDG_CONFIG_HOME"), &self.home);
        let path = format!("{config}/arctis_manager/settings/general_settings.yaml");
        if !self.exists(&path) {
            return format!("(no settings file at {path})");
        }
        let failed = |why: String| format!("(failed to parse {path}: {why})");
        let text = match self.read(&path) {
            Ok(text) => text,
            Err(e) => return failed(os_error(&e)),
        };
        match asm_yaml::load(&text) {
            Ok(settings) if settings.truthy() => redact(&settings).dumps_indent2(),
            Ok(_) => Value::Dict(Dict::new()).dumps_indent2(),
            Err(e) => failed(e.to_string()),
        }
    }

    /// The user's own device profiles, which hide those of ASM.
    pub fn device_overrides(&self) -> String {
        // SAFETY: geteuid only returns a number.
        let euid = unsafe { libc::geteuid() };
        let mut out = String::new();
        for dir in user_device_dirs(&self.home, euid, &self.lookup) {
            out += &format!("Devices folder: {dir}\n");
            if !self.is_dir(&dir) {
                out += "  (folder absent)\n";
            }
            for file in self.find(vec![dir], |n| n.ends_with(".yaml")) {
                let size = self.path(&file).metadata().map_or(0, |m| m.len());
                out += &format!("  - {} ({size} bytes)\n", crate::machine::file_name(&file));
            }
        }
        out
    }
}

fn or_home(config: String, home: &str) -> String {
    if config.is_empty() { format!("{home}/.config") } else { config }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn tokens_and_places() {
        let settings = asm_yaml::load(
            "weather_city: Paris\nweather_lat: 1.5\nnested: {api_token: abc, Email: a@b.c, kept: 1}\n\
             accounts:\n- password: x\n  name: y\n",
        );
        assert_eq!(
            redact(&settings.unwrap()).dumps(),
            r#"{"weather_city": "<redacted>", "weather_lat": "<redacted>", "nested": {"api_token": "<redacted>", "Email": "<redacted>", "kept": 1}, "accounts": [{"password": "<redacted>", "name": "y"}]}"#
        );
    }

    #[test]
    fn the_caller_of_root() {
        let lookup: Lookup = std::sync::Arc::new(|k| (k == "SUDO_UID").then(|| "0".into()));
        let mine = vec!["/nowhere/.config/arctis_manager/devices".to_string()];
        assert_eq!(user_device_dirs("/nowhere", 1000, &lookup), mine);
        let both = user_device_dirs("/nowhere", 0, &lookup);
        assert_eq!(both[1..], mine);
        assert_eq!(both[0], format!("{}/.config/arctis_manager/devices", home_of(0).unwrap()));
    }
}
