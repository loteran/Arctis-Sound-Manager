//! The findings: `$XDG_STATE_HOME/arctis_manager/watch/<process>.jsonl`, the
//! files of the Python version. They stay on this machine.

use crate::describe;
use asm_base::{Dict, Value, assets, dict};
use std::io::Write;
use std::path::PathBuf;

/// The processes that keep watch.
pub const ROLES: [&str; 3] = ["daemon", "router", "guard"];
/// A full file becomes `<file>.1`.
const FULL: u64 = 256 * 1024;
const READ: usize = 500;
/// An older finding may be about what a newer version does not do any more.
const SHOWN_S: f64 = 86400.0;
const SHOWN: usize = 8;
const RESTARTS: usize = 3;
const RESTARTS_WINDOW_S: f64 = 600.0;

pub struct Store(pub PathBuf);

impl Default for Store {
    fn default() -> Self {
        let state = std::env::var_os("XDG_STATE_HOME").filter(|d| !d.is_empty()).map(PathBuf::from);
        Store(state.unwrap_or_else(|| assets::home().join(".local/state")).join("arctis_manager/watch"))
    }
}

fn seconds(record: &Value) -> f64 {
    record.get("t").as_f64().unwrap_or(0.0)
}

impl Store {
    fn file(&self, role: &str) -> PathBuf {
        self.0.join(format!("{role}.jsonl"))
    }

    pub(crate) fn append(&self, role: &str, record: &Value) -> std::io::Result<()> {
        std::fs::create_dir_all(&self.0)?;
        let file = self.file(role);
        if file.metadata().is_ok_and(|m| m.len() >= FULL) {
            std::fs::rename(&file, self.0.join(format!("{role}.jsonl.1")))?;
        }
        let mut file = std::fs::OpenOptions::new().create(true).append(true).open(file)?;
        file.write_all(format!("{}\n", record.dumps()).as_bytes())
    }

    /// The last records of a process, the oldest first.
    pub fn read(&self, role: &str) -> Vec<Value> {
        let files = [self.0.join(format!("{role}.jsonl.1")), self.file(role)];
        let texts = files.map(|f| String::from_utf8_lossy(&std::fs::read(f).unwrap_or_default()).into_owned());
        let lines = texts.iter().flat_map(|t| t.lines());
        let mut records: Vec<_> = lines.filter_map(|l| Value::loads(l).ok()).filter(|r| r.as_dict().is_some()).collect();
        records.split_off(records.len().saturating_sub(READ))
    }

    /// `{roles: {process: {findings, starts}}}`: the last of each finding,
    /// the newest first.
    pub fn summary(&self, now: f64) -> Value {
        let mut roles = Dict::new();
        for role in ROLES {
            let records = self.read(role);
            if records.is_empty() {
                continue;
            }
            let is = |r: &&Value, what: &str| r.get("type").as_str() == Some(what);
            let mut latest: Vec<Value> = Vec::new();
            for r in records.iter().filter(|r| is(r, "finding") && now - seconds(r) <= SHOWN_S) {
                latest.retain(|l| ["rule", "kind", "key"].iter().any(|k| l.get(k) != r.get(k)));
                latest.push(r.clone());
            }
            latest.reverse();
            latest.sort_by(|a, b| seconds(b).total_cmp(&seconds(a)));
            latest.truncate(SHOWN);
            let starts: Vec<_> = records.iter().filter(|r| is(r, "start")).collect();
            if starts.iter().filter(|r| now - seconds(r) <= RESTARTS_WINDOW_S).count() >= RESTARTS {
                let detail = format!("{RESTARTS}+ starts in {:.0} min", RESTARTS_WINDOW_S / 60.0);
                let restarts = dict! {
                    "type" => "finding", "t" => now, "role" => role, "rule" => "S3", "kind" => "restart-loop",
                    "key" => "starts", "detail" => detail,
                };
                latest.insert(0, restarts.into());
            }
            roles.insert(role.into(), dict! {"findings" => latest, "starts" => starts.len() as i64}.into());
        }
        dict! {"roles" => roles}.into()
    }
}

