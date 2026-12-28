//! Safe mode: when filter-chain keeps crashing with our files, they are set
//! aside and sound goes on without the EQ. It ends when the user asks, or
//! once after ASM or PipeWire was updated.

use crate::Runtime;
use asm_base::{Cmd, Value, dict, pyfmt};
use asm_pw::{Dump, pw_node_exists};
use asm_pwconf::write_conf;
use asm_svc::{Init, Opts};
use std::path::{Path, PathBuf};

const FILTER_CHAIN: &str = "filter-chain";
const RESTART_TIMEOUT: f64 = 15.0;
/// systemd gives up after this many restarts by itself.
const CRASH_LOOP: i64 = 3;

const CONFS: [&str; 8] = [
    "sink-virtual-surround-7.1-hesuvi-media.conf",
    "sink-virtual-surround-7.1-hesuvi.conf",
    "sonar-chat-eq.conf",
    "sonar-game-eq.conf",
    "sonar-media-eq.conf",
    "sonar-micro-eq.conf",
    "sonar-output-eq.conf",
    "sonar-stream-mix.conf",
];

/// Moves our files between two directories; returns the names moved.
fn move_confs(from: &Path, to: &Path) -> Vec<&'static str> {
    if let Err(e) = std::fs::create_dir_all(to) {
        log::warn!("safe mode: could not create {}: {e}", to.display());
        return Vec::new();
    }
    let present = CONFS.into_iter().filter(|n| from.join(n).exists());
    present
        .filter(|name| {
            std::fs::rename(from.join(name), to.join(name))
                .inspect_err(|e| log::warn!("safe mode: could not move {name} to {}: {e}", to.display()))
                .is_ok()
        })
        .collect()
}

impl Runtime {
    fn disabled_dir(&self) -> PathBuf {
        self.env.conf_dir().with_file_name("filter-chain.conf.d.disabled")
    }

    /// Whether the marker on disk says so.
    pub fn is_filter_chain_safe_mode_armed(&self) -> bool {
        self.env.safe_mode_marker().exists()
    }

    pub fn reset_filter_chain_safe_mode(&mut self) {
        self.env.safe_mode = false;
        match std::fs::remove_file(self.env.safe_mode_marker()) {
            Err(e) if e.kind() != std::io::ErrorKind::NotFound => {
                log::warn!("safe mode: could not remove the marker: {e}");
            }
            _ => {}
        }
    }

    pub(crate) fn restore_disabled_configs(&self) {
        let disabled = self.disabled_dir();
        if disabled.exists() {
            move_confs(&disabled, &self.env.conf_dir());
            // Kept when something else is in it.
            let _ = std::fs::remove_dir(disabled);
        }
    }

    /// The user wants the EQ back.
    pub fn clear_safe_mode_and_restore(&mut self) {
        self.restore_disabled_configs();
        self.reset_filter_chain_safe_mode();
        self.restart_filter_chain();
    }

    /// Ends safe mode when ASM or PipeWire is another version than when it
    /// began; true when it did.
    pub fn maybe_recover_from_safe_mode(&mut self) -> bool {
        if !self.env.safe_mode {
            return false;
        }
        // A marker that cannot be read tells nothing: try again.
        let marker = std::fs::read_to_string(self.env.safe_mode_marker()).unwrap_or_default();
        let marker = Value::loads(&marker).unwrap_or_default();
        let pipewire = self.pipewire_version();
        let versions = [("asm_version", self.version.as_str()), ("pipewire_version", &pipewire)];
        if versions.iter().all(|(k, v)| marker.get(k).as_str() == Some(v)) {
            log::info!(
                "safe mode: staying in it, still ASM {} and PipeWire {pipewire}", self.version
            );
            return false;
        }
        log::warn!(
            "safe mode: now ASM {} and PipeWire {pipewire} — trying the filter-chain again", self.version
        );
        self.restore_disabled_configs();
        self.reset_filter_chain_safe_mode();
        true
    }

    pub(crate) fn pipewire_version(&self) -> String {
        let out = self.tools.runner.run(&Cmd::new(&["pw-cli", "--version"]).timeout(2.0));
        let text = out.map(|o| o.out()).unwrap_or_default();
        let line = pyfmt::splitlines(&text).into_iter().find(|l| l.contains("libpipewire"));
        line.and_then(|l| l.split_whitespace().last()).unwrap_or("unknown").into()
    }

