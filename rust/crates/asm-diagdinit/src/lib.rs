//! What asm-diag-dinit prints: how ASM is set up on a system with dinit, as
//! text and as a JSON summary for GitHub issue #25. It changes nothing.

use asm_base::pyfmt::{repr_strs, splitlines, strip};
use asm_base::{Cmd, Dict, ExecRunner, Runner, Value, dict};
use asm_svc::Which;
use std::io::{self, Write};
use std::path::{Path, PathBuf};
use std::sync::Arc;

const SERVICES: [&str; 4] =
    ["arctis-manager", "arctis-video-router", "arctis-stream-guard", "pipewire-filter-chain"];

/// The system the report is about.
pub struct System {
    home: PathBuf,
    /// Put before every absolute path outside `home`; printed paths go
    /// without it.
    root: PathBuf,
    runner: Arc<dyn Runner>,
    which: Which,
    session_bus: String,
    /// This program's version, "" when not known.
    version: String,
}

/// How a line of the report is marked.
#[derive(Clone, Copy)]
enum Mark {
    Ok,
    Wrong,
    Missing,
    Info,
}

impl Mark {
    fn found(found: bool) -> Self {
        if found { Mark::Ok } else { Mark::Missing }
    }
}

struct Printer<'a>(&'a mut dyn Write);

impl Printer<'_> {
    fn line(&mut self, text: &str) -> io::Result<()> {
        writeln!(self.0, "{text}")
    }
    fn section(&mut self, title: &str) -> io::Result<()> {
        let rule = "─".repeat(60);
        self.line(&format!("\n{rule}\n  {title}\n{rule}"))
    }
    fn item(&mut self, mark: Mark, label: &str, value: &str) -> io::Result<()> {
        let mark = match mark {
            Mark::Ok => "ok",
            Mark::Wrong => "!!",
            Mark::Missing => "--",
            Mark::Info => "ii",
        };
        let arrow = if value.is_empty() { "" } else { "  →  " };
        self.line(&format!("  [{mark}]  {label}{arrow}{value}"))
    }
    fn detail(&mut self, text: &str) -> io::Result<()> {
        self.line(&format!("      {}", strip(text)))
    }
}

/// What the dinit service files say.
#[derive(Default)]
struct Services {
    present: Dict,
    running: Dict,
    enabled: Dict,
    /// Whether the path filter-chain is given is absolute, and exists.
    conf_absolute: Option<bool>,
    conf_exists: Option<bool>,
    manager_depends_on: Vec<String>,
    xdg_autostart: bool,
}

#[derive(Default)]
struct PipeWire {
    version: Option<String>,
    via_dinit: bool,
    filter_chain_running: bool,
    sinks_visible: bool,
}

fn first_line(text: &str) -> &str {
    splitlines(text).first().copied().unwrap_or_default()
}

/// The values of a setting in a dinit service file.
fn settings<'a>(text: &'a str, name: &str) -> Vec<&'a str> {
    let lines = splitlines(text).into_iter().map(strip).filter(|l| l.starts_with(name));
    lines.map(|l| l.split_once('=').map_or("", |(_, v)| strip(v))).collect()
}

/// What follows `-c` in a command line.
fn conf_argument(command: &str) -> Option<&str> {
    let mut words = command.split_whitespace();
    words.find(|w| *w == "-c")?;
    words.next()
}

impl System {
    pub fn real() -> Self {
        System {
            home: asm_base::assets::home(),
            root: "/".into(),
            runner: Arc::new(ExecRunner),
            which: asm_svc::system_which(),
            session_bus: std::env::var("DBUS_SESSION_BUS_ADDRESS").unwrap_or_default(),
            version: asm_base::VERSION.into(),
        }
    }

    /// Where a path really is.
    fn at(&self, path: impl AsRef<Path>) -> PathBuf {
        let path = path.as_ref();
        if path.starts_with(&self.home) {
            return path.into();
        }
        path.strip_prefix("/").map_or_else(|_| path.into(), |p| self.root.join(p))
    }

    fn exists(&self, path: impl AsRef<Path>) -> bool {
        self.at(path).exists()
    }

    fn read(&self, path: impl AsRef<Path>) -> Option<String> {
        Some(String::from_utf8_lossy(&std::fs::read(self.at(path)).ok()?).into_owned())
    }

