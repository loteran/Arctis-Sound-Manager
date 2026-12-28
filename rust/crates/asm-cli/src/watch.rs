//! `asm-cli watch on|off|status|live`

use crate::cli::Cli;
use asm_base::Value;
use asm_watch::{ROLES, Store, enabled, status_lines};
use std::collections::HashSet;
use std::time::{Duration, Instant};

const LOOK_EVERY: Duration = Duration::from_secs(5);

/// Through the daemon while it runs: it would write its own copy of the
/// settings back over ours.
pub fn change_setting(name: &str, value: Value) -> Result<(), String> {
    if crate::bus::set(name, &value.dumps()) {
        return Ok(());
    }
    asm_general::Settings::load(None).set(name, value).map_err(|e| e.to_string())
}

impl Cli {
    pub fn watch(&self, action: &str, seconds: Option<f64>) -> i32 {
        match action {
            "status" => self.say(self.watch_status().join("\n")),
            "live" => self.watch_live(&Store::default(), seconds),
            _ => {
                if let Err(e) = (self.change_setting)("behaviour_watch", (action == "on").into()) {
                    self.say(format!("asm-cli watch: could not write the setting: {e}"));
                    return 1;
                }
                self.say(format!("behaviour watch {action} (running processes pick it up within a minute)"));
            }
        }
        0
    }

    fn watch_status(&self) -> Vec<String> {
        let reply = (self.bus)("Status", "GetWatchSummary", 3.0).ok();
        let daemon = reply.and_then(|r| Value::loads(&r).ok()).filter(|v| v.as_dict().is_some());
        status_lines(daemon.as_ref(), &Store::default())
    }

    /// Prints new findings as they come, for so many seconds or until Ctrl+C.
    pub(crate) fn watch_live(&self, store: &Store, seconds: Option<f64>) {
        let mut seen = HashSet::new();
        let mut look = |print: bool| {
            for role in ROLES {
                for record in store.read(role) {
                    let new = seen.insert((role, record.dumps()));
                    if new && print && record.get("type").as_str() == Some("finding") {
                        self.say(asm_watch::live_line(role, &record));
                    }
                }
            }
        };
        look(false); // what is there already is history
        let hint = if enabled() { "" } else { "; the watch is OFF: asm-cli watch on" };
        self.say(format!("watching for new findings (Ctrl+C to stop){hint}"));
        let seconds = seconds.and_then(|s| Duration::try_from_secs_f64(s).ok()).filter(|s| !s.is_zero());
        let end = seconds.and_then(|s| Instant::now().checked_add(s));
        loop {
            let left = end.map_or(LOOK_EVERY, |end| end.saturating_duration_since(Instant::now()));
            std::thread::sleep(left.min(LOOK_EVERY));
            look(true);
            if left.is_zero() {
                return;
            }
        }
    }
}
