//! The Maintenance entries, and the services at the start and the end.

use super::{Severity, Tray};
use crate::settings::{self, flag};
use asm_general::Settings;
use asm_pw::DEFAULT_RECONFIG_WINDOW_S;
use asm_pwconf::Env;
use asm_sonarrt::{GraphHost, Plugins};
use asm_svc::{Init, Opts};
use std::sync::Arc;

const RESTART: f64 = 20.0;

impl Tray {
    /// Makes sure that filter-chain runs (without cutting a running one)
    /// and notes the default output to go back to.
    pub(super) fn prepare_audio(&self) {
        self.services.start(Opts::default(), &["filter-chain"]);
        match self.tools.pulse_server_info() {
            Ok(info) => self.state().default_sink = info.default_sink_name,
            Err(e) => log::warn!("Default output unknown, it will not be put back: {e}"),
        }
    }

    /// Runs a maintenance action, its progress and outcome as notifications
    /// (`<key>_progress`, `_done`, `_failed`).
    fn maintain(&self, key: &str, action: impl FnOnce() -> bool) {
        let text = |suffix: &str| self.i18n.ui(&format!("{key}_{suffix}"));
        if !self.services.manager_available() {
            let text = self.i18n.ui("service_manager_unavailable");
            return self.notify(&text, Severity::Warning, 5000);
        }
        self.notify(&text("progress"), Severity::Information, 3000);
        if action() {
            self.notify(&text("done"), Severity::Information, 4000);
        } else {
            self.notify(&text("failed"), Severity::Warning, 4000);
        }
    }

    /// Restarts services with the applications kept on their channels.
    fn restart_services(&self, services: &[&str]) -> bool {
        let marker = asm_pw::reconfig_marker_path();
        self.tools.audio_reconfiguration(&marker, DEFAULT_RECONFIG_WINDOW_S, true, |_| {
            self.services.restart(Opts::timeout(RESTART), services)
        })
    }

    pub(super) fn restart_audio_engine(&self) {
        self.maintain("restart_audio_engine", || self.restart_services(&["filter-chain"]));
    }

    pub(super) fn restart_asm(&self) {
        self.maintain("restart_asm", || {
            let mut services = vec!["arctis-manager", "filter-chain"];
            if self.services.is_active("arctis-video-router") {
                services.push("arctis-video-router");
            }
            self.restart_services(&services)
        });
    }

    pub(super) fn regenerate_configs(&self) {
        self.maintain("regenerate_audio_configs", || {
            self.sonar_env().check_and_fix_stale_configs();
            self.restart_services(&["filter-chain"])
        });
    }

    /// What the configs depend on. The headset is the daemon's to know, so
    /// it counts as absent here.
    fn sonar_env(&self) -> Env {
        let settings = Settings::load(Some(asm_hrir::valid));
        let home = asm_base::assets::home();
        let plugins = Plugins::new(home.clone(), self.tools.runner.clone());
        let mut env = Env::new(home);
        env.aux_enabled = settings.get_bool("aux_enabled");
        env.streamer_mode = settings.get_bool("streamer_mode");
        env.external_output = settings.get_str("external_output_device");
        env.hrir_id = settings.get_str("hrir_id");
        env.host = Arc::new(GraphHost::new(self.tools.clone(), plugins));
        env
    }

    /// The output that takes over when the headset is off, as a node name.
    fn redirect_target(&self) -> Option<String> {
        let sinks = self
            .tools
            .pulse_sinks()
            .inspect_err(|e| log::debug!("could not resolve the redirect device: {e}"))
            .ok()?;
        asm_videorouter::redirect_target(&self.settings, &sinks).map(|s| s.name.clone())
    }

    /// What "Exit" does before the GUI goes: ASM's services stop and the
    /// sound goes to a real output. Without `wait` the stop is only queued,
    /// and the daemon takes care of the sound on its way out.
    pub fn stop_services(&self, wait: bool) {
        let set_default = |sink: &str| {
            if let Err(e) = self.tools.set_default_sink(sink) {
                log::warn!("{e}");
            }
        };
        let redirects = flag(&settings::read(&self.settings), "redirect_audio_on_disconnect", false);
        let target = if redirects && wait { self.redirect_target() } else { None };
        let before = self.state().default_sink.clone().unwrap_or_default();
        let ours = before.starts_with("Arctis_") || before.starts_with("effect_input.");
        // That output is as old as this tray: with the redirect on it is not
        // what the user wants, even if theirs is not there.
        if !redirects && !before.is_empty() && !ours {
            set_default(&before);
        }
        let services = ["arctis-manager", "arctis-video-router", "filter-chain"];
        if !wait {
            self.services.stop_no_block(Opts::timeout(3.0), &services);
            return;
        }
        let stopped = self.services.stop(Opts::timeout(10.0), &services);
        if !stopped && self.services.init() == Init::Systemd {
            log::warn!("service stop failed/timed out — killing services");
            let kill = ["systemctl", "--user", "kill", "--signal=SIGKILL"];
            self.services.run_raw(&[&kill[..], &services].concat());
        }
        if let Some(target) = target {
            set_default(&target);
        }
    }
}
