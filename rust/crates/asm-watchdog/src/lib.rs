//! Keeps the channels playing: every 5 s it restarts dead loopbacks, makes
//! the links that are missing and lets the headset sleep when nothing plays
//! ([`Watchdog::run`]). It also moves the default output when the headset
//! comes and goes.
//!
//! The tick stays periodic although the live graph could say when something
//! changed: every threshold here counts ticks, and a tick makes and cuts
//! links itself, so waking on those would make it feed itself.

mod deps;
mod redirect;
mod ticks;

pub use deps::*;
pub use ticks::*;

use asm_base::Clock;
use asm_session::IdleTracker;
use std::sync::{Arc, Mutex, MutexGuard};

/// Shared between the thread in [`Watchdog::run`] and the ones reporting
/// that the headset came or went.
pub struct Watchdog {
    pub engine: Arc<dyn Engine>,
    pub loopbacks: Arc<dyn Loopbacks>,
    pub sonar: Arc<dyn Sonar>,
    pub pulse: Arc<dyn Pulse>,
    pub clock: Arc<dyn Clock>,
    pub timers: Arc<dyn Timers>,
    state: Mutex<State>,
}

#[derive(Default)]
struct State {
    /// None until the watchdog runs.
    idle: Option<IdleTracker>,
    /// Cancels the redirect that is due.
    offline_redirect: Option<Cancel>,
    /// Where the sound went when the headset left.
    redirected_to: Option<String>,
    /// The headset was on, or the default output was moved away from it,
    /// since PipeWire started.
    settled: bool,
    /// The saved device that was last reported to match no output.
    unresolved_device: Option<String>,
}

impl Watchdog {
    pub fn new(
        engine: Arc<dyn Engine>, loopbacks: Arc<dyn Loopbacks>, sonar: Arc<dyn Sonar>, pulse: Arc<dyn Pulse>,
        clock: Arc<dyn Clock>, timers: Arc<dyn Timers>,
    ) -> Watchdog {
        Watchdog { engine, loopbacks, sonar, pulse, clock, timers, state: Mutex::default() }
    }

    fn state(&self) -> MutexGuard<'_, State> {
        self.state.lock().unwrap_or_else(|e| e.into_inner())
    }

    /// The idle detector; None before the watchdog runs.
    pub fn idle_tracker(&self) -> Option<IdleTracker> {
        self.state().idle.clone()
    }

    /// Minutes without sound until the headset may sleep; 0 is never.
    fn idle_off_minutes(&self) -> i64 {
        let v = self.engine.setting("headset_idle_off_minutes");
        asm_base::pyfmt::int_of(&v).unwrap_or(0).max(0)
    }
}
