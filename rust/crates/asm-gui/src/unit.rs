//! Makes sure that the daemon's systemd unit exists, is the packaged one if
//! there is one, and is started.

use asm_autostart::Autostart;
use asm_svc::{Controller, Init, Opts};
use std::path::{Path, PathBuf};
use std::sync::Arc;

const UNIT: &str = "arctis-manager.service";
const PACKAGED: [&str; 3] =
    ["/usr/lib/systemd/user", "/usr/local/lib/systemd/user", "/etc/systemd/user"];

pub fn in_container() -> bool {
    let var: asm_svc::Lookup = Arc::new(|k| std::env::var(k).ok());
    asm_svc::container_env(&var, Path::new("/.dockerenv")).is_some()
}

fn config_home() -> PathBuf {
    let set = std::env::var_os("XDG_CONFIG_HOME").filter(|d| !d.is_empty());
    set.map_or_else(|| asm_base::assets::home().join(".config"), PathBuf::from)
}

fn daemon() -> PathBuf {
    asm_base::run::which("asm-daemon").unwrap_or_else(|| {
        std::env::current_exe().unwrap_or_default().with_file_name("asm-daemon")
    })
}

fn template(daemon: &Path) -> String {
    format!(
        "[Unit]
Description=Arctis Sound Manager
After=pipewire.service pipewire-pulse.service filter-chain.service
Wants=pipewire.service filter-chain.service
StartLimitInterval=1min
StartLimitBurst=5

[Service]
Type=simple
ExecStart={}
Restart=on-failure
RestartSec=5

[Install]
WantedBy=graphical-session.target
",
        daemon.display()
    )
}

/// A unit ASM wrote itself, in this version or an earlier one.
fn ours(unit: &str) -> bool {
    let marks = ["Description=Arctis Sound Manager", "ExecStart=", "asm-daemon"];
    marks.iter().all(|s| unit.contains(s))
        && !unit.contains("distrobox")
}

pub fn ensure(services: &Controller, autostart: &Autostart) {
    if services.init() != Init::Systemd && asm_base::run::which("systemctl").is_none() {
        return;
    }
    let unit = config_home().join("systemd/user").join(UNIT);
    let packaged = PACKAGED.map(|d| Path::new(d).join(UNIT));
    let packaged = packaged.iter().find(|p| p.is_file()).map(PathBuf::as_path);
    let present = if in_container() {
        // The host's unit enters the container; it is not ours to write.
        unit.exists()
    } else {
        if install(&unit, packaged, &daemon()) {
            services.daemon_reload();
        }
        true
    };
    if !present {
        return;
    }
    if autostart.declined() {
        services.start(Opts::default(), &["arctis-manager"]);
    } else {
        services.enable("arctis-manager", true);
    }
}

/// Writes the user's unit where no package brings one, and removes a copy of
/// ours that hides a packaged one. Whether systemd must look again.
fn install(unit: &Path, packaged: Option<&Path>, daemon: &Path) -> bool {
    let current = std::fs::read_to_string(unit).ok();
    let Some(packaged) = packaged else {
        let text = template(daemon);
        if current.as_ref() == Some(&text) {
            return false;
        }
        let written = unit
            .parent()
            .map_or(Ok(()), std::fs::create_dir_all)
            .and_then(|()| std::fs::write(unit, text));
        if let Err(e) = &written {
            log::warn!("could not write {}: {e}", unit.display());
        }
        return written.is_ok();
    };
    let Some(current) = current else { return false };
    let (unit_name, packaged_name) = (unit.display(), packaged.display());
    if !ours(&current) && std::fs::read_to_string(packaged).ok().as_ref() != Some(&current) {
        log::warn!(
            "{unit_name} differs from the packaged unit and does not look like one ASM wrote — \
             leaving it alone. It REPLACES {packaged_name}, so if the daemon starts before the \
             filter-chain, that is why."
        );
        return false;
    }
    if let Err(e) = std::fs::remove_file(unit) {
        log::warn!("could not remove the shadowing unit {unit_name}: {e}");
        return false;
    }
    log::info!("Removed {unit_name}: it was hiding the packaged unit {packaged_name}.");
    true
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn one_unit_applies() {
        let dir = tempfile::tempdir().unwrap();
        let unit = dir.path().join("user").join(UNIT);
        let packaged = dir.path().join(UNIT);
        let daemon = Path::new("/opt/asm-daemon");
        let install = |p| super::install(&unit, p, daemon);

        assert!(install(None));
        assert_eq!(std::fs::read_to_string(&unit).unwrap(), template(daemon));
        assert!(!install(None));

        std::fs::write(&packaged, "packaged").unwrap();
        assert!(install(Some(&packaged)) && !unit.exists());
        assert!(!install(Some(&packaged)));
        for (text, goes) in [
            ("packaged", true),
            ("[Unit]\nDescription=mine\nExecStart=asm-daemon --x", false),
            ("Description=Arctis Sound Manager\nExecStart=distrobox enter x -- asm-daemon", false),
        ] {
            std::fs::write(&unit, text).unwrap();
            assert_eq!(install(Some(&packaged)), goes, "{text}");
            assert_eq!(unit.exists(), !goes);
        }
    }
}
