//! What a report says about the machine.

use crate::machine::{file_name, last_lines, or};
use crate::{Machine, graph, os_error};
use asm_base::{Cmd, Dict, Runner, Value, pyfmt};
use std::collections::BTreeSet;

const PACKAGE: &str = "arctis-sound-manager";
const KERNEL_WORDS: [&str; 6] = ["usb", "xhci", "snd", "hid", "steelseries", "arctis"];
const ROUTING_WORDS: [&str; 4] = ["redirect", "move", "default", "link"];
const WATCHDOG_WORDS: [&str; 6] =
    ["_loopback_watchdog", "backing off", "flapping", "mislinked", "orphaned", "restarted dead"];

fn mentions(line: &str, words: &[&str]) -> bool {
    let line = line.to_lowercase();
    words.iter().any(|w| line.contains(w))
}

/// The last lines that mention one of some words.
fn last_mentions(text: &str, words: &[&str], n: usize) -> String {
    let lines: Vec<_> = pyfmt::splitlines(text).into_iter().filter(|l| mentions(l, words)).collect();
    last_lines(&lines, n)
}

/// The lines of a log about the routing.
pub(crate) fn routing_lines(log: &str) -> String {
    last_mentions(log, &ROUTING_WORDS, 50)
}

/// The JSON text in busctl's answer.
fn text_of(reply: &str) -> Option<Value> {
    let reply = Value::loads(reply).ok()?;
    Value::loads(reply.get("data").as_list()?.first()?.as_str()?).ok()
}

fn sort_keys(value: Value) -> Value {
    match value {
        Value::Dict(d) => {
            let mut entries: Vec<_> = d.into_iter().map(|(k, v)| (k, sort_keys(v))).collect();
            entries.sort_by(|a, b| a.0.cmp(&b.0));
            Value::Dict(entries.into_iter().collect::<Dict>())
        }
        Value::List(l) => Value::List(l.into_iter().map(sort_keys).collect()),
        other => other,
    }
}

/// The version in `pipewire --version`, whose first line is only a name.
fn version_line(text: &str) -> String {
    let named = |word| text.lines().find(|l| l.starts_with(word))?.split_whitespace().last();
    named("Linked").or_else(|| named("Compiled")).map_or_else(|| first_line(text), String::from)
}

fn first_line(text: &str) -> String {
    pyfmt::splitlines(pyfmt::strip(text)).first().copied().unwrap_or("").into()
}

/// How often the loopback watchdog had to act, from the daemon's log.
pub(crate) fn watchdog_activity(log: &str) -> String {
    let log = log.to_lowercase();
    let counts = WATCHDOG_WORDS.iter().map(|w| (w, log.matches(w).count()));
    let lines: Vec<_> = counts.filter(|(_, n)| *n > 0).map(|(w, n)| format!("{w}: {n}")).collect();
    lines.join("\n")
}

/// The package a program came with, as the package managers say.
pub fn owning_package(runner: &dyn Runner, program: &str) -> Option<String> {
    let rpm_format = "%{NAME} %{VERSION}-%{RELEASE} vendor=%{VENDOR}";
    let queries: [(&str, &[&str]); 3] = [
        ("rpm", &["rpm", "-qf", "--qf", rpm_format, program]),
        ("pacman", &["pacman", "-Qoq", program]),
        ("dpkg", &["dpkg", "-S", program]),
    ];
    queries.into_iter().find_map(|(manager, argv)| {
        let out = runner.run(&Cmd::new(argv).timeout(3.0)).ok().filter(|o| o.ok())?;
        let line = first_line(&out.out());
        let name = if manager == "dpkg" { line.split(':').next()? } else { &line };
        (!line.is_empty()).then(|| format!("owned-by[{manager}]={name}"))
    })
}

impl Machine {
    pub(crate) fn kernel_log(&self, boot: &str) -> String {
        let mut log = self.output(&["journalctl", "-k", "-b", boot, "--no-pager", "-o", "short"], 10.0);
        if log.is_empty() && boot == "0" {
            log = self.output(&["dmesg", "-T"], 5.0);
        }
        last_mentions(&log, &KERNEL_WORDS, 60)
    }

    pub(crate) fn container(&self) -> String {
        asm_svc::container_env(&self.lookup, &self.path("/.dockerenv")).unwrap_or("native".into())
    }

