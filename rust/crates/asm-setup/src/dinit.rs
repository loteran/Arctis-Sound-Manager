//! The dinit user services.

use crate::{At, Result, Setup};
use asm_base::Output;
use std::path::{Path, PathBuf};

const PIPEWIRE_NOTE: &str =
    "# Adjust depends-on if PipeWire has a different service name on your distro.\n";
const MANAGER: &str = "arctis-manager";
const SERVICES: [&str; 4] =
    [MANAGER, "arctis-video-router", "arctis-stream-guard", "pipewire-filter-chain"];

fn service(command: &str, depends_on: &str, name: &str) -> String {
    let note = if depends_on == "pipewire" { PIPEWIRE_NOTE } else { "" };
    format!(
        "type = process\ncommand = {command}\nrestart = true\n{note}depends-on = {depends_on}\n\
         logfile = /tmp/{name}.log\n"
    )
}

fn is_started(status: &Output) -> bool {
    status.out().to_lowercase().contains("started")
}

/// What dinitctl complained about.
fn complaint(out: &Output) -> String {
    let text = out.err();
    if text.trim().is_empty() { "unknown error".into() } else { text.trim().into() }
}

impl Setup<'_> {
    fn filter_chain_conf(&self) -> PathBuf {
        let own = self.sys.home.join(".config/pipewire/filter-chain.conf");
        let places = [
            own.as_path(),
            Path::new("/usr/share/pipewire/filter-chain.conf"),
            Path::new("/etc/pipewire/filter-chain.conf"),
        ];
        places.into_iter().find(|p| self.sys.exists(p)).unwrap_or(&own).into()
    }

    /// Runs dinitctl; without an answer the user is told, with what follows.
    fn dinitctl(&mut self, verb: &str, service: &str, otherwise: &str) -> Option<Output> {
        let out = self.services.run_raw(&["dinitctl", verb, service]);
        if out.is_none() {
            self.say(format_args!("  [!] dinitctl {verb} {service} unavailable — {otherwise}"));
        }
        out
    }

    pub fn set_up_dinit(&mut self) -> Result {
        self.write_dinit_files()?;

        // A running service must not be reloaded.
        for name in &SERVICES[1..] {
            let status = self.dinitctl("status", name, "skipping reload");
            if status.is_some_and(|s| !is_started(&s)) {
                self.dinitctl("reload", name, "continuing");
            }
        }
        if self.pipewire_changed && self.dinitctl("restart", "pipewire", "continuing").is_some_and(|o| o.ok()) {
            self.sys.clock.sleep(0.5);
        }

        let daemon = self.services.run_raw(&["pgrep", "-f", "asm-daemon"]);
        if daemon.is_none() {
            self.say("  [!] pgrep asm-daemon unavailable — assuming not running");
        }
        let daemon_runs = daemon.is_some_and(|o| o.ok());
        for name in SERVICES {
            self.start_dinit_service(name, name == MANAGER && daemon_runs);
        }
        self.start_gui_at_login()
    }

    fn write_dinit_files(&mut self) -> Result {
        let dir = self.sys.home.join(".config/dinit.d");
        let conf = self.filter_chain_conf();
        for (name, command, depends_on) in [
            (SERVICES[0], self.sys.program("asm-daemon"), "pipewire"),
            (SERVICES[1], self.sys.program("asm-router"), MANAGER),
            (SERVICES[2], self.sys.program("asm-stream-guard"), MANAGER),
            (SERVICES[3], format!("/usr/bin/pipewire -c {}", conf.display()), "pipewire"),
        ] {
            let path = dir.join(name);
            self.write(&path, &service(&command, depends_on, name)).at(&path)?;
        }
        self.say(format_args!("  [dinit] service files written to {}", dir.display()));

        let old_gui = dir.join("arctis-gui");
        if old_gui.exists() {
            self.dinitctl("disable", "arctis-gui", "continuing");
            self.dinitctl("stop", "arctis-gui", "continuing");
            std::fs::remove_file(&old_gui).at(&old_gui)?;
            self.say("  [dinit] removed stale arctis-gui service (replaced by XDG autostart)");
        }

        let boot = dir.join("boot");
        if !boot.exists() {
            self.write(&boot, "type = internal\nwaits-for.d = boot.d\n").at(&boot)?;
            self.say(format_args!("  [dinit] created minimal user boot service at {}", boot.display()));
        }
        let enabled = dir.join("boot.d");
        std::fs::create_dir_all(&enabled).at(&enabled)
    }

    fn start_dinit_service(&mut self, name: &str, runs_already: bool) {
        if let Some(out) = self.dinitctl("enable", name, "continuing").filter(|o| !o.ok()) {
            self.say(format_args!("  [dinit] {name}: enable failed ({})", complaint(&out)));
        }
        if !runs_already {
            let Some(status) = self.dinitctl("status", name, "skipping start") else { return };
            if !(status.ok() && is_started(&status)) {
                let Some(out) = self.dinitctl("start", name, "continuing") else { return };
                if out.ok() {
                    self.say(format_args!("  [dinit] {name}: ok"));
                } else {
                    self.say(format_args!("  [dinit] {name}: start failed ({})", complaint(&out)));
                }
                return;
            }
        }
        self.say(format_args!("  [dinit] {name}: already running — skipping start"));
    }

    fn start_gui_at_login(&mut self) -> Result {
        self.desktop.write_xdg_autostart().at(&self.sys.home.join(".config/autostart"))?;
        self.say("  [dinit] arctis-gui: XDG autostart entry written (will launch on next login)");
        if self.desktop.has_xdg_autostart_consumer() {
            return Ok(());
        }
        if self.desktop.write_xprofile_fallback() {
            self.say(
                "  [dinit] no XDG autostart consumer detected — added asm-gui to ~/.xprofile\n         \
                 (re-login or run `asm-gui --systray &` manually for this session)",
            );
        } else {
            self.say(
                "  [!] no XDG autostart consumer AND could not write ~/.xprofile — \
                 run `asm-gui --systray &` manually after login",
            );
        }
        Ok(())
    }
}
