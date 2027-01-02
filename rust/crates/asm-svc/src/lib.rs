//! The one place ASM starts, stops, restarts, enables or queries a service,
//! under `systemd --user` or dinit.

mod coalesce;
mod container;

pub use container::{Lookup, container_env, host_exec};

use asm_base::activity::{self, Kind};
use asm_base::{Clock, Cmd, ExecRunner, Output, RealClock, RunError, Runner, assets, pyfmt, run};
use std::path::{Path, PathBuf};
use std::sync::{Arc, OnceLock};

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Init {
    Systemd,
    Dinit,
    Unknown,
}

impl Init {
    pub fn as_str(self) -> &'static str {
        match self {
            Init::Systemd => "systemd",
            Init::Dinit => "dinit",
            Init::Unknown => "unknown",
        }
    }
}

/// `shutil.which` with an absolute answer.
pub type Which = Arc<dyn Fn(&str) -> Option<String> + Send + Sync>;

/// The real `Which`.
pub fn system_which() -> Which {
    Arc::new(|name| {
        let p = run::which(name)?;
        Some(std::path::absolute(&p).unwrap_or(p).to_string_lossy().into_owned())
    })
}

/// The real service name of a logical one under `init`; None when it does not
/// exist there. Names ASM does not know pass through.
pub fn resolve(logical: &str, init: Init) -> Option<&str> {
    match (logical, init) {
        ("filter-chain", Init::Dinit) => Some("pipewire-filter-chain"),
        ("arctis-gui", Init::Systemd) => Some("app-ArctisManager"),
        ("arctis-gui", _) => None,
        _ => Some(logical),
    }
}

/// Restarting any of these rebuilds the audio graph.
const GRAPH_REBUILDING: [&str; 5] =
    ["filter-chain", "pipewire", "pipewire-pulse", "wireplumber", "arctis-manager"];

const QUERY_TIMEOUT: f64 = 5.0;
const RAW_TIMEOUT: f64 = 10.0;

/// PID 1's name, then which manager is installed.
pub fn detect_init(which: &Which) -> Init {
    match std::fs::read_to_string("/proc/1/comm").as_deref().map(str::trim) {
        Ok("dinit") => return Init::Dinit,
        Ok("systemd") => return Init::Systemd,
        _ => {}
    }
    if which("systemctl").is_some() {
        Init::Systemd
    } else if which("dinitctl").is_some() {
        Init::Dinit
    } else {
        Init::Unknown
    }
}

/// Where dinit looks for user services, `config` being `~/.config`.
pub fn dinit_dirs(config: &Path) -> Vec<PathBuf> {
    vec![config.join("dinit.d"), "/etc/dinit.d".into(), "/usr/lib/dinit.d".into()]
}

/// Whether a `*.waits-for.d` or `boot.d` in `dirs` names the service.
pub fn dinit_service_enabled(dirs: &[PathBuf], service: &str) -> bool {
    dirs.iter().any(|base| {
        let waits = std::fs::read_dir(base).into_iter().flatten().flatten();
        waits
            .filter(|e| e.file_name().to_string_lossy().ends_with(".waits-for.d"))
            .any(|e| e.path().join(service).exists())
            || base.join("boot.d").join(service).exists()
    })
}

#[derive(Clone, Copy, Debug, Default)]
pub struct Opts {
    /// Seconds; None waits for as long as it takes.
    pub timeout: Option<f64>,
    /// Restart even if filter-chain was restarted a moment ago.
    pub force: bool,
}

impl Opts {
    pub fn timeout(seconds: f64) -> Self {
        Opts { timeout: Some(seconds), force: false }
    }
    pub fn force(mut self) -> Self {
        self.force = true;
        self
    }
}

pub type Hook = Box<dyn Fn() -> Result<(), String> + Send + Sync>;

pub struct Controller {
    runner: Arc<dyn Runner>,
    clock: Arc<dyn Clock>,
    which: Which,
    init: OnceLock<Init>,
    dinit_dirs: Vec<PathBuf>,
    /// Holds the lock and stamp that merge filter-chain restarts.
    runtime_dir: PathBuf,
    /// Tells the other processes that the graph is about to be rebuilt.
    pub begin_reconfig: Option<Hook>,
    /// Silences the filter chain before it is restarted.
    pub quiesce_filter_chain: Option<Hook>,
}

impl Default for Controller {
    fn default() -> Self {
        Self::new()
    }
}

impl Controller {
    /// A controller of the real system.
    pub fn new() -> Self {
        Self::with(Arc::new(ExecRunner), Arc::new(RealClock), system_which())
    }