    /// What a command printed, and whether it succeeded.
    fn run(&self, argv: &[&str], timeout: f64) -> (bool, String) {
        match self.runner.run(&Cmd::new(argv).timeout(timeout)) {
            Ok(out) => (out.ok(), strip(&out.out()).into()),
            Err(_) => (false, String::new()),
        }
    }

    fn dinit_status(&self, service: &str) -> (bool, String) {
        let (ok, out) = self.run(&["dinitctl", "status", service], 4.0);
        (ok && out.to_lowercase().contains("started"), out)
    }

    fn dinit_dirs(&self) -> Vec<PathBuf> {
        asm_svc::dinit_dirs(&self.home.join(".config"))
    }

    // ── the sections ────────────────────────────────────────────────────────

    /// The name of PID 1 and dinitctl's version.
    fn init(&self, p: &mut Printer) -> io::Result<(String, Option<String>)> {
        p.section("A. Init system")?;
        let init = self.read("/proc/1/comm").map_or("unknown".into(), |c| strip(&c).to_string());
        if init == "dinit" {
            p.item(Mark::Ok, "PID 1 is dinit", &init)?;
        } else {
            let found = format!("found: {init}");
            p.item(Mark::Wrong, "PID 1 is NOT dinit — wrong diagnostic script?", &found)?;
        }
        let (ok, out) = self.run(&["dinitctl", "--version"], 4.0);
        let version = ok.then(|| first_line(&out).to_string());
        match &version {
            Some(v) => p.item(Mark::Ok, "dinitctl accessible", v)?,
            None => p.item(Mark::Wrong, "dinitctl not found or not accessible", "")?,
        }
        for dir in self.dinit_dirs() {
            let there = self.exists(&dir);
            let label = format!("dinit service dir: {}", dir.display());
            p.item(Mark::found(there), &label, if there { "exists" } else { "absent" })?;
        }
        Ok((init, version))
    }

    fn services(&self, p: &mut Printer) -> io::Result<Services> {
        p.section("B. ASM dinit service files")?;
        let mut s = Services::default();
        let real_dirs: Vec<_> = self.dinit_dirs().iter().map(|d| self.at(d)).collect();
        for service in SERVICES {
            p.line(&format!("\n  ── {service}"))?;
            let path = self.home.join(".config/dinit.d").join(service);
            let present = self.exists(&path);
            let label = if present { "service file present" } else { "service file absent" };
            p.item(Mark::found(present), label, &path.to_string_lossy())?;
            s.present.insert(service.into(), present.into());

            let (running, out) = self.dinit_status(service);
            let status = if out.is_empty() { "not running" } else { first_line(&out) };
            p.item(Mark::found(running), &format!("dinitctl status {service}"), status)?;
            s.running.insert(service.into(), running.into());

            let enabled = asm_svc::dinit_service_enabled(&real_dirs, service);
            let state =
                if enabled { "found" } else { "absent — service won't autostart after next login" };
            let label = format!("autostart (waits-for.d symlink) for {service}");
            p.item(Mark::found(enabled), &label, state)?;
            s.enabled.insert(service.into(), enabled.into());

            let Some(text) = self.read(&path).filter(|t| !t.is_empty()) else { continue };
            let depends_on = settings(&text, "depends-on");
            if depends_on.is_empty() {
                p.item(Mark::Missing, "no depends-on found in service file", "")?;
            } else {
                p.item(Mark::Info, "depends-on", &depends_on.join(", "))?;
            }
            match service {
                "arctis-manager" => {
                    s.manager_depends_on = depends_on.into_iter().map(String::from).collect();
                }
                "pipewire-filter-chain" => self.filter_chain_command(p, &text, &mut s)?,
                _ => {}
            }
        }
        p.line("\n  ── arctis-gui (XDG autostart)")?;
        let entry = self.home.join(".config/autostart/arctis-gui-autostart.desktop");
        s.xdg_autostart = self.exists(&entry);
        let entry = entry.to_string_lossy();
        let state = if s.xdg_autostart { &*entry } else { "absent — GUI won't start on login" };
        p.item(Mark::found(s.xdg_autostart), "XDG autostart entry for arctis-gui", state)?;
        Ok(s)
    }

