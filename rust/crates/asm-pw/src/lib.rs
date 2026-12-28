//! ASM's PipeWire / PulseAudio tooling: reading the graph, linking nodes,
//! choosing sinks, moving streams, and the WirePlumber workarounds.
//!
//! Pure logic takes its inputs as values. What runs a command, reads the
//! graph or remembers something between calls is a method of [`Tools`].

mod devices;
mod ducking;
mod dump;
mod external;
mod gamepad;
mod links;
mod options;
mod pulse;
mod quirks;
mod reconfig;
mod redirect_target;
mod routing;
mod sinks;
mod swdsp;
#[cfg(test)]
mod tests;

pub use devices::*;
pub use ducking::*;
pub use dump::*;
pub use external::*;
pub use gamepad::*;
pub use links::*;
pub use options::*;
pub use pulse::*;
pub use quirks::*;
pub use reconfig::*;
pub use redirect_target::*;
pub use routing::*;
pub use sinks::*;
pub use swdsp::*;

pub use asm_pwlive::{Dump, Live};

use asm_base::{Clock, Cmd, ExecRunner, Output, RealClock, RunError, Runner, Value};
use std::collections::{HashMap, HashSet};
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex, MutexGuard};
use std::time::{Duration, SystemTime};

pub type Result<T> = std::result::Result<T, RunError>;

/// The command layer, plus what is remembered between calls. Shared by
/// reference between threads; its lock is never held over a command.
pub struct Tools {
    pub runner: Arc<dyn Runner>,
    pub clock: Arc<dyn Clock>,
    /// The in-process graph; without it (or while it is disconnected) the
    /// graph comes from `pw-dump`.
    pub live: Option<Arc<Live>>,
    /// What runs a command on the host from inside a container
    /// (`["distrobox-host-exec"]`); empty elsewhere.
    pub host_exec: Vec<String>,
    /// `$PIPEWIRE_CONFIG_NAME`, which a host-side pw-link does not inherit.
    pub pipewire_config_name: String,
    /// `~/.config/arctis_manager`.
    pub config_dir: PathBuf,
    stopping: AtomicBool,
    state: Mutex<State>,
}

#[derive(Default)]
struct State {
    host_link_works: bool,
    host_link_logged: HashSet<(String, String)>,
    link_repairs: HashMap<(i64, i64), f64>,
    props_repairs: HashMap<String, f64>,
    positional_logged: HashSet<(String, String)>,
    /// Sink -> (last reset, wait before the next one).
    resets: HashMap<String, (f64, f64)>,
    profile_attempts: HashSet<(String, String)>,
    last_profile_check: f64,
    external_output: Option<((SystemTime, u64), String)>,
    /// Node id -> (what it was read for, its params).
    params: HashMap<i64, (dump::NodeStamp, Value)>,
}

impl Tools {
    /// Real commands on the system clock, without the live graph.
    pub fn new(config_dir: impl Into<PathBuf>) -> Tools {
        Tools::with(Arc::new(ExecRunner), Arc::new(RealClock), config_dir)
    }

    pub fn with(
        runner: Arc<dyn Runner>, clock: Arc<dyn Clock>, config_dir: impl Into<PathBuf>,
    ) -> Tools {
        Tools {
            runner,
            clock,
            live: None,
            host_exec: Vec::new(),
            pipewire_config_name: String::new(),
            config_dir: config_dir.into(),
            stopping: AtomicBool::new(false),
            state: Mutex::default(),
        }
    }

    pub fn with_live(mut self, live: Arc<Live>) -> Tools {
        self.live = Some(live);
        self
    }

    /// From here on nothing waits for a sink that is not there: its card may
    /// be going away as well.
    pub fn shut_down(&self) {
        self.stopping.store(true, Ordering::Relaxed);
    }

    fn state(&self) -> MutexGuard<'_, State> {
        self.state.lock().unwrap_or_else(|e| e.into_inner())
    }

    pub(crate) fn stopping(&self) -> bool {
        self.stopping.load(Ordering::Relaxed)
    }

    pub(crate) fn run<S: AsRef<str>>(&self, timeout: f64, argv: &[S]) -> Result<Output> {
        self.runner.run(&Cmd::new(argv).timeout(timeout))
    }

    /// The live graph's generation, for [`Tools::wait_graph`]. Take it before
    /// looking at the graph, so that no change is missed.
    pub fn graph_generation(&self) -> u64 {
        self.live.as_ref().map_or(0, |l| l.wait_change(0, Duration::ZERO))
    }

    /// Waits until the graph is no longer at generation `seen`, at most
    /// `seconds`; without the live graph it just sleeps.
    pub fn wait_graph(&self, seen: u64, seconds: f64) {
        match &self.live {
            Some(l) => {
                l.wait_change(seen, Duration::from_secs_f64(seconds.max(0.0)));
            }
            None => self.clock.sleep(seconds),
        }
    }
}