    /// A controller over the given system; commands get the absolute path
    /// `which` answers.
    pub fn with(runner: Arc<dyn Runner>, clock: Arc<dyn Clock>, which: Which) -> Self {
        let runtime = std::env::var_os("XDG_RUNTIME_DIR").filter(|d| !d.is_empty());
        Controller {
            runner,
            clock,
            which,
            init: OnceLock::new(),
            dinit_dirs: dinit_dirs(&assets::home().join(".config")),
            runtime_dir: runtime.map_or_else(|| "/tmp".into(), PathBuf::from),
            begin_reconfig: None,
            quiesce_filter_chain: None,
        }
    }

    /// Fixes the init system instead of detecting it.
    pub fn with_init(self, init: Init) -> Self {
        Controller { init: init.into(), ..self }
    }
    pub fn with_dinit_dirs(self, dinit_dirs: Vec<PathBuf>) -> Self {
        Controller { dinit_dirs, ..self }
    }
    pub fn with_runtime_dir(self, runtime_dir: impl Into<PathBuf>) -> Self {
        Controller { runtime_dir: runtime_dir.into(), ..self }
    }

    pub fn init(&self) -> Init {
        *self.init.get_or_init(|| detect_init(&self.which))
    }

    /// The init system, if its control program is installed.
    fn manager(&self) -> Option<Init> {
        let init = self.init();
        let tool = match init {
            Init::Systemd => "systemctl",
            Init::Dinit => "dinitctl",
            Init::Unknown => return None,
        };
        (self.which)(tool).map(|_| init)
    }

    /// Whether services can be controlled here at all: not under OpenRC, for
    /// one (#320).
    pub fn manager_available(&self) -> bool {
        self.manager().is_some()
    }

    fn exec(&self, argv: &[&str], timeout: Option<f64>) -> Result<Output, RunError> {
        let mut cmd = Cmd::new(argv);
        if let Some(path) = argv.first().and_then(|a| (self.which)(a)) {
            cmd.argv[0] = path;
        }
        if let Some(t) = timeout {
            cmd = cmd.timeout(t);
        }
        self.runner.run(&cmd)
    }

    fn run(&self, argv: &[&str], timeout: Option<f64>) -> bool {
        let line = argv.join(" ");
        match self.exec(argv, timeout) {
            Ok(o) if o.ok() => return true,
            Ok(o) => log::warn!("service_control: {line} failed (rc={}) {}", o.code, o.err().trim()),
            Err(RunError::NotFound(_)) => {
                log::warn!("service_control: {} not found — skipping {line}", argv[0])
            }
            Err(RunError::Timeout(_)) => log::warn!("service_control: {line} timed out"),
            Err(e) => log::warn!("service_control: {line} errored: {e}"),
        }
        false
    }

    /// Runs a literal command; None when it could not be run or took over
    /// ten seconds.
    pub fn run_raw(&self, argv: &[&str]) -> Option<Output> {
        self.exec(argv, Some(RAW_TIMEOUT))
            .inspect_err(|e| log::warn!("service_control: run_raw({}) failed: {e}", argv.join(" ")))
            .ok()
    }

    /// With `no_block` the job is only queued: true means it was accepted.
    fn action(&self, verb: &str, services: &[&str], timeout: Option<f64>, no_block: bool) -> bool {
        let Some(init) = self.manager() else {
            log::warn!(
                "service_control: no usable init manager — skipping {verb} {}", services.join(" ")
            );
            return false;
        };
        let real: Vec<&str> = services.iter().filter_map(|s| resolve(s, init)).collect();
        if real.is_empty() {
            return true;
        }
        activity::note(Kind::Asm, format!("service:{verb}"));
        if init == Init::Systemd {
            let flags: &[&str] = if no_block { &["--no-block"] } else { &[] };
            return self.run(&[&["systemctl", "--user", verb], flags, &real[..]].concat(), timeout);
        }
        let flags: &[&str] = if no_block { &["--no-wait"] } else { &[] };
        // Every service gets its turn, whatever happened to the one before.
        real.iter().filter(|s| !self.run(&[&["dinitctl", verb], flags, &[**s]].concat(), timeout)).count() == 0
    }

    /// Restarts services, warning the other processes when that rebuilds the
    /// graph. A lone filter-chain restart just after another one is skipped
    /// (and counts as done) unless forced.
    #[track_caller]
    pub fn restart(&self, opts: Opts, services: &[&str]) -> bool {
        if services.contains(&"filter-chain") {
            // A chain that keeps restarting looks the same from outside
            // whatever asks for it (#490).
            let by = std::panic::Location::caller();
            log::info!("service_control: restarting {} (asked by {}:{})", services.join(", "), by.file(), by.line());
        }
        self.restart_if(opts, services, || {
            coalesce::should_restart(&self.runtime_dir, self.clock.as_ref())
        })
    }

