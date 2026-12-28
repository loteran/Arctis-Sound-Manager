//! What a launch hands to the running GUI, and what every GUI does alike.

use crate::backend::{Backend, Served, Shared};
use crate::ipc::Listener;
use asm_base::{Value, dict};
use std::sync::Arc;

pub struct Launch {
    /// Started in the tray only.
    pub systray: bool,
    /// An `arctis-asm://` link to import.
    pub url: String,
    /// Start the daemon, through its service where there is one.
    pub start_daemon: bool,
    pub shared: Shared,
    pub backend: Arc<dyn Backend>,
    pub served: Served,
    /// None: later launches cannot reach this process.
    pub listener: Option<Arc<Listener>>,
}

/// Loads a preset and applies it, as the Equalizer page does.
pub fn apply_sonar_preset(backend: &dyn Backend, channel: &str, name: &str) -> Result<(), String> {
    let which = dict! {"channel" => channel, "name" => name};
    let preset = backend.call("equalizer.sonar.load", Value::Dict(which.clone()))?;
    if !preset.get("ok").truthy() {
        return Err(format!("Sonar preset '{name}' not found for channel '{channel}'"));
    }
    let level = |key| match preset.get("macros").get(key) {
        Value::Null => 0.0.into(),
        v => v.clone(),
    };
    let settings = dict! {
        "channel" => channel,
        "bands" => preset.get("bands").clone(),
        "basses" => level("basses"),
        "voix" => level("voix"),
        "aigus" => level("aigus"),
    };
    if !backend.call("equalizer.apply", Value::Dict(settings))?.truthy() {
        return Err("apply failed".into());
    }
    backend.publish("sonar_preset", Value::Dict(which));
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::collections::HashMap;
    use std::sync::Mutex;

    #[derive(Default)]
    struct Pages(Mutex<Vec<String>>);
    impl Backend for Pages {
        fn start(&self) -> std::io::Result<Served> {
            Err(std::io::ErrorKind::Unsupported.into())
        }
        fn set_start_page(&self, _: &str) {}
        fn call(&self, name: &str, args: Value) -> Result<Value, String> {
            self.0.lock().unwrap().push(format!("{name} {}", args.dumps()));
            Ok(match (name, args.get("name").as_str()) {
                ("equalizer.sonar.load", Some("Doom")) => {
                    Value::loads(r#"{"ok": true, "bands": [1], "macros": {"voix": 2}}"#).unwrap()
                }
                ("equalizer.sonar.load", _) => Value::loads(r#"{"ok": false}"#).unwrap(),
                _ => (args.get("channel").as_str() == Some("game")).into(),
            })
        }
        fn publish(&self, event: &str, data: Value) {
            self.0.lock().unwrap().push(format!("event {event} {}", data.dumps()));
        }
        fn set_pending_import(&self, _: &str) {}
        fn start_statistics(&self) {}
        fn start_shortcuts(&self, _: Box<dyn Fn(&str) + Send + Sync>) {}
        fn stop_shortcuts(&self) {}
        fn edit_shortcuts(&self) {}
        fn theme_colors(&self) -> HashMap<String, String> {
            HashMap::new()
        }
    }

    #[test]
    fn applies_a_sonar_preset() {
        let pages = Pages::default();
        apply_sonar_preset(&pages, "game", "Doom").unwrap();
        assert_eq!(
            *pages.0.lock().unwrap(),
            [
                r#"equalizer.sonar.load {"channel": "game", "name": "Doom"}"#,
                r#"equalizer.apply {"channel": "game", "bands": [1], "basses": 0.0, "voix": 2, "aigus": 0.0}"#,
                r#"event sonar_preset {"channel": "game", "name": "Doom"}"#,
            ]
        );
        assert!(apply_sonar_preset(&pages, "game", "none").unwrap_err().contains("not found"));
        assert_eq!(apply_sonar_preset(&pages, "chat", "Doom").unwrap_err(), "apply failed");
    }
}
