//! Everything about the machine that helps with a bug, as text. It is
//! printed or saved, never sent.

use crate::cli::{Cli, json_error};
use asm_base::{RunError, Value, dict, pyfmt};
use asm_bugreport::{graph, os_error, owning_package};
use std::io::{self, Write};
use std::path::Path;

const ROOT_WARNING: &str = "#
# !! WARNING: this dump was taken as root, so it describes root's session,
#    not yours. PipeWire, settings and device overrides below are those of
#    /root and will look absent or inactive even on a perfectly healthy
#    install. Please re-run WITHOUT sudo:  asm-cli diagnose
#
";

fn or(text: String, other: &str) -> String {
    if text.is_empty() { other.into() } else { text }
}

/// The blocks about a headset in a long `pactl list`.
fn arctis_blocks(listing: &str) -> String {
    or(graph::arctis_blocks(listing, "Sink"), "(no Arctis-related sink found)")
}

/// `2026-12-07T10:11:12.345678+00:00`
fn utc(time: f64) -> String {
    let seconds = time.floor();
    let micros = ((time - seconds) * 1e6).round().min(999_999.0) as u32;
    // SAFETY: gmtime_r only writes to `tm`, for which all zeroes is a valid
    // value.
    let tm = unsafe {
        let mut tm: libc::tm = std::mem::zeroed();
        libc::gmtime_r(&(seconds as i64), &mut tm);
        tm
    };
    let (y, mo, d) = (tm.tm_year + 1900, tm.tm_mon + 1, tm.tm_mday);
    let fraction = if micros > 0 { format!(".{micros:06}") } else { String::new() };
    format!("{y:04}-{mo:02}-{d:02}T{:02}:{:02}:{:02}{fraction}+00:00", tm.tm_hour, tm.tm_min, tm.tm_sec)
}

fn section(out: &mut dyn Write, title: &str, body: &str) -> io::Result<()> {
    let bar = "=".repeat(72);
    let body = body.trim_end_matches(pyfmt::is_space);
    write!(out, "\n{bar}\n== {title}\n{bar}\n{body}\n")
}

impl Cli {
    /// What a command prints, or why it does not.
    fn show(&self, argv: &[&str], timeout: f64) -> String {
        if !self.has(argv[0]) {
            return format!("(skipped: {} not in PATH)", argv[0]);
        }
        match self.capture(argv, Some(timeout)) {
            Ok(out) if out.stderr.is_empty() => out.out(),
            Ok(out) => format!("{}\n(stderr) {}", out.out(), out.err()),
            Err(RunError::Timeout(_)) => format!("(timed out after {timeout:?}s: {})", argv.join(" ")),
            Err(RunError::NotFound(_)) => {
                format!("(error: {})", os_error(&io::Error::from_raw_os_error(libc::ENOENT)))
            }
            Err(e) => format!("(error: {e})"),
        }
    }

    fn versions(&self) -> String {
        let package = owning_package(&*self.runner, &self.program);
        let libc = self.capture(&["getconf", "GNU_LIBC_VERSION"], Some(5.0)).ok().filter(|o| o.ok());
        let libc = libc.map(|o| format!("-with-{}", o.out().trim().replacen(' ', "", 1)));
        let session = [
            ("XDG_CURRENT_DESKTOP", "XDG_CURRENT_DESKTOP"),
            ("XDG_SESSION_TYPE", "XDG_SESSION_TYPE"),
            ("WAYLAND_DISPLAY", "WAYLAND_DISPLAY"),
            ("DISPLAY", "DISPLAY"),
            ("DBUS_SESSION", "DBUS_SESSION_BUS_ADDRESS"),
        ];
        let session = session.map(|(key, name)| (key.to_string(), self.env_or_unset(name).into()));
        Value::Dict(dict! {
            "asm_version" => self.version.as_str(),
            "package" => package.unwrap_or("(not from a distro package)".into()),
            "platform" => format!(
                "Linux-{}-{}{}",
                self.kernel,
                std::env::consts::ARCH,
                libc.unwrap_or_default()
            ),
            "distro" => or(self.show(&["cat", "/etc/os-release"], 5.0), "(no /etc/os-release)"),
            "kernel" => self.kernel.as_str(),
            "hostname" => self.hostname.as_str(),
            "session" => Value::Dict(session.into_iter().collect()),
        })
        .dumps_indent2()
    }

    fn env_or_unset(&self, name: &str) -> String {
        (self.lookup)(name).unwrap_or("<unset>".into())
    }