    /// Every way ASM is installed: more than one is trouble.
    pub(crate) fn installations(&self) -> Vec<String> {
        let mut found = Vec::new();
        let mut add = |manager, version: &str| found.push(format!("{manager}={version}"));
        let version = |out: String| or(out, "?");
        if let Some(out) = self.output_if_ok(&["rpm", "-q", "--qf", "%{VERSION}", PACKAGE], 3.0) {
            add("rpm", &version(out));
        }
        if let Some(out) = self.output_if_ok(&["pacman", "-Q", PACKAGE], 3.0) {
            add("pacman", out.split_whitespace().nth(1).unwrap_or("?"));
        }
        // This build's own package.
        if let Some(out) = self.output_if_ok(&["pacman", "-Q", "arctis-sound-manager-rs"], 3.0) {
            add("pacman-rs", out.split_whitespace().nth(1).unwrap_or("?"));
        }
        if let Some(out) = self.output_if_ok(&["dpkg-query", "-W", "-f=${Version}", PACKAGE], 3.0) {
            add("apt", &version(out));
        }
        let pipx = self.output_if_ok(&["pipx", "list", "--short"], 3.0).unwrap_or_default();
        if let Some(line) = pipx.lines().find(|l| l.starts_with(PACKAGE)) {
            add("pipx", line.split_whitespace().nth(1).unwrap_or("?"));
        }
        found.extend(owning_package(&*self.runner, &self.program));
        let copies = self.run(&["bash", "-c", "type -aP asm-daemon"], 2.0).map(|o| o.out());
        let copies = copies.unwrap_or_default();
        let copies = pyfmt::splitlines(pyfmt::strip(&copies)).into_iter().filter(|c| !c.is_empty());
        let copies: BTreeSet<_> = copies.map(|c| self.real_path(c)).collect();
        if copies.len() > 1 {
            let copies: Vec<_> = copies.into_iter().collect();
            found.push(format!("asm-daemon binaries in PATH: {}", pyfmt::repr_strs(&copies)));
        }
        found
    }

    fn real_path(&self, path: &str) -> String {
        let real = self.path(path).canonicalize().unwrap_or(path.into());
        let inside = real.strip_prefix(&self.root).ok().filter(|_| !self.root.as_os_str().is_empty());
        inside.map_or(real.to_string_lossy().into_owned(), |p| format!("/{}", p.to_string_lossy()))
    }

    /// What the daemon knows about the headset.
    pub(crate) fn device_status(&self) -> String {
        let reply = self.ask_daemon("GetStatus");
        if reply.is_empty() {
            return "(no reply — is the arctis-manager daemon running?)".into();
        }
        text_of(&reply).map_or(reply, |status| sort_keys(status).dumps_indent2())
    }

    pub(crate) fn watch_summary(&self) -> Option<Value> {
        text_of(&self.ask_daemon("GetWatchSummary")).filter(|v| v.as_dict().is_some())
    }

    fn ask_daemon(&self, method: &str) -> String {
        let argv = [
            "busctl",
            "--user",
            "--json=short",
            "call",
            "name.giacomofurlan.ArctisManager.Next",
            "/name/giacomofurlan/ArctisManager/Next/Status",
            "name.giacomofurlan.ArctisManager.Next.Status",
            method,
        ];
        self.output(&argv, 5.0)
    }

    pub(crate) fn distribution(&self) -> String {
        let answer = self.run(&["lsb_release", "-d"], 2.0).ok().filter(|o| o.ok());
        let answer = answer.and_then(|o| Some(pyfmt::strip(o.out().split_once(':')?.1).to_string()));
        if let Some(name) = answer.filter(|n| !n.is_empty()) {
            return name;
        }
        let Ok(release) = self.read("/etc/os-release") else {
            #[cfg(target_os = "macos")]
            if self.root.as_os_str().is_empty() {
                return asm_macos::system::name();
            }
            return "Linux".into();
        };
        let name = release.lines().find_map(|l| l.strip_prefix("PRETTY_NAME="));
        name.map_or(String::new(), |n| n.trim().trim_matches('"').into())
    }

