//! Noticing sustained audio glitches and suggesting a larger buffer (#183).

use asm_base::{Cmd, Runner};
use std::collections::HashMap;

/// Seconds between two looks at the counters.
pub const XRUN_SAMPLE_PERIOD: f64 = 60.0;
const MIN_PER_SAMPLE: i64 = 3;
const CONSECUTIVE: u32 = 3;

/// Parts of the names of the nodes whose glitches count.
pub const XRUN_NODE_FRAGMENTS: [&str; 2] = ["virtual-surround-7.1-hesuvi", "sonar-"];

pub const NOTIFY_XRUNS_ARGV: [&str; 5] = [
    "notify-send",
    "-a",
    "Arctis Sound Manager",
    "Audio glitches detected",
    "The Spatial Audio processing is struggling to keep up, which sounds like crackling. \
     Settings → Audio stability (buffer size) can fix it, at the cost of slightly more latency.",
];

#[derive(Default)]
pub struct XrunWatch {
    previous: HashMap<String, i64>,
    streak: u32,
}

impl XrunWatch {
    /// Nothing plays: what the counters say next starts a new streak.
    pub fn idle(&mut self) {
        *self = XrunWatch::default();
    }

    /// Takes one sample of the counters (none: skipped); true when the user
    /// should be told.
    pub fn step(&mut self, current: HashMap<String, i64>) -> bool {
        if current.is_empty() {
            return false;
        }
        // A node seen for the first time has no past to compare with.
        let grown = |(name, n): (&String, &i64)| (n - self.previous.get(name).unwrap_or(n)).max(0);
        let new: i64 = current.iter().map(grown).sum();
        self.previous = current;
        self.streak = if new >= MIN_PER_SAMPLE { self.streak + 1 } else { 0 };
        if self.streak < CONSECUTIVE {
            return false;
        }
        log::warn!(
            "Audio glitches: {new} xruns/min sustained over {CONSECUTIVE} samples on the surround chain — \
             suggesting stability mode (#183)"
        );
        true
    }
}

/// What there is to say about the glitches at one time.
pub enum XrunSample {
    /// The user has set a buffer size: there is nothing to suggest.
    Settled,
    /// No application plays.
    Idle,
    Counts(HashMap<String, i64>),
}

/// Samples until the user was told once, or `wait` (given the seconds to the
/// next sample) says to stop.
pub fn watch_xruns(
    mut wait: impl FnMut(f64) -> bool,
    mut sample: impl FnMut() -> XrunSample,
    notify: impl FnOnce(),
) {
    let mut watch = XrunWatch::default();
    while wait(XRUN_SAMPLE_PERIOD) {
        match sample() {
            XrunSample::Settled => {}
            XrunSample::Idle => watch.idle(),
            XrunSample::Counts(counts) => {
                if watch.step(counts) {
                    return notify();
                }
            }
        }
    }
}

pub fn notify_xruns(runner: &dyn Runner) {
    if let Err(e) = runner.run(&Cmd::new(&NOTIFY_XRUNS_ARGV).timeout(5.0)) {
        log::debug!("notify-send unavailable: {e}");
    }
}
