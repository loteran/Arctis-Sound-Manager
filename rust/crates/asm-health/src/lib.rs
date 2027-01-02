//! Noticing that the audio stopped working, and repairing it: PipeWire that
//! no longer answers, a filter-chain that is down, and sustained glitches.

mod iso;
mod xruns;

pub use iso::{iso_utc, parse_iso};
pub use xruns::{
    NOTIFY_XRUNS_ARGV, XRUN_NODE_FRAGMENTS, XRUN_SAMPLE_PERIOD, XrunSample, XrunWatch, notify_xruns, watch_xruns,
};

use asm_base::{Clock, Dict, Value, dict};
use asm_svc::{Controller, Opts};
use std::sync::{Arc, Mutex, MutexGuard, PoisonError};

/// Failed pw-dumps in a row that make a stall; fewer when pulse calls timed
/// out as well not long ago.
const STALL_THRESHOLD: u32 = 3;
const STALL_THRESHOLD_AFTER_PULSE_TIMEOUT: u32 = 2;
const PULSE_TIMEOUT_WINDOW: f64 = 60.0;
/// Ticks the first repair step gets before the second is taken.
const STEP_2_AFTER_TICKS: u32 = 2;
const MAX_AUTO_REPAIRS_PER_HOUR: usize = 2;
const COOLDOWN: f64 = 600.0;
/// How often filter-chain is looked at while all is well.
const PROBE_INTERVAL: f64 = 30.0;

/// What a repair restarts, the gentler one first.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Step {
    FilterChain,
    Wireplumber,
}

impl Step {
    pub fn as_str(self) -> &'static str {
        match self {
            Step::FilterChain => "filter-chain",
            Step::Wireplumber => "wireplumber",
        }
    }
}

/// Restarts what a step names; true when it worked.
pub type Restart = Box<dyn Fn(Step) -> bool + Send + Sync>;

/// The [`Restart`] of the real services. The filter-chain is restarted even
/// right after another restart (#233): here that one did not help.
pub fn restart_service(services: Arc<Controller>) -> Restart {
    Box::new(move |step| {
        let opts = Opts::default();
        let opts = if step == Step::FilterChain { opts.force() } else { opts };
        services.restart(opts, &[step.as_str()])
    })
}

#[derive(Clone, Debug)]
struct Repair {
    at: String,
    what: Step,
    ok: bool,
    auto: bool,
}

/// How far the repair of the current stall went.
#[derive(Clone, Copy, PartialEq, Eq)]
enum Ladder {
    Idle,
    /// The filter-chain was restarted that many ticks ago.
    FilterChain(u32),
    Wireplumber,
}

struct State {
    failures: u32,
    stalled: bool,
    /// Restarts under way: the tick's and one the user asked for may overlap.
    running: u32,
    ladder: Ladder,
    repairs: Vec<f64>,
    cooldown_until: f64,
    pulse_timeouts: u64,
    pulse_timeout_at: Option<f64>,
    last_repair: Option<Repair>,
    filter_chain: Option<bool>,
    probed_at: f64,
}

impl State {
    fn name(&self) -> &'static str {
        if self.running > 0 || (matches!(self.ladder, Ladder::FilterChain(_)) && self.failures > 0) {
            "repairing"
        } else if self.stalled {
            "stalled"
        } else {
            "ok"
        }
    }
}

/// Watches PipeWire and decides when to restart what.
pub struct AudioHealth {
    clock: Arc<dyn Clock>,
    restart: Restart,
    state: Mutex<State>,
}

/// What the health report needs besides [`AudioHealth`].
#[derive(Default)]
pub struct Snapshot<'a> {
    /// Whether the headset is on; None without one.
    pub headset_online: Option<bool>,
    /// "hidraw" or "libusb"; anything else is reported as null.
    pub transport: &'a str,
    pub settings_findings: &'a [String],
}

impl AudioHealth {
    pub fn new(clock: Arc<dyn Clock>, restart: Restart) -> Self {
        let state = State {
            failures: 0,
            stalled: false,
            running: 0,
            ladder: Ladder::Idle,
            repairs: Vec::new(),
            cooldown_until: 0.0,
            pulse_timeouts: 0,
            pulse_timeout_at: None,
            last_repair: None,
            filter_chain: None,
            probed_at: 0.0,
        };
        AudioHealth { clock, restart, state: Mutex::new(state) }
    }

