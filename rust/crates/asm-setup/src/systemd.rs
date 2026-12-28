//! The systemd user services.

use crate::{At, Result, SHARE_DIR, Setup};
use asm_base::Cmd;
use regex::Regex;
use std::io;
use std::path::Path;
use std::sync::LazyLock;

/// For systems whose PipeWire package has no such unit.
pub const FILTER_CHAIN_SERVICE: &str = "\
[Unit]
Description=PipeWire filter-chain
Documentation=https://gitlab.freedesktop.org/pipewire/pipewire/-/wikis/Filter-Chain
After=pipewire.service
Requires=pipewire.service

[Service]
Type=simple
# A systemd user unit inherits none of the shell's environment, so PipeWire
# searches only its built-in LADSPA directories. ASM stages plugins the host
# may not have into ~/.ladspa (issue #100) and writes their absolute path into
# the generated conf. PipeWire 1.6.8 loads an absolute path directly, but a
# reporter on PipeWire 1.6.4 (issue #203) had it resolved as a *name* against
# the built-in directories instead — the plugin was never found, the
# filter-chain module carries `nofail`, and HeSuVi silently never appeared:
# the channels then pointed node.target at a node that did not exist, which is
# audio that stops half a second in. Naming the directory here makes both
# lookups succeed, on every version.
Environment=LADSPA_PATH=%h/.ladspa:/usr/lib64/ladspa:/usr/lib/ladspa:/usr/lib
ExecStart=/usr/bin/pipewire -c filter-chain.conf
Restart=on-failure

[Install]
WantedBy=pipewire-session-manager.service
";

/// Raised when units written by an earlier version must be replaced. One of
/// this version is left alone: the user may have edited it.
const UNIT_VERSION: u32 = 2;
const FILTER_CHAIN: &str = "filter-chain.service";
const OLD_GUI: &str = "arctis-gui.service";

fn unit_version(text: &str) -> Option<&str> {
    static RE: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(r"(?m)^\s*#\s*ASM-UNIT-VERSION:\s*([0-9]+)\s*$").expect("a valid regex")
    });
    Some(RE.captures(text)?.get(1)?.as_str())
}

impl Setup<'_> {
    pub fn set_up_systemd(&mut self) -> Result {
        let filter_chain = self.ensure_filter_chain_unit()?;
        self.systemctl(&["daemon-reload"]);
        // Running calls lose their microphone when PipeWire restarts: Discord
        // and Vesktop only find it again once started again themselves.
        if self.pipewire_changed {
            self.systemctl(&["restart", "pipewire", "pipewire-pulse"]);
        } else {
            self.systemctl(&["restart", filter_chain]);
        }
        for unit in [
            "arctis-manager.service", "arctis-video-router.service", "arctis-stream-guard.service", filter_chain,
        ] {
            self.systemctl(&["enable", "--now", unit]);
        }
        self.autostart.set(true);
        Ok(())
    }

    fn filter_chain_unit(&self) -> String {
        let packaged = self.sys.read(&Path::new(SHARE_DIR).join(FILTER_CHAIN));
        let text = packaged.unwrap_or_else(|_| FILTER_CHAIN_SERVICE.into());
        match unit_version(&text) {
            Some(_) => text,
            None => format!("# ASM-UNIT-VERSION: {UNIT_VERSION}\n{text}"),
        }
    }

    /// The name of the filter-chain unit, which is written if there is none.
    fn ensure_filter_chain_unit(&mut self) -> Result<&'static str> {
        if (self.sys.which)("systemctl").is_none() {
            self.say("  [skip] systemctl not found — skipping filter-chain service detection (non-systemd init)");
            return Ok(FILTER_CHAIN);
        }
        let unit = self.sys.home.join(".config/systemd/user").join(FILTER_CHAIN);
        for name in [FILTER_CHAIN, "pipewire-filter-chain.service"] {
            let list = self.sys.runner.run(&Cmd::new(&["systemctl", "--user", "list-unit-files", name]));
            if list.is_ok_and(|o| o.out().contains(name.trim_end_matches(".service"))) {
                if name == FILTER_CHAIN {
                    self.refresh_filter_chain_unit(&unit);
                }
                return Ok(name);
            }
        }
        self.write(&unit, &self.filter_chain_unit()).at(&unit)?;
        self.say(format_args!("  [ok] filter-chain.service installed → {}", unit.display()));
        self.systemctl(&["daemon-reload"]);
        Ok(FILTER_CHAIN)
    }

    /// Replaces the user's copy of an earlier version, keeping it as .bak.
    fn refresh_filter_chain_unit(&mut self, unit: &Path) {
        if !unit.exists() {
            return;
        }
        let new = self.filter_chain_unit();
        let backup = unit.with_extension("service.bak");
        let refresh = || -> io::Result<bool> {
            let old = self.sys.read(unit)?;
            if old == new || unit_version(&old).is_some_and(|v| v.parse() == Ok(UNIT_VERSION)) {
                return Ok(false);
            }
            std::fs::copy(unit, &backup)?;
            std::fs::write(unit, &new)?;
            Ok(true)
        };
        match refresh() {
            Ok(false) => {}
            Ok(true) => {
                self.say(format_args!(
                    "  [ok] filter-chain.service refreshed → {} (old copy: {})", unit.display(), backup.display()
                ));
                self.systemctl(&["daemon-reload"]);
            }
            Err(e) => self.say(format_args!("  [!] could not refresh {}: {e}", unit.display())),
        }
    }

    /// Removes the tray's old unit when its program is gone.
    pub fn remove_stale_gui_unit(&mut self) {
        let unit = self.sys.home.join(".config/systemd/user").join(OLD_GUI);
        let text = self.sys.read(&unit).unwrap_or_default();
        let command = text.lines().find_map(|l| l.trim().strip_prefix("ExecStart="));
        let Some(program) = command.and_then(|c| c.split_whitespace().next()) else { return };
        if self.sys.exists(Path::new(program)) {
            return;
        }
        match std::fs::remove_file(&unit) {
            Ok(()) => {
                self.say(format_args!("  [ok] Removed stale {OLD_GUI} (ExecStart={program} not found)"));
            }
            Err(e) => self.say(format_args!("  [!] Could not remove stale {OLD_GUI}: {e}")),
        }
    }
}