    fn filter_chain_command(&self, p: &mut Printer, text: &str, s: &mut Services) -> io::Result<()> {
        let Some(command) = settings(text, "command").first().copied().filter(|c| !c.is_empty()) else {
            return Ok(());
        };
        p.item(Mark::Info, "command", command)?;
        let Some(conf) = conf_argument(command) else {
            return p.item(Mark::Missing, "could not extract -c <conf> from command line", "");
        };
        let absolute = conf.starts_with('/');
        let exists = absolute && self.exists(conf);
        (s.conf_absolute, s.conf_exists) = (Some(absolute), Some(exists));
        if absolute {
            p.item(Mark::Ok, "filter-chain.conf path is absolute", conf)?;
        } else {
            p.item(Mark::Wrong, "filter-chain.conf path is RELATIVE — must be absolute", conf)?;
        }
        match (exists, absolute) {
            (true, _) => p.item(Mark::Ok, "filter-chain.conf file exists", conf),
            (_, true) => p.item(Mark::Wrong, "filter-chain.conf file does NOT exist", conf),
            _ => p.item(Mark::Missing, "filter-chain.conf file does NOT exist", conf),
        }
    }

    fn filter_chain_process(&self) -> bool {
        let entries = std::fs::read_dir(self.at("/proc")).into_iter().flatten().flatten();
        entries
            .filter(|e| e.file_name().to_string_lossy().bytes().all(|b| b.is_ascii_digit()))
            .filter_map(|e| std::fs::read(e.path().join("cmdline")).ok())
            .map(|c| String::from_utf8_lossy(&c).into_owned())
            .any(|c| c.contains("pipewire") && c.contains("filter-chain"))
    }

    fn pipewire(&self, p: &mut Printer) -> io::Result<PipeWire> {
        p.section("C. PipeWire")?;
        let mut pw = PipeWire::default();
        let (ok, info) = self.run(&["pactl", "info"], 4.0);
        if ok {
            let lines = splitlines(&info);
            let version = lines.iter().find(|l| l.contains("Server Version"));
            pw.version = version.map(|l| l.split_once(':').map_or("", |(_, v)| strip(v)).into());
            let shown = pw.version.as_deref().unwrap_or_default();
            p.item(Mark::Ok, "PipeWire running (pactl info)", shown)?;
            for line in lines.iter().filter(|l| l.contains("Server Name") || l.contains("Server Version")) {
                p.detail(line)?;
            }
        } else {
            p.item(Mark::Missing, "PipeWire NOT running (pactl info failed)", "")?;
        }

        let (running, out) = self.dinit_status("pipewire");
        pw.via_dinit = running;
        let status = if out.is_empty() { "not running via dinit" } else { first_line(&out) };
        p.item(Mark::found(running), "dinitctl status pipewire", status)?;

        pw.filter_chain_running = self.filter_chain_process();
        let label = "filter-chain process running (checked via /proc)";
        p.item(Mark::found(pw.filter_chain_running), label, "")?;

        let (ok, status) = self.run(&["wpctl", "status"], 5.0);
        if ok {
            let lines = splitlines(&status);
            let names = ["Arctis_Game", "Arctis_Chat", "Arctis_Media"];
            let sinks: Vec<_> =
                names.iter().flat_map(|n| lines.iter().filter(move |l| l.contains(n))).collect();
            pw.sinks_visible = !sinks.is_empty();
            if pw.sinks_visible {
                p.item(Mark::Ok, "ASM virtual sinks visible in wpctl", "")?;
            } else {
                p.item(Mark::Missing, "ASM virtual sinks not found in wpctl output", "")?;
            }
            for line in sinks.into_iter().take(6) {
                p.detail(line)?;
            }
        } else {
            p.item(Mark::Missing, "wpctl status failed — PipeWire not reachable?", "")?;
        }

        for (file, label) in [
            ("pipewire.conf.d/10-arctis-virtual-sinks.conf", "virtual-sinks conf"),
            ("filter-chain.conf.d/sink-virtual-surround-7.1-hesuvi.conf", "filter-chain HeSuVi conf"),
            ("filter-chain.conf.d/sink-virtual-surround-7.1-hesuvi-media.conf", "filter-chain HeSuVi media conf"),
        ] {
            let path = self.home.join(".config/pipewire").join(file);
            p.item(Mark::found(self.exists(&path)), label, &path.to_string_lossy())?;
        }
        Ok(pw)
    }