    pub(crate) fn pipewire_version(&self) -> String {
        let ask = |prefix: &[String]| {
            let argv = prefix.iter().map(String::as_str).chain(["pipewire", "--version"]).collect::<Vec<_>>();
            match self.run(&argv, 5.0) {
                Ok(o) if !o.ok() => "not found".into(),
                Ok(o) => or(version_line(&o.out()), "unknown"),
                Err(_) => "unknown".into(),
            }
        };
        let here = ask(&[]);
        let contained = asm_svc::container_env(&self.lookup, &self.path("/.dockerenv")).is_some();
        match asm_svc::host_exec(contained, &self.which).filter(|e| !e.is_empty()) {
            // The host's is the one that runs the filters.
            Some(host) => format!("{} (host), {here} (container)", ask(&host)),
            None => here,
        }
    }

    pub(crate) fn usb_hid(&self) -> String {
        let out = self.run(&["asm-cli", "tools", "arctis-devices"], 5.0);
        out.map_or(String::new(), |o| pyfmt::strip(&if o.ok() { o.out() } else { o.err() }).into())
    }

    pub(crate) fn unit_state(&self, unit: &str) -> String {
        or(self.output(&["systemctl", "--user", "is-active", unit], 5.0), "unknown")
    }

    pub(crate) fn default_sink(&self) -> String {
        or(self.output(&["pactl", "get-default-sink"], 5.0), "unknown")
    }

    pub(crate) fn unit_log(&self, unit: &str, lines: &str) -> String {
        self.output(&["journalctl", "--user", "-u", unit, "-n", lines, "--no-pager"], 5.0)
    }

    pub(crate) fn daemon_log(&self, lines: &str) -> String {
        let argv =
            ["journalctl", "--user", "-u", "arctis-manager.service", "-n", lines, "--no-pager", "--output=short"];
        self.output_if_ok(&argv, 5.0).unwrap_or_default()
    }

    /// The outputs WirePlumber remembers for the virtual ones.
    pub(crate) fn restored_streams(&self) -> String {
        let path = format!("{}/.local/state/wireplumber/restore-stream", self.home);
        let text = self.read(&path).unwrap_or_default();
        let ours = |l: &&str| l.contains("Arctis") && (l.contains("target") || l.contains("alsa_output"));
        pyfmt::splitlines(&text).into_iter().filter(ours).take(40).collect::<Vec<_>>().join("\n")
    }

    pub(crate) fn safe_mode(&self) -> String {
        match self.read(&format!("{}/.config/arctis_manager/filter_chain_safe_mode.json", self.home)) {
            Ok(text) => format!("ARMED — EQ config regeneration is suppressed\n{}", pyfmt::strip(&text)),
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => "not armed".into(),
            Err(_) => "(unknown)".into(),
        }
    }

    fn confs(&self, dir: &str) -> Vec<String> {
        self.find(vec![dir.into()], |n| n.ends_with(".conf"))
    }

    /// The names of the filter-chain configs in a directory next to the
    /// active one.
    pub(crate) fn filter_chain_confs(&self, dir: &str) -> Vec<String> {
        let confs = self.confs(&format!("{}/.config/pipewire/{dir}", self.home));
        confs.iter().map(|p| file_name(p).to_string()).collect()
    }

    /// The filter-chain configs with their text.
    pub(crate) fn filter_chain_texts(&self) -> String {
        let dir = format!("{}/.config/pipewire/filter-chain.conf.d", self.home);
        let files = self.list(&dir).unwrap_or_default().into_iter().filter(|p| self.path(p).is_file());
        let shown = files.map(|p| {
            let text = self.read(&p).unwrap_or_else(|e| format!("(could not read: {})", os_error(&e)));
            format!("### {}\n```\n{}\n```", file_name(&p), pyfmt::strip(&text))
        });
        shown.collect::<Vec<_>>().join("\n\n")
    }

    /// What is added to the config of the PipeWire daemon itself.
    pub(crate) fn drop_ins(&self) -> String {
        let user = (format!("{}/.config/pipewire", self.home), "~/.config/pipewire");
        let mut out = Vec::new();
        for (dir, label) in [user, ("/etc/pipewire".into(), "/etc/pipewire")] {
            for path in self.confs(&format!("{dir}/pipewire.conf.d")) {
                let text = self.read(&path).unwrap_or_default();
                let note = if text.contains("libpipewire-module-filter-chain") {
                    "   [!] loads a filter-chain in the pipewire daemon"
                } else if text.contains("libpipewire-module-loopback") {
                    "   (loopback)"
                } else {
                    ""
                };
                out.push(format!("{label}/pipewire.conf.d/{}{note}", file_name(&path)));
            }
        }
        out.join("\n")
    }