    pub(crate) fn enter_filter_chain_safe_mode(&mut self) {
        if self.env.safe_mode {
            return;
        }
        self.env.safe_mode = true;
        let marker = dict! {
            "timestamp" => (self.now)(),
            "reason" => "crash-loop detected after filter-chain restart",
            "asm_version" => &self.version,
            "pipewire_version" => self.pipewire_version(),
        };
        let path = self.env.safe_mode_marker();
        if let Err(e) = write_conf(&path, &Value::Dict(marker).dumps()) {
            log::warn!("safe mode: could not write {}: {e}", path.display());
        }
        let disabled = self.disabled_dir();
        let moved = move_confs(&self.env.conf_dir(), &disabled);
        log::warn!(
            "filter-chain SAFE MODE: it kept crashing, so the EQ files were moved to {} ({}). Audio will be \
             flat but stable.",
            disabled.display(),
            moved.join(", ")
        );
        self.services.restart(Opts::timeout(RESTART_TIMEOUT), FILTER_CHAIN);
    }

    /// Whether filter-chain is up within three seconds.
    pub(crate) fn poll_filter_chain_stable(&self) -> bool {
        (0..3).any(|_| {
            self.tools.clock.sleep(1.0);
            self.services.is_active(FILTER_CHAIN)
        })
    }

    /// Restarts filter-chain; safe mode begins if it does not stay up.
    pub fn restart_filter_chain(&mut self) {
        if self.env.safe_mode {
            log::warn!("filter-chain not restarted: safe mode is active");
            return;
        }
        if !self.services.can_manage() {
            log::info!("filter-chain not restarted: its init system is not one ASM can drive (#320)");
            return;
        }
        if !self.services.restart(Opts::timeout(RESTART_TIMEOUT), FILTER_CHAIN) {
            // It says nothing about filter-chain crashing.
            log::warn!("filter-chain could not be restarted");
            return;
        }
        if !self.poll_filter_chain_stable() {
            log::warn!("filter-chain did not stay up after its restart");
            self.enter_filter_chain_safe_mode();
        }
    }

    /// dinit does not count restarts. It gives up after a few, so watch the
    /// service for `seconds`: true when it is down at the end.
    pub(crate) fn dinit_gave_up(&self, seconds: u32) -> bool {
        let mut active = true;
        for _ in 0..seconds.max(1) {
            self.tools.clock.sleep(1.0);
            active = self.services.is_active(FILTER_CHAIN);
        }
        !active
    }

    /// Whether each of our files has its node in the graph. They are only
    /// there while the filter-chain runs, so the service manager need not be
    /// asked: that starts programs.
    pub fn effects_loaded(&self, data: &Dump) -> bool {
        let dir = self.env.conf_dir();
        let mut present = CONFS.iter().filter(|n| dir.join(n).exists()).peekable();
        present.peek().is_some()
            && present.all(|n| {
                let effect = n.trim_start_matches("sink-").trim_end_matches(".conf");
                pw_node_exists(&format!("effect_input.{effect}"), data)
            })
    }

    /// Looks for a filter-chain that crashes over and over, at start and when
    /// a headset arrives. False when in safe mode, now or already.
    pub fn ensure_filter_chain_healthy(&mut self) -> bool {
        if self.env.safe_mode {
            return false;
        }
        let dir = self.env.conf_dir();
        if !CONFS.iter().any(|n| dir.join(n).exists()) {
            return true;
        }
        // What cannot be started has not crashed.
        if !self.services.can_manage() {
            log::info!("filter-chain not checked: its init system is not one ASM can drive (#320)");
            return true;
        }
        let healthy = if !self.services.is_active(FILTER_CHAIN) {
            log::warn!("filter-chain is not running — starting it");
            if !self.services.start(FILTER_CHAIN) {
                log::warn!("filter-chain could not be started");
                return true;
            }
            self.poll_filter_chain_stable()
        } else {
            match self.services.nrestarts(FILTER_CHAIN) {
                Some(n) => n < CRASH_LOOP,
                None => self.services.init() != Init::Dinit || !self.dinit_gave_up(12),
            }
        };
        if !healthy {
            log::warn!("filter-chain keeps crashing");
            self.enter_filter_chain_safe_mode();
        }
        healthy
    }
}