    /// ASM's version and whether the HRIR file is there.
    fn install(&self, p: &mut Printer) -> io::Result<(Option<String>, bool)> {
        p.section("D. ASM install state")?;
        for program in [
            "asm-daemon", "asm-gui", "asm-router", "asm-stream-guard", "asm-clipd", "asm-cli", "asm-diag-dinit",
        ] {
            let path = (self.which)(program);
            p.item(Mark::found(path.is_some()), program, path.as_deref().unwrap_or("not in PATH"))?;
        }
        // The daemon's, which may be another than this program's.
        let (ok, version) = self.run(&["asm-daemon", "--version"], 4.0);
        let version = if ok && !version.is_empty() { version } else { self.version.clone() };
        let version = Some(version).filter(|v| !v.is_empty());
        let shown = version.as_deref().unwrap_or("could not determine");
        p.item(Mark::found(version.is_some()), "ASM version", shown)?;

        let wav = self.home.join(".local/share/pipewire/hrir_hesuvi/hrir.wav");
        let size = self.at(&wav).metadata().map(|m| m.len());
        let hrir = size.as_ref().is_ok_and(|s| *s > 0);
        let wav = wav.to_string_lossy();
        p.item(Mark::found(hrir), "HRIR file", if size.is_ok() { &wav } else { "absent" })?;
        Ok((version, hrir))
    }

    /// Whether the two rule files are there.
    fn udev(&self, p: &mut Printer) -> io::Result<(bool, bool)> {
        const RULES: &str = "/etc/udev/rules.d/91-steelseries-arctis.rules";
        const UACCESS: &str = "/etc/udev/rules.d/70-steelseries-arctis-uaccess.rules";
        p.section("E. udev rules")?;
        let (rules, uaccess) = (self.exists(RULES), self.exists(UACCESS));
        if rules {
            p.item(Mark::Ok, "udev rules file present", RULES)?;
            match self.read(RULES) {
                Some(t) if t.contains("1038") => {
                    p.item(Mark::Ok, "SteelSeries vendor ID 0x1038 found in rules", "")?;
                }
                Some(_) => p.item(Mark::Wrong, "SteelSeries vendor ID 0x1038 NOT found in rules", "")?,
                None => p.item(Mark::Missing, "could not read udev rules file", "")?,
            }
        } else {
            p.item(Mark::Missing, "udev rules file absent", RULES)?;
        }
        let state = if uaccess { "present" } else { "absent" };
        p.item(Mark::found(uaccess), &format!("early uaccess ACL rules file {state}"), UACCESS)?;

        if (self.which)("lsusb").is_none() {
            p.item(Mark::Missing, "lsusb not available", "")?;
        } else if let (true, out) = self.run(&["lsusb"], 4.0) {
            let lines = splitlines(&out);
            let mut devices = lines.iter().filter(|l| l.contains("1038") || l.contains("SteelSeries")).peekable();
            if devices.peek().is_some() {
                p.item(Mark::Ok, "SteelSeries devices found via lsusb", "")?;
            } else {
                p.item(Mark::Missing, "no SteelSeries USB devices found via lsusb", "")?;
            }
            for line in devices {
                p.detail(line)?;
            }
        }
        Ok((rules, uaccess))
    }

    fn dbus(&self, p: &mut Printer) -> io::Result<bool> {
        p.section("F. D-Bus session")?;
        if self.session_bus.is_empty() {
            p.item(Mark::Missing, "DBUS_SESSION_BUS_ADDRESS not set", "")?;
        } else {
            let address: String = self.session_bus.chars().take(70).collect();
            p.item(Mark::Ok, "DBUS_SESSION_BUS_ADDRESS set", &address)?;
        }
        let program = (self.which)("dbus-send");
        let shown = program.as_deref().unwrap_or("absent");
        p.item(Mark::found(program.is_some()), "dbus-send available", shown)?;
        let ping = [
            "dbus-send",
            "--session",
            "--dest=org.freedesktop.DBus",
            "--type=method_call",
            "--print-reply",
            "/org/freedesktop/DBus",
            "org.freedesktop.DBus.Peer.Ping",
        ];
        let (ok, _) = self.run(&ping, 4.0);
        p.item(Mark::found(ok), "D-Bus session bus reachable (Peer.Ping)", "")?;
        Ok(ok)
    }