    pub(crate) fn streamer_mode(&self) -> String {
        if !(self.setting)("streamer_mode").truthy() {
            return String::new();
        }
        let mix = self.read(&format!("{}/.config/arctis_manager/stream_mix.json", self.home));
        let mix = mix.map(|t| pyfmt::strip(&t).to_string());
        format!("ON\n{}", mix.unwrap_or("(no stream_mix.json: defaults)".into()))
    }

    pub(crate) fn pw_objects(&self) -> Option<Vec<Value>> {
        graph::parse(&self.output(&["pw-dump"], 8.0))
    }

    pub(crate) fn dbus_session(&self) -> String {
        let bus = format!("/run/user/{}/bus", self.uid);
        let known = if self.exists(&bus) { &bus } else { "<not set>" };
        or(self.env("DBUS_SESSION_BUS_ADDRESS"), known)
    }

    /// How a Steam Game Mode session shows, None in another one.
    pub(crate) fn gamescope(&self) -> Option<&'static str> {
        let process = !self.output(&["pgrep", "-x", "gamescope"], 5.0).is_empty();
        let desktop = ["XDG_CURRENT_DESKTOP", "XDG_SESSION_DESKTOP"].map(|k| self.env(k).to_lowercase());
        match (process, desktop.iter().any(|d| d.contains("gamescope"))) {
            (true, true) => Some("yes (process found + XDG env match)"),
            (true, false) => Some("yes (gamescope process found)"),
            (false, true) => Some(r#"yes (XDG_CURRENT_DESKTOP/XDG_SESSION_DESKTOP contains "gamescope")"#),
            (false, false) => None,
        }
    }

    /// Every playing stream and where it goes.
    pub(crate) fn playing(&self) -> String {
        let problem = match self.pulse_playing() {
            Ok(playing) => return playing,
            Err(e) => e,
        };
        let streams = self.output(&["pactl", "list", "sink-inputs", "short"], 5.0);
        let problem =
            format!("(playback streams unavailable: PulseError({}))", pyfmt::repr_str(&problem));
        format!("- **Default sink**: `{}`\n```\n{}\n```", self.default_sink(), or(streams, &problem))
    }

    fn pulse_playing(&self) -> Result<String, String> {
        let ask = |what: &[&str]| {
            let argv = [&["pactl", "--format=json"], what].concat();
            let out = self.run(&argv, 10.0).map_err(|e| e.to_string())?;
            if !out.ok() {
                return Err(format!("pactl {}: exit {}", what.join(" "), out.code));
            }
            Value::loads(&out.out()).map_err(|e| e.to_string())
        };
        let list = |what| match ask(&["list", what])? {
            Value::List(l) => Ok(l),
            _ => Err(format!("pactl list {what}: not a list")),
        };
        let sinks = list("sinks")?;
        let info = ask(&["info"])?;
        let streams = list("sink-inputs")?;
        let default = info.get("default_sink_name").as_str().filter(|n| !n.is_empty()).unwrap_or("unknown");
        let mut out = vec![format!("- **Default sink**: `{default}`")];
        if streams.is_empty() {
            out.push("- (no playback stream at all)".into());
        }
        for stream in &streams {
            let prop = |k| stream.get("properties").get(k).as_str().filter(|v| !v.is_empty());
            let app = prop("application.name").or_else(|| prop("media.name")).unwrap_or("?");
            let index = stream.get("sink").as_i64().unwrap_or(0);
            let sink = sinks.iter().find(|s| s.get("index").as_i64() == Some(index));
            let sink = sink.map_or(format!("#{index}"), |s| s.get("name").as_str().unwrap_or("").into());
            let state = if stream.get("corked").truthy() { "corked" } else { "running" };
            out.push(format!("- `{app}` -> `{sink}` ({state})"));
        }
        Ok(out.join("\n"))
    }
}