    fn restart_if(&self, opts: Opts, services: &[&str], due: impl FnOnce() -> bool) -> bool {
        if services.iter().any(|s| GRAPH_REBUILDING.contains(s))
            && let Some(Err(e)) = self.begin_reconfig.as_ref().map(|f| f())
        {
            log::warn!("service_control: could not open the reconfig window: {e}");
        }
        if services.contains(&"filter-chain") && self.manager_available() {
            if services.len() == 1 && !opts.force && !due() {
                log::info!(
                    "service_control: filter-chain restart absorbed by a concurrent/recent one (#233)"
                );
                return true;
            }
            if let Some(Err(e)) = self.quiesce_filter_chain.as_ref().map(|f| f()) {
                log::warn!("service_control: could not quiesce filter-chain: {e}");
            }
        }
        self.action("restart", services, opts.timeout, false)
    }

    pub fn start(&self, opts: Opts, services: &[&str]) -> bool {
        self.action("start", services, opts.timeout, false)
    }

    pub fn stop(&self, opts: Opts, services: &[&str]) -> bool {
        self.action("stop", services, opts.timeout, false)
    }

    /// Queues the stop and returns without waiting for it. At logout systemd
    /// holds the daemon's stop back until the tray is gone, so a tray that
    /// waits for it waits for itself (#478).
    pub fn stop_no_block(&self, opts: Opts, services: &[&str]) -> bool {
        self.action("stop", services, opts.timeout, true)
    }

    pub fn enable(&self, service: &str, now: bool) -> bool {
        let Some(init) = self.manager() else {
            log::warn!("service_control: no usable init manager — skipping enable {service}");
            return false;
        };
        let Some(real) = resolve(service, init) else { return true };
        match (init, now) {
            (Init::Systemd, true) => self.run(&["systemctl", "--user", "enable", "--now", real], None),
            (Init::Systemd, false) => self.run(&["systemctl", "--user", "enable", real], None),
            _ => {
                let ok = self.run(&["dinitctl", "enable", real], None);
                (!now || self.run(&["dinitctl", "start", real], None)) && ok
            }
        }
    }

    pub fn disable(&self, service: &str) -> bool {
        let Some(init) = self.manager() else { return false };
        match (resolve(service, init), init) {
            (None, _) => true,
            (Some(real), Init::Systemd) => self.run(&["systemctl", "--user", "disable", real], None),
            (Some(real), _) => self.run(&["dinitctl", "disable", real], None),
        }
    }

    /// The output of a status query, None when there is no answer.
    fn query(&self, what: &str, service: &str, argv: &[&str]) -> Option<String> {
        match self.exec(argv, Some(QUERY_TIMEOUT)) {
            Ok(o) => Some(o.out()),
            Err(RunError::Timeout(_)) => {
                log::warn!("service_control: {what}({service}) timed out");
                None
            }
            Err(e) => {
                log::debug!("service_control: {what}({service}) query failed: {e}");
                None
            }
        }
    }

    pub fn is_active(&self, service: &str) -> bool {
        let Some(init) = self.manager() else { return false };
        let Some(real) = resolve(service, init) else { return false };
        if init == Init::Systemd {
            let out = self.query("is_active", service, &["systemctl", "--user", "is-active", real]);
            return out.is_some_and(|o| o.trim() == "active");
        }
        let out = self.query("is_active", service, &["dinitctl", "status", real]);
        out.is_some_and(|o| o.contains("STARTED"))
    }

    pub fn is_enabled(&self, service: &str) -> bool {
        let Some(init) = self.manager() else { return false };
        let Some(real) = resolve(service, init) else { return false };
        if init == Init::Dinit {
            return dinit_service_enabled(&self.dinit_dirs, real);
        }
        let out = self.query("is_enabled", service, &["systemctl", "--user", "is-enabled", real]);
        out.is_some_and(|o| o.trim() == "enabled")
    }

    pub fn daemon_reload(&self) -> bool {
        self.manager() != Some(Init::Systemd)
            || self.run(&["systemctl", "--user", "daemon-reload"], None)
    }

    /// How often systemd restarted the service by itself.
    pub fn nrestarts(&self, service: &str) -> Option<i64> {
        if self.manager() != Some(Init::Systemd) {
            return None;
        }
        let real = resolve(service, Init::Systemd)?;
        let argv = ["systemctl", "--user", "show", real, "-p", "NRestarts"];
        let out = self.query("NRestarts", service, &argv)?;
        out.lines().find_map(|l| l.strip_prefix("NRestarts=")).and_then(pyfmt::int)
    }
}

#[cfg(test)]
mod tests;
