//! The daemon's settings file, read directly: the tray and the OSD must work
//! while the daemon does not.

use asm_base::Value;
use std::path::Path;

/// The settings as written; Null when missing or unreadable.
#[cfg(target_os = "linux")]
pub fn read_general() -> Value {
    read(&asm_general::path())
}

pub fn read(file: &Path) -> Value {
    std::fs::read_to_string(file)
        .ok()
        .and_then(|t| asm_yaml::load(&t).ok())
        .unwrap_or_default()
}

/// A setting as a truth value, `default` when it is not in the file.
pub fn flag(settings: &Value, key: &str, default: bool) -> bool {
    settings.as_dict().and_then(|d| d.get(key)).map_or(default, Value::truthy)
}