    fn lock(&self) -> MutexGuard<'_, State> {
        self.state.lock().unwrap_or_else(PoisonError::into_inner)
    }

    /// "ok", "stalled" or "repairing".
    pub fn state(&self) -> &'static str {
        self.lock().name()
    }

    /// One watchdog tick: `pw_ok` says whether pw-dump could be read,
    /// `pulse_timeouts` counts all timed out pulse calls so far. Runs the
    /// repair that is due and looks at the filter-chain; both may block.
    pub fn tick(&self, pw_ok: bool, pulse_timeouts: u64, auto_repair: bool, is_active: impl Fn(&str) -> bool) {
        self.record_pulse_timeouts(pulse_timeouts);
        if let Some(step) = self.record_pw_dump(pw_ok, auto_repair) {
            self.run_step(step, true);
        }
        let now = self.clock.monotonic();
        {
            let mut s = self.lock();
            if pw_ok && now - s.probed_at < PROBE_INTERVAL && s.filter_chain.is_some() {
                return;
            }
            s.probed_at = now;
        }
        let active = is_active("filter-chain");
        self.lock().filter_chain = Some(active);
    }

    fn record_pulse_timeouts(&self, total: u64) {
        let now = self.clock.monotonic();
        let mut s = self.lock();
        if total > s.pulse_timeouts {
            s.pulse_timeout_at = Some(now);
            log::warn!("audio health: pulse queue timed out ({total} total)");
        }
        s.pulse_timeouts = total;
    }

    /// Takes note of one pw-dump and returns the repair to run now.
    fn record_pw_dump(&self, ok: bool, auto_repair: bool) -> Option<Step> {
        let now = self.clock.monotonic();
        let mut s = self.lock();
        if ok {
            if s.stalled || s.ladder != Ladder::Idle {
                log::info!("audio health: pw-dump readable again, PipeWire recovered");
            }
            if s.ladder != Ladder::Idle {
                s.cooldown_until = s.cooldown_until.max(now + COOLDOWN);
            }
            (s.failures, s.stalled, s.ladder) = (0, false, Ladder::Idle);
            return None;
        }
        s.failures += 1;
        let threshold = match s.pulse_timeout_at {
            Some(at) if now - at <= PULSE_TIMEOUT_WINDOW => STALL_THRESHOLD_AFTER_PULSE_TIMEOUT,
            _ => STALL_THRESHOLD,
        };
        if s.failures < threshold {
            return None;
        }
        if !s.stalled {
            s.stalled = true;
            log::warn!("audio health: PipeWire looks stalled ({} consecutive pw-dump failures)", s.failures);
        }
        if let Ladder::FilterChain(ticks) = &mut s.ladder {
            *ticks += 1;
        }
        if !auto_repair {
            return None;
        }
        match s.ladder {
            Ladder::Idle if now >= s.cooldown_until => {
                s.repairs.retain(|at| now - at < 3600.0);
                if s.repairs.len() >= MAX_AUTO_REPAIRS_PER_HOUR {
                    log::warn!(
                        "audio health: stalled but {MAX_AUTO_REPAIRS_PER_HOUR} automatic repairs already ran \
                         this hour — not repairing again"
                    );
                    return None;
                }
                s.repairs.push(now);
                s.ladder = Ladder::FilterChain(0);
                log::warn!("audio health: auto-repair step 1, restarting the filter-chain");
                Some(Step::FilterChain)
            }
            Ladder::FilterChain(ticks) if ticks >= STEP_2_AFTER_TICKS => {
                s.ladder = Ladder::Wireplumber;
                s.cooldown_until = now + COOLDOWN;
                log::warn!(
                    "audio health: still stalled after the filter-chain restart, auto-repair step 2, \
                     restarting WirePlumber"
                );
                Some(Step::Wireplumber)
            }
            _ => None,
        }
    }

    fn run_step(&self, what: Step, auto: bool) -> bool {
        self.lock().running += 1;
        let ok = (self.restart)(what);
        let at = iso_utc(self.clock.wall());
        {
            let mut s = self.lock();
            s.running -= 1;
            s.last_repair = Some(Repair { at, what, ok, auto });
        }
        log::info!(
            "audio health: {} restart {} ({})",
            what.as_str(),
            if ok { "succeeded" } else { "FAILED" },
            if auto { "auto" } else { "manual" }
        );
        ok
    }

    /// Restarts everything at once because the user asked; returns the D-Bus
    /// reply `{"ok", "steps", "error"}`.
    pub fn repair_now(&self) -> String {
        let mut error = None;
        let mut steps = Vec::new();
        for step in [Step::FilterChain, Step::Wireplumber] {
            let ok = self.run_step(step, false);
            steps.push(dict! {"what" => step.as_str(), "ok" => ok});
            if !ok {
                error = Some(format!("restart of {} failed", step.as_str()));
            }
        }
        self.lock().ladder = Ladder::Idle;
        Value::from(dict! {"ok" => error.is_none(), "steps" => steps, "error" => error}).dumps()
    }

    /// The report the GUI shows (D-Bus GetHealth / HealthChanged).
    pub fn json(&self, snapshot: &Snapshot) -> String {
        let headset = match snapshot.headset_online {
            None => "absent",
            Some(true) => "online",
            Some(false) => "offline",
        };
        let transport = Some(snapshot.transport).filter(|t| matches!(*t, "libusb" | "hidraw"));
        let s = self.lock();
        let filter_chain = match s.filter_chain {
            None => "unknown",
            Some(true) => "ok",
            Some(false) => "down",
        };
        let last_repair = s.last_repair.as_ref().map(|r| -> Dict {
            dict! {"at" => &r.at, "what" => r.what.as_str(), "ok" => r.ok, "auto" => r.auto}
        });
        Value::from(dict! {
            "pipewire" => s.name(),
            "filter_chain" => filter_chain,
            "transport" => transport,
            "headset" => headset,
            "consecutive_failures" => i64::from(s.failures),
            "last_repair" => last_repair,
            "settings_findings" => snapshot.settings_findings.to_vec(),
        })
        .dumps()
    }
}

#[cfg(test)]
mod tests;
