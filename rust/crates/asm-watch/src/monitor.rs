//! Looks at this process once a minute while the setting is on, and writes
//! only when there is something new.

use crate::Store;
use crate::judge::{Sample, floods, growth, sample, while_idle};
use asm_base::activity::{self, Kind};
use asm_base::{Value, dict, pyfmt};
use std::collections::HashMap;
use std::time::Duration;

const INTERVAL: Duration = Duration::from_secs(60);
const SAMPLES: usize = 240;

/// The setting, or `$ARCTIS_WATCH`. Other processes than the daemon do not
/// hold the settings.
pub fn enabled() -> bool {
    let on = |v: &str| matches!(v.trim().to_lowercase().as_str(), "1" | "true" | "yes" | "on");
    if std::env::var("ARCTIS_WATCH").is_ok_and(|v| on(&v)) {
        return true;
    }
    let text = std::fs::read_to_string(asm_general::path()).unwrap_or_default();
    text.lines().find_map(|l| l.strip_prefix("behaviour_watch:")).is_some_and(on)
}

pub(crate) struct Monitor {
    role: &'static str,
    store: Store,
    on: bool,
    samples: Vec<Sample>,
    /// How bad each finding was when it was written.
    written: HashMap<[String; 3], f64>,
    looked: f64,
    settings_changed: f64,
}

impl Monitor {
    pub(crate) fn new(role: &'static str, store: Store) -> Monitor {
        let written = HashMap::new();
        Monitor { role, store, on: false, samples: Vec::new(), written, looked: 0.0, settings_changed: f64::INFINITY }
    }

    fn write(&self, mut record: asm_base::Dict, now: f64) {
        record.insert("t".into(), (now as i64).into());
        record.insert("role".into(), self.role.into());
        if let Err(e) = self.store.append(self.role, &record.into()) {
            log::debug!("behaviour watch: {e}");
        }
    }

    fn switch(&mut self, on: bool, now: f64) {
        activity::count_logs(on);
        self.on = on;
        self.looked = now;
        self.samples.clear();
        self.written.clear();
        if on {
            self.write(dict! {"type" => "start", "pid" => i64::from(std::process::id())}, now);
        }
    }

    /// New, or twice as bad as when it was written.
    fn is_new(&mut self, finding: &Value) -> bool {
        let key = ["rule", "kind", "key"].map(|k| pyfmt::str(finding.get(k)));
        let bad = ["per_min", "value"].iter().find_map(|k| finding.get(k).as_f64()).unwrap_or(1.0);
        if self.written.get(&key).is_some_and(|before| bad < before * 2.0) {
            return false;
        }
        self.written.insert(key, bad);
        true
    }

    pub(crate) fn tick(&mut self, on: bool, now: f64) {
        // Settings the GUI wrote itself.
        let changed = std::fs::metadata(asm_general::path()).and_then(|m| m.modified()).ok();
        let changed = changed.and_then(|t| t.duration_since(std::time::UNIX_EPOCH).ok());
        if let Some(at) = changed.map(|t| t.as_secs_f64()) {
            if at > self.settings_changed {
                activity::note_at(at, Kind::User, "settings-file");
            }
            self.settings_changed = at;
        }
        if on != self.on {
            self.switch(on, now);
        }
        if !on {
            return;
        }
        self.samples.extend(sample("self", now));
        self.samples.drain(..self.samples.len().saturating_sub(SAMPLES));
        let observed = activity::KEPT.min(now - activity::started());
        let mut found = while_idle(&activity::lately(now), observed);
        found.extend(growth(&self.samples, now));
        found.extend(floods(activity::take_logged(), now - self.looked));
        self.looked = now;
        for finding in found {
            if self.is_new(&finding)
                && let Some(f) = finding.as_dict()
            {
                let mut record = dict! {"type" => "finding"};
                record.extend(f.clone());
                self.write(record, now);
            }
        }
    }
}

/// Watches this process from now on, on a thread of its own.
pub fn start(role: &'static str) {
    activity::note(Kind::Asm, "startup");
    let run = move || {
        let mut monitor = Monitor::new(role, Store::default());
        loop {
            std::thread::sleep(INTERVAL);
            monitor.tick(enabled(), activity::now());
        }
    };
    if let Err(e) = std::thread::Builder::new().name("asm-watch".into()).spawn(run) {
        log::warn!("behaviour watch: no thread for it: {e}");
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn writes_what_is_new_and_nothing_else() {
        let dir = tempfile::tempdir().unwrap();
        let mut m = Monitor::new("daemon", Store(dir.path().join("watch")));
        // Far from now: other tests of this process take notes as well.
        let start = 5_000_000_000.0;
        m.tick(false, start);
        assert!(!dir.path().join("watch").exists());
        let spawns = |from: f64, n: i32| {
            (0..n).for_each(|i| activity::note_at(from + f64::from(i) * 20.0, Kind::Spawn, "pw-dump"));
        };
        m.tick(true, start);
        spawns(start, 12);
        m.tick(true, start + 300.0);
        m.tick(true, start + 360.0);
        let written = |m: &Monitor| {
            let records = m.store.read("daemon");
            records.iter().map(|r| pyfmt::str(r.get("type")) + " " + r.get("key").as_str().unwrap_or("")).collect::<Vec<_>>()
        };
        assert_eq!(written(&m), ["start ", "finding pw-dump"]);
        // Much worse.
        spawns(start + 400.0, 20);
        m.tick(true, start + 800.0);
        m.tick(false, start + 860.0);
        assert_eq!(written(&m), ["start ", "finding pw-dump", "finding pw-dump"]);
    }
}