    fn usb_list(&self) -> String {
        let listed = self.show(&["lsusb", "-d", "1038:"], 5.0);
        if !listed.contains("skipped") && !pyfmt::strip(&listed).is_empty() {
            return listed;
        }
        let devices = self.usb_devices(0x1038);
        let lines = devices.iter().map(|d| {
            format!("  vid=0x{:04x} pid=0x{:04x} bus={} address={}", d.vendor, d.product, d.bus, d.address)
        });
        or(lines.collect::<Vec<_>>().join("\n"), "(no SteelSeries vendor 0x1038 device on the bus)")
    }

    fn udev_rules(&self) -> String {
        let mut out = String::from("Searched paths:\n");
        let groups = [
            ("main access/power rules", &self.rules_paths),
            ("early uaccess ACL rules", &self.uaccess_rules_paths),
        ];
        for (label, paths) in groups {
            out += &format!("  {label}:\n");
            for path in paths {
                out += &match Path::new(path).metadata() {
                    Ok(meta) => format!("    [present] {path} ({} bytes)\n", meta.len()),
                    Err(_) => format!("    [missing] {path}\n"),
                };
            }
        }
        out += &format!("\nis_udev_rules_valid(): {}\n", pyfmt::bool_str((self.udev_rules_valid)()));
        for path in self.rules_paths.iter().chain(&self.uaccess_rules_paths) {
            if !Path::new(path).exists() {
                continue;
            }
            out += &format!("\nRules file ({path}):\n");
            out += &match std::fs::read(path) {
                Ok(text) => String::from_utf8_lossy(&text).into_owned(),
                Err(e) => format!("\n(could not read {path}: {})", os_error(&e)),
            };
        }
        out
    }

    fn pulse(&self) -> String {
        let failed = "(could not connect: PulseError('Failed to connect to pulseaudio server'))";
        let list = |kind, limit| {
            let nodes = self.pulse_nodes(kind).ok()?;
            let shown = nodes.iter().take(limit);
            let lines = shown.map(|n| format!("  - {}  ({})\n", n.name, n.description));
            Some((nodes.len(), lines.collect::<String>()))
        };
        let Some((count, sinks)) = list("sinks", usize::MAX) else { return failed.into() };
        let sources = match list("sources", 30) {
            Some((count, lines)) => format!("\nSources ({count}):\n{lines}"),
            None => failed.into(),
        };
        format!("PulseAudio sinks ({count}):\n{sinks}{sources}")
    }

    fn arctis_objects(&self) -> String {
        if !self.has("pw-dump") {
            let sinks = arctis_blocks(&self.show(&["pactl", "list", "sinks"], 5.0));
            return format!("(pw-dump not in PATH — falling back to pactl list sinks, Arctis only)\n{sinks}");
        }
        let dump = self.show(&["pw-dump"], 5.0);
        let objects = match Value::loads(&dump) {
            Ok(Value::List(objects)) => objects,
            Ok(_) => return "(pw-dump output not parseable: not a list)".into(),
            Err(e) => return format!("(pw-dump output not parseable: {})", json_error(&dump, &e)),
        };
        let text = |v: &Value, other: &str| if v.is_null() { other.into() } else { pyfmt::str(v) };
        let lines = objects.iter().filter(|o| graph::is_arctis(&o.dumps())).map(|o| {
            let props = o.get("info").get("props");
            let first = |a, b, other| {
                let a = props.get(a);
                text(if a.truthy() { a } else { props.get(b) }, other)
            };
            format!(
                "  id={} type={} name={} class={} desc={}",
                pyfmt::str(o.get("id")),
                text(o.get("type"), "?").rsplit(':').next().unwrap_or("?"),
                first("node.name", "device.name", "?"),
                text(props.get("media.class"), "?"),
                first("node.description", "device.description", "")
            )
        });
        let lines = or(lines.collect::<Vec<_>>().join("\n"), "  (none — PipeWire does not see the device!)");
        format!("pw-dump objects matching arctis/1038/steelseries:\n{lines}")
    }

