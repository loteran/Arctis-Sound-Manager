//! The crash of a previous run, kept until the user has seen it.

use crate::Machine;
use asm_base::{Value, dict, pyfmt};
use std::io;

impl Machine {
    fn crash_file(&self) -> String {
        format!("{}/.config/arctis_manager/crash_report.json", self.home)
    }

    pub(crate) fn write(&self, path: &str, text: &str) -> io::Result<()> {
        let path = self.path(path);
        if let Some(dir) = path.parent() {
            std::fs::create_dir_all(dir)?;
        }
        std::fs::write(path, text)
    }

    /// Keeps a crash of `source` ("gui", "daemon") for the next start.
    pub fn write_crash_report(&self, traceback: &str, source: &str) {
        let now = (self.clock.wall() * 1e6).round() / 1e6;
        let micros = ((now - now.floor()) * 1e6).round() as u32;
        let mut timestamp = self.date_text(now).replace(' ', "T");
        if micros > 0 {
            timestamp += &format!(".{micros:06}");
        }
        let report = Value::Dict(dict! {
            "timestamp" => timestamp,
            "source" => source,
            "traceback" => traceback,
            "version" => self.version.as_str(),
        });
        if let Err(e) = self.write(&self.crash_file(), &report.dumps_indent2()) {
            log::warn!("Could not keep the crash report: {e}");
        }
    }

    /// The crash of a previous run. One of another version is dropped.
    pub fn read_crash_report(&self) -> Option<Value> {
        let report = Value::loads(&self.read(&self.crash_file()).ok()?).ok()?;
        report.as_dict()?;
        let version = report.get("version");
        let development = ["", "dev"].contains(&self.version.as_str());
        if version.truthy() && pyfmt::str(version) != self.version && !development {
            self.clear_crash_report();
            return None;
        }
        Some(report)
    }

    pub fn clear_crash_report(&self) {
        // It may be gone already.
        let _ = std::fs::remove_file(self.path(&self.crash_file()));
    }
}
