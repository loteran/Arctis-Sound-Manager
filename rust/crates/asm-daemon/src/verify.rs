//! `asm-daemon --verify-setup`: whether everything it needs is here.

use crate::platform;
use asm_base::{VERSION, assets};
use std::process::ExitCode;

pub fn run() -> ExitCode {
    let mut issues = 0usize;
    log::info!("Arctis Sound Manager {VERSION}");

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

    issues += platform::verify();
    if issues == 0 {
        log::info!("All preflight checks passed.");
        return ExitCode::SUCCESS;
    }
    log::error!("{issues} preflight check(s) failed.");
    ExitCode::FAILURE
}