/// Without the home directory and the user's name.
pub(crate) fn scrub(text: &str) -> String {
    let home = assets::home().to_string_lossy().into_owned();
    let text = if home.len() > 1 { text.replace(&home, "~") } else { text.into() };
    let user = std::env::var("USER").unwrap_or_default();
    if user.len() <= 2 {
        return text;
    }
    let mut out = String::new();
    let mut rest = text.as_str();
    let word = |c: Option<char>| c.is_some_and(|c| c.is_alphanumeric() || c == '_');
    while let Some(at) = rest.find(&user) {
        let (before, after) = (&rest[..at], &rest[at + user.len()..]);
        out += before;
        let whole = !word(out.chars().next_back()) && !word(after.chars().next());
        out += if whole { "<user>" } else { &user };
        rest = after;
    }
    out + rest
}

/// A [`Store::summary`] in lines.
pub fn format_summary(summary: &Value) -> Vec<String> {
    let mut lines = Vec::new();
    for (role, entry) in summary.get("roles").as_dict().into_iter().flatten() {
        let findings = entry.get("findings").as_list().unwrap_or_default();
        if findings.is_empty() {
            lines.push(format!("{role}: nothing flagged"));
        }
        for f in findings {
            lines.push(scrub(&format!("{role} [{}] {}", local_time(seconds(f)), describe(f))));
        }
    }
    lines
}

fn local_time(at: f64) -> String {
    let at = at as libc::time_t;
    // SAFETY: localtime_r only writes to `tm`, for which all zeroes is valid.
    let tm = unsafe {
        let mut tm: libc::tm = std::mem::zeroed();
        libc::localtime_r(&at, &mut tm);
        tm
    };
    let (year, month) = (tm.tm_year + 1900, tm.tm_mon + 1);
    format!("{year:04}-{month:02}-{:02} {:02}:{:02}", tm.tm_mday, tm.tm_hour, tm.tm_min)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn keeps_the_last_of_each_finding() {
        let dir = tempfile::tempdir().unwrap();
        let store = Store(dir.path().join("watch"));
        let now = 1_000_000.0;
        let finding = |t: f64, key: &str, count: i64| {
            dict! {"type" => "finding", "t" => t, "rule" => "S1", "kind" => "spawn", "key" => key, "count" => count, "per_min" => 1.5}
        };
        assert!(format_summary(&store.summary(now)).is_empty());
        for f in [
            finding(now - 90_000.0, "old", 3),
            finding(now - 50.0, "pw-dump", 3),
            finding(now - 20.0, "pactl", 4),
            finding(now - 10.0, "pw-dump", 9),
        ] {
            store.append("daemon", &f.into()).unwrap();
        }
        std::fs::write(dir.path().join("watch/guard.jsonl"), "no json\n{\"type\": \"start\", \"t\": 5}\n").unwrap();
        for _ in 0..3 {
            store.append("router", &dict! {"type" => "start", "t" => now - 5.0}.into()).unwrap();
        }
        let lines = format_summary(&store.summary(now));
        let lines: Vec<_> = lines.iter().map(|l| l.split_once("] ").map_or(l.as_str(), |(_, l)| l)).collect();
        assert_eq!(lines, [
            "S1 spawn while idle: pw-dump x9 (1.5/min)",
            "S1 spawn while idle: pactl x4 (1.5/min)",
            "S3 restart-loop: 3+ starts in 10 min",
            "guard: nothing flagged",
        ]);
    }

    #[test]
    fn a_full_file_makes_room() {
        let dir = tempfile::tempdir().unwrap();
        let store = Store(dir.path().into());
        std::fs::write(dir.path().join("daemon.jsonl"), vec![b'\n'; FULL as usize]).unwrap();
        store.append("daemon", &dict! {"t" => 1}.into()).unwrap();
        assert_eq!(std::fs::metadata(dir.path().join("daemon.jsonl.1")).unwrap().len(), FULL);
        assert_eq!(store.read("daemon").len(), 1);
    }
}
