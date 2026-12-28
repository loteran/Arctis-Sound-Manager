//! What this process did lately outside of itself, and what explains it: kept
//! in memory for a quarter of an hour, for bug reports and for the behaviour
//! watch (asm-watch). Keys never have a path, a node name or a serial number.

use std::collections::{HashMap, VecDeque};
use std::sync::{LazyLock, Mutex, MutexGuard, PoisonError};
use std::time::{SystemTime, UNIX_EPOCH};

/// In seconds.
pub const KEPT: f64 = 900.0;
const MOST: usize = 8192;

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub enum Kind {
    /// A program was started.
    Spawn,
    DbusOpen,
    PulseOpen,
    /// The user changed something.
    User,
    /// ASM repaired or restarted something.
    Asm,
    /// The headset or an app came or went.
    Event,
}

impl Kind {
    pub fn as_str(self) -> &'static str {
        match self {
            Kind::Spawn => "spawn",
            Kind::DbusOpen => "dbus-open",
            Kind::PulseOpen => "pulse-open",
            Kind::User => "user",
            Kind::Asm => "asm",
            Kind::Event => "event",
        }
    }

    /// Whether it explains what follows rather than needs an explanation.
    pub fn explains(self) -> bool {
        matches!(self, Kind::User | Kind::Asm | Kind::Event)
    }
}

#[derive(Clone, Debug, PartialEq)]
pub struct Entry {
    /// In seconds since 1970.
    pub at: f64,
    pub kind: Kind,
    pub key: String,
}

static ENTRIES: Mutex<VecDeque<Entry>> = Mutex::new(VecDeque::new());
/// How often each place in the code logged; None while nobody asks.
static LOGGED: Mutex<Option<HashMap<String, u32>>> = Mutex::new(None);
static STARTED: LazyLock<f64> = LazyLock::new(now);

fn lock<T>(m: &Mutex<T>) -> MutexGuard<'_, T> {
    m.lock().unwrap_or_else(PoisonError::into_inner)
}

pub fn now() -> f64 {
    SystemTime::now().duration_since(UNIX_EPOCH).unwrap_or_default().as_secs_f64()
}

/// When this process started to take notes.
pub fn started() -> f64 {
    *STARTED
}

pub fn note(kind: Kind, key: impl Into<String>) {
    note_at(now(), kind, key);
}

pub fn note_at(at: f64, kind: Kind, key: impl Into<String>) {
    LazyLock::force(&STARTED);
    let mut entries = lock(&ENTRIES);
    while entries.len() >= MOST || entries.front().is_some_and(|e| e.at < at - KEPT) {
        entries.pop_front();
    }
    entries.push_back(Entry { at, kind, key: key.into() });
}

/// The last quarter of an hour.
pub fn lately(now: f64) -> Vec<Entry> {
    lock(&ENTRIES).iter().filter(|e| e.at >= now - KEPT).cloned().collect()
}

/// Notes a program that is started.
pub fn spawned<S: AsRef<str>>(argv: &[S]) {
    note(Kind::Spawn, command_key(argv));
}

/// The program and up to two words after it that are commands or options.
fn command_key<S: AsRef<str>>(argv: &[S]) -> String {
    let [program, args @ ..] = argv else { return "?".into() };
    let word = |a: &str| {
        let bare = a.strip_prefix("--").or(a.strip_prefix('-')).unwrap_or(a);
        let plain = |c: u8| c.is_ascii_lowercase() || c.is_ascii_digit() || matches!(c, b'_' | b'-');
        bare.len() <= 24 && bare.starts_with(|c: char| c.is_ascii_lowercase()) && bare.bytes().all(plain)
    };
    let name = program.as_ref().rsplit('/').next().unwrap_or_default();
    let words = args.iter().map(AsRef::as_ref).take(2).take_while(|a| word(a));
    std::iter::once(name).chain(words).collect::<Vec<_>>().join(" ")
}

/// Counts log lines from now on, or no more.
pub fn count_logs(on: bool) {
    *lock(&LOGGED) = on.then(HashMap::new);
}

pub(crate) fn logged(r: &log::Record) {
    if let Some(counts) = &mut *lock(&LOGGED) {
        // Where it is logged and not the text, which may name a device.
        let key = format!("{} {}: line {}", r.target(), r.level(), r.line().unwrap_or(0));
        *counts.entry(key).or_default() += 1;
    }
}

/// The counts since the last time.
pub fn take_logged() -> HashMap<String, u32> {
    lock(&LOGGED).as_mut().map(std::mem::take).unwrap_or_default()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn commands_lose_what_is_personal() {
        for (argv, want) in [
            (&["/usr/bin/pw-dump"][..], "pw-dump"),
            (&["pactl", "--format=json", "list"], "pactl"),
            (&["systemctl", "--user", "restart", "x"], "systemctl --user restart"),
            (&["pw-link", "-d", "alsa_output.usb-X"], "pw-link -d"),
            (&["ffprobe", "/home/u/a.mkv"], "ffprobe"),
            (&["pw-metadata", "-n", "Settings"], "pw-metadata -n"),
            (&[], "?"),
        ] {
            assert_eq!(command_key(argv), want);
        }
    }

    #[test]
    fn notes_do_not_last() {
        note_at(1000.0, Kind::User, "old");
        note_at(1000.0 + KEPT + 1.0, Kind::Spawn, "new");
        let keys: Vec<_> = lately(1000.0).into_iter().map(|e| e.key).filter(|k| k == "old" || k == "new").collect();
        assert_eq!(keys, ["new"]);
    }
}