    fn checks(&self, p: &mut Printer, s: &Services, pw: &PipeWire) -> io::Result<Dict> {
        p.section("G. Dinit implementation checks")?;
        match s.conf_absolute {
            None => {
                let label = "filter-chain.conf path (service file absent or command not parsed)";
                p.item(Mark::Missing, label, "")?;
            }
            Some(true) => p.item(Mark::Ok, "filter-chain.conf path is absolute", "")?,
            Some(false) => p.item(Mark::Wrong, "filter-chain.conf path is RELATIVE", "")?,
        }
        match s.conf_exists {
            None => p.item(Mark::Missing, "filter-chain.conf file check skipped", "")?,
            Some(true) => p.item(Mark::Ok, "filter-chain.conf file exists at that path", "")?,
            Some(false) => p.item(Mark::Wrong, "filter-chain.conf file does NOT exist at that path", "")?,
        }
        let manager = s.present.get("arctis-manager").is_some_and(Value::truthy);
        p.item(Mark::found(manager), "arctis-manager service file present", "")?;
        let depends = s.manager_depends_on.iter().any(|d| d == "pipewire");
        let found = match &s.manager_depends_on[..] {
            [] => "no depends-on found".into(),
            all => format!("found: {}", repr_strs(all)),
        };
        p.item(Mark::found(depends), "depends-on = pipewire present in arctis-manager", &found)?;
        let state = if pw.via_dinit { "running" } else { "not detected via dinitctl" };
        let label = "pipewire service exists in dinit (dinitctl status pipewire)";
        p.item(Mark::found(pw.via_dinit), label, state)?;
        let entry = "~/.config/autostart/arctis-gui-autostart.desktop";
        p.item(Mark::found(s.xdg_autostart), "XDG autostart for arctis-gui present", entry)?;
        Ok(dict! {
            "correction_b_absolute" => s.conf_absolute,
            "correction_b_exists" => s.conf_exists,
            "correction_c_am_present" => manager,
            "correction_c_depends_pipewire" => depends,
            "pipewire_via_dinit" => pw.via_dinit,
            "xdg_autostart" => s.xdg_autostart,
        })
    }

    /// Writes the whole report. Only writing it can fail.
    pub fn report(&self, out: &mut dyn Write) -> io::Result<()> {
        let p = &mut Printer(out);
        let rule = "=".repeat(60);
        p.line(&format!(
            "{rule}\n  ASM dinit diagnostic\n  Read-only — no changes made to your system\n{rule}"
        ))?;
        let (init, dinitctl) = self.init(p)?;
        let services = self.services(p)?;
        let pipewire = self.pipewire(p)?;
        let (version, hrir) = self.install(p)?;
        let (rules, uaccess) = self.udev(p)?;
        let dbus = self.dbus(p)?;
        let checks = self.checks(p, &services, &pipewire)?;
        let summary = Value::from(dict! {
            "init" => init,
            "dinitctl_version" => dinitctl,
            "services_present" => services.present,
            "services_running" => services.running,
            "services_enabled" => services.enabled,
            "xdg_autostart" => services.xdg_autostart,
            "filter_chain_conf_absolute" => services.conf_absolute,
            "filter_chain_conf_exists" => services.conf_exists,
            "filter_chain_running" => pipewire.filter_chain_running,
            "virtual_sinks_visible" => pipewire.sinks_visible,
            "udev_rules" => rules,
            "udev_uaccess_rules" => uaccess,
            "hrir" => hrir,
            "dbus_ok" => dbus,
            "asm_version" => version,
            "pipewire_version" => pipewire.version,
            "corrections" => checks,
        });
        p.line(&format!(
            "\n{rule}\n  JSON summary\n{rule}\n{}\n\n{rule}\n  Paste the output above in GitHub issue #25:\n  \
             https://github.com/loteran/Arctis-Sound-Manager/issues/25\n{rule}",
            summary.dumps_indent2()
        ))
    }
}

#[cfg(test)]
mod tests;
