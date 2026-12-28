//! `asm-daemon --verify-setup`: whether everything it needs is here.

use asm_base::{VERSION, assets};
use asm_sysdeps::{Severity, System};
use std::process::ExitCode;

pub fn run() -> ExitCode {
    let mut issues = 0;
    log::info!("Arctis Sound Manager v{VERSION}");

    let (profiles, errors) = asm_profile::load_all(&asm_profile::default_dirs(assets::devices()));
    if !profiles.is_empty() {
        let pids: usize = profiles.iter().map(|p| p.product_ids.len()).sum();
        log::info!("Device YAMLs:    OK ({} families, {pids} PIDs)", profiles.len());
    } else {
        issues += 1;
        match errors.first() {
            Some(e) => log::error!("Device YAMLs:    FAIL ({e})"),
            None => log::error!(
                "No device configurations loaded — check ~/.config/arctis_manager/devices and the bundled devices/ \
                 folder."
            ),
        }
    }

    let system = System::new();
    let results = system.run_all_checks();
    let passed = results.iter().filter(|r| r.ok).count();
    log::info!("System deps:     {passed}/{} OK (distro={})", results.len(), system.detect_distro());
    for check in results.iter().filter(|r| !r.ok).map(|r| r.check) {
        let line = format!("{} MISSING — breaks: {}", check.name, check.feature);
        match check.severity {
            Severity::Blocking => log::error!("  [BLOCKING] {line}"),
            Severity::Degraded => log::warn!("  [DEGRADED] {line}"),
            Severity::Optional => log::info!("  [OPTIONAL] {line}"),
        }
        issues += i32::from(check.severity != Severity::Optional);
        match system.install_command_for(check).filter(|c| !c.is_empty()) {
            Some(argv) => {
                let own = ["asm-setup", "asm-cli"].contains(&argv[0].as_str());
                log::info!("  {}{}", if own { "Run:      " } else { "Install:  sudo " }, argv.join(" "));
            }
            None => log::info!("  (no automatic install path on this distro)"),
        }
        if !check.user_action.is_empty() {
            log::info!("  Note:     {}", check.user_action);
        }
    }
    if issues == 0 {
        log::info!("All preflight checks passed.");
        return ExitCode::SUCCESS;
    }
    log::error!("{issues} preflight check(s) failed.");
    ExitCode::FAILURE
}
