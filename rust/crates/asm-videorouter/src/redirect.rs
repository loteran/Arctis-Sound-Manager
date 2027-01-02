//! Where the sound goes while the headset is off, with "redirect on
//! disconnect". The same answer as the daemon's own redirect.

use asm_base::Value;
use asm_pw::{RedirectSettings, Sink, resolve_redirect_target};
use std::path::Path;

/// The sink the redirect goes to. None with the redirect off, or when no sink
/// will do.
pub fn redirect_target<'a>(general_settings: &Path, sinks: &'a [Sink]) -> Option<&'a Sink> {
    let text = std::fs::read_to_string(general_settings).ok()?;
    let settings = asm_yaml::load(&text).ok()?;
    if settings.get("redirect_audio_on_disconnect") != &Value::Bool(true) {
        return None;
    }
    let setting = |key: &str| settings.get(key).as_str().unwrap_or("").to_string();
    let target = resolve_redirect_target(
        &RedirectSettings {
            device: setting("redirect_audio_on_disconnect_device"),
            remembered_node: setting("redirect_audio_on_disconnect_node"),
            remembered_for: setting("redirect_audio_on_disconnect_node_for"),
            external_device: setting("external_output_device"),
        },
        sinks,
    )?;
    sinks.iter().find(|s| s.name == target.sink)
}