    fn pipewire(&self) -> String {
        let container = self.container().unwrap_or("native".into());
        let mut out = format!("Environment:\n  container_env:        {container}\n");
        for name in ["PIPEWIRE_RUNTIME_DIR", "PULSE_SERVER", "PIPEWIRE_REMOTE", "XDG_RUNTIME_DIR"] {
            out += &format!("  {name}: {}\n", self.env_or_unset(name));
        }
        out += "\nUser services (systemctl --user is-active):\n";
        if self.has("systemctl") {
            for unit in ["pipewire", "pipewire-pulse", "wireplumber", "filter-chain"] {
                let state = self.show(&["systemctl", "--user", "is-active", unit], 5.0);
                out += &format!("  {unit}: {}\n", pyfmt::strip(&state));
            }
        } else {
            out += "  (skipped: systemctl not in PATH)\n";
        }
        let list = |what: &[&str]| self.show(&[&["pactl", "list"], what].concat(), 5.0);
        let log = |unit, lines| {
            self.show(&["journalctl", "--user", "-u", unit, "-n", lines, "--no-pager"], 5.0)
        };
        let mut sources = list(&["sources", "short"]);
        if !sources.contains("skipped") {
            let ours: Vec<_> =
                pyfmt::splitlines(&sources).into_iter().filter(|l| graph::is_arctis(l)).collect();
            sources = or(ours.join("\n"), "(no Arctis source)");
        }
        let mut sinks = list(&["sinks"]);
        if !sinks.contains("skipped") {
            sinks = arctis_blocks(&sinks);
        }
        out += &format!("\n--- pactl list sinks short ---\n{}", list(&["sinks", "short"]));
        out += &format!("\n--- pactl list sources short (Arctis only) ---\n{sources}");
        for (title, body) in [
            ("pactl list sink-inputs short (playback streams)", or(list(&["sink-inputs", "short"]), "(none)")),
            (
                "pactl list source-outputs short (capture streams)",
                or(list(&["source-outputs", "short"]), "(none)"),
            ),
            ("pactl list sinks (Arctis only, full)", sinks),
            ("pw-dump (Arctis objects)", self.arctis_objects()),
            ("wpctl status", self.show(&["wpctl", "status"], 5.0)),
            ("journalctl --user -u pipewire (last 20)", log("pipewire", "20")),
            ("journalctl --user -u filter-chain (last 30)", log("filter-chain", "30")),
        ] {
            out += &format!("\n\n--- {title} ---\n{body}");
        }
        out
    }

    fn audio_graph(&self, pcms: String) -> String {
        let dump = self.has("pw-dump").then(|| self.capture(&["pw-dump"], Some(8.0)));
        let objects = dump.and_then(Result::ok).and_then(|o| graph::parse(&o.out()));
        let top = self.show(&["pw-top", "-b", "-n", "1"], 15.0).replace("after 15.0s", "after 15s");
        format!(
            "{}\n\n-- PipeWire clients and their access level --\n{}\n\n-- default output --\n{}\n\n\
             -- pw-top (one pass) --\n{top}\n\n-- ALSA PCM state (kernel view) --\n{pcms}",
            graph::audio_graph(objects.as_deref()),
            graph::clients(objects.as_deref()),
            self.show(&["pactl", "get-default-sink"], 5.0)
        )
    }

    fn daemon_log(&self) -> String {
        self.show(&["journalctl", "--user", "-u", "arctis-manager.service", "-n", "100", "--no-pager"], 8.0)
    }

    pub fn diagnose(&self, out: &mut dyn Write) -> io::Result<()> {
        writeln!(out, "# Arctis Sound Manager — diagnostic dump\n# Generated: {}", utc(self.clock.wall()))?;
        if self.euid == 0 {
            out.write_all(ROOT_WARNING.as_bytes())?;
        }
        let machine = &self.machine;
        #[cfg(target_os = "macos")]
        if self.on_mac {
            for (title, body) in self.sections() {
                section(out, title, &body)?;
            }
            return Ok(());
        }
        let sections: [(&str, &dyn Fn() -> String); 9] = [
            ("Versions / session", &|| self.versions()),
            ("SteelSeries USB devices (vendor 0x1038)", &|| self.usb_list()),
            ("udev rules", &|| self.udev_rules()),
            ("PulseAudio / PipeWire", &|| self.pulse()),
            ("PipeWire runtime / container diagnostics", &|| self.pipewire()),
            ("Audio graph — node states and links", &|| self.audio_graph(machine.alsa_pcm_state())),
            ("User device YAML overrides", &|| machine.device_overrides()),
            ("Settings (redacted)", &|| machine.settings()),
            ("Journalctl — arctis-manager.service (last 100 lines)", &|| self.daemon_log()),
        ];
        for (title, body) in sections {
            section(out, title, &body())?;
        }
        Ok(())
    }
}
