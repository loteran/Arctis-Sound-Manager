//! Logging through the `log` facade, in the two line formats the services
//! have always used, plus capture for tests.

use log::{Level, LevelFilter, Log, Metadata, Record};
use std::cell::RefCell;
use std::io::Write;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Style {
    /// `[INFO] message` (stream guard, media router).
    Bracket,
    /// `time=… level=INFO msg="message"` (daemon, GUI).
    Text,
}

struct Logger(Style);
static BRACKET: Logger = Logger(Style::Bracket);
static TEXT: Logger = Logger(Style::Text);

/// Installs the process logger; later calls only change the level.
pub fn init(style: Style, level: LevelFilter) {
    let _ = log::set_logger(match style {
        Style::Bracket => &BRACKET,
        Style::Text => &TEXT,
    });
    log::set_max_level(level);
}

/// The Python logging number named by an `ARCTIS_LOG_LEVEL` value.
pub fn resolve_level(env: &str, default: i64) -> i64 {
    let raw = env.trim().to_lowercase();
    match raw.as_str() {
        "critical" | "crit" => 50,
        "error" => 40,
        "warning" | "warn" => 30,
        "info" => 20,
        "debug" | "trace" => 10,
        r if !r.is_empty() && r.bytes().all(|c| c.is_ascii_digit()) => r.parse().unwrap_or(default),
        _ => default,
    }
}

/// `$ARCTIS_LOG_LEVEL` as a filter, `default` (a Python number) without it.
pub fn env_level(default: i64) -> LevelFilter {
    filter(resolve_level(&std::env::var("ARCTIS_LOG_LEVEL").unwrap_or_default(), default))
}

/// A Python logging number as a filter.
pub fn filter(level: i64) -> LevelFilter {
    match level {
        ..=10 => LevelFilter::Debug,
        11..=20 => LevelFilter::Info,
        21..=30 => LevelFilter::Warn,
        31..=40 => LevelFilter::Error,
        _ => LevelFilter::Off,
    }
}

fn name(l: Level, style: Style) -> &'static str {
    match l {
        Level::Error => "ERROR",
        Level::Warn if style == Style::Bracket => "WARNING",
        Level::Warn => "WARN",
        Level::Info => "INFO",
        Level::Debug | Level::Trace => "DEBUG",
    }
}

/// Go's slog text quoting, which the log readers of bug reports know.
fn quote(s: &str) -> String {
    let plain = !s.is_empty()
        && s.chars().all(|c| !c.is_control() && !matches!(c, ' ' | '"' | '='));
    if plain { s.to_string() } else { format!("{s:?}") }
}

/// The local time as `2026-12-22T23:14:28.358+03:00`.
pub fn timestamp() -> String {
    let now = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap_or_default();
    let secs = now.as_secs() as libc::time_t;
    let mut tm: libc::tm = unsafe { std::mem::zeroed() };
    unsafe { libc::localtime_r(&secs, &mut tm) };
    let off = tm.tm_gmtoff / 60;
    format!(
        "{:04}-{:02}-{:02}T{:02}:{:02}:{:02}.{:03}{}{:02}:{:02}",
        tm.tm_year + 1900, tm.tm_mon + 1, tm.tm_mday, tm.tm_hour, tm.tm_min, tm.tm_sec,
        now.subsec_millis(), if off < 0 { '-' } else { '+' }, off.abs() / 60, off.abs() % 60
    )
}

impl Log for Logger {
    fn enabled(&self, m: &Metadata) -> bool {
        // Our own crates only: dependencies log for their developers.
        m.target().starts_with("asm") || m.level() <= Level::Warn
    }
    fn log(&self, r: &Record) {
        if !self.enabled(r.metadata()) || captured(r) {
            return;
        }
        crate::activity::logged(r);
        let msg = r.args().to_string();
        let line = match self.0 {
            Style::Bracket => format!("[{}] {msg}\n", name(r.level(), self.0)),
            Style::Text => format!(
                "time={} level={} msg={}\n", timestamp(), name(r.level(), self.0), quote(&msg)
            ),
        };
        let _ = std::io::stderr().lock().write_all(line.as_bytes());
    }
    fn flush(&self) {}
}

thread_local!(static CAPTURE: RefCell<Option<Vec<(Level, String)>>> = const { RefCell::new(None) });

fn captured(r: &Record) -> bool {
    CAPTURE.with_borrow_mut(|c| match c {
        Some(v) => {
            v.push((r.level(), r.args().to_string()));
            true
        }
        None => false,
    })
}

/// Runs `f` and returns what this thread logged meanwhile (for tests).
pub fn capture<T>(f: impl FnOnce() -> T) -> (T, Vec<(Level, String)>) {
    init(Style::Bracket, LevelFilter::Debug);
    let before = CAPTURE.replace(Some(Vec::new()));
    let out = f();
    (out, CAPTURE.replace(before).unwrap_or_default())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn captures_and_quotes() {
        let (_, l) = capture(|| log::warn!("a {}", 1));
        assert_eq!(l, [(Level::Warn, "a 1".to_string())]);
        assert_eq!(quote("ab"), "ab");
        assert_eq!(quote("a \"b\"\n"), r#""a \"b\"\n""#);
        assert_eq!(timestamp().len(), 29);
    }
}
