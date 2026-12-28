//! The sections of `diagnose` on a Mac: none of Linux's audio is there.

use crate::cli::Cli;
use asm_base::Value;
use asm_macos::coreaudio::{AudioSystem, CoreAudio, Side};
use asm_macos::{service, softeq, system};

const LOG_LINES: usize = 100;

fn versions(version: &str) -> String {
    let runs = if service::daemon_running() { "running" } else { "not running" };
    format!("ASM {version}\n{} ({})\nasm-daemon: {runs}", system::name(), std::env::consts::ARCH)
}

fn hid() -> String {
    match asm_hidraw::scan() {
        Ok(nodes) if nodes.is_empty() => "(no SteelSeries device, vendor 0x1038)".into(),
        Ok(nodes) => nodes.iter().map(|n| format!("{n:?}\n")).collect(),
        Err(e) => format!("(could not list them: {e})"),
    }
}

fn audio() -> String {
    let mut out = String::new();
    for side in [Side::Output, Side::Input] {
        out += &format!("{}:\n", side.as_str());
        let devices = match CoreAudio.devices(side) {
            Ok(devices) => devices,
            Err(e) => {
                out += &format!("  (could not list them: {e})\n");
                continue;
            }
        };
        let default = CoreAudio.default_device(side).ok();
        for d in devices {
            let mark = if Some(d.id) == default { "*" } else { " " };
            out += &format!("  {mark} {} ({} channels, {:?})\n", d.name, d.channels, CoreAudio.transport(d.id));
        }
    }
    out + "\n(* the Mac's own choice)"
}

fn equaliser() -> String {
    let config = softeq::Config::load(&asm_base::assets::config_dir());
    Value::from(config.to_dict()).dumps_indent2()
}

fn daemon_log() -> String {
    let path = service::log_file();
    match std::fs::read(&path) {
        Ok(text) => {
            let text = String::from_utf8_lossy(&text);
            let lines: Vec<&str> = text.lines().collect();
            lines[lines.len().saturating_sub(LOG_LINES)..].join("\n")
        }
        Err(e) => format!("({}: {e})", path.display()),
    }
}

impl Cli {
    pub(crate) fn sections(&self) -> Vec<(&'static str, String)> {
        vec![
            ("Versions", versions(&self.version)),
            ("SteelSeries HID interfaces (vendor 0x1038)", hid()),
            ("Audio devices", audio()),
            ("Equaliser on the Mac's sound", equaliser()),
            ("User device YAML overrides", self.machine.device_overrides()),
            ("Settings (redacted)", self.machine.settings()),
            ("Daemon log (last 100 lines)", daemon_log()),
        ]
    }
}
