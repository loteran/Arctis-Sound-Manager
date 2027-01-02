//! The text of a report.

use crate::machine::{file_name, last_lines, or};
use crate::redact::Redactor;
use crate::{Machine, collect, graph, os_error};
use asm_base::{Value, pyfmt};
use asm_udevcheck::{RULES_PATHS, UACCESS_RULES_PATHS};
use std::io;

const EQ_CONFS: [&str; 4] =
    ["sonar-chat-eq.conf", "sonar-game-eq.conf", "sonar-media-eq.conf", "sonar-output-eq.conf"];

const QUESTIONS: &str = "## Steps to reproduce
<!-- Describe what you were doing when the bug occurred -->

## Expected behavior

## Actual behavior";

const GAMESCOPE: &str = "<!-- Gamescope session detected.  WirePlumber routing policy in Game Mode
     can repeatedly mis-route loopbacks, causing audio cuts (issue #90). -->";
const WATCHDOG: &str = r#"<!-- Non-zero counts here indicate the watchdog had to intervene.
     High "flapping" or "backing off" counts = issue #90 (Gamescope). -->"#;
const INSTALLATIONS: &str =
    "<!-- More than one entry below = duplicate install. Run scripts/uninstall.sh to clean up. -->";
const ARCTIS_NODES: &str = "<!-- Empty while the USB section above shows the headset = PipeWire
     does not see the device (common in Distrobox when the PipeWire
     sockets are not forwarded into the container). -->";
const GRAPH: &str = r#"<!-- The whole audio graph, not just Arctis nodes, on purpose: a second
     unrelated output in the same state as the headset distinguishes "ASM
     holds this device" from "this machine never suspends anything".
     state=running with nothing playing means something is driving the
     device; the links say what. Routing props in [brackets] show whether
     the on-disk config reached the running graph. -->"#;
const CLIENTS: &str = "<!-- Cross-reference with client.id in the graph above. A link is
     refused when the client owning either end cannot see the other
     node, so this is where a refused link is explained. Any
     pipewire.sec.* field means a security context is restricting
     that client. -->";
const PW_TOP: &str = "<!-- Connected is not the same as running. The ERR column is the xrun
     counter: sustained xruns on the surround chain are audible as
     crackling (#183). -->";
const PCMS: &str = "<!-- The layer below PipeWire. A PCM still open here while the graph
     looks idle means something holds the device at the ALSA level. -->";
const SETTINGS: &str = r#"<!-- Spatial Audio, HRIR choice, "make the headset the default output",
     forced quantum: each of these has had to be asked for by hand in a
     recent issue. City, tokens and e-mail are stripped. -->"#;
const BEHAVIOUR: &str = "<!-- What ASM itself spawned or connected to in the last 15 minutes, with
     anything that happened while idle. Local counters, no personal data. -->";
const OVERRIDES: &str = "<!-- A stale copy here shadows the packaged profile and can hide a
     product id added by a later release (#146). Usually empty. -->";
const RESTORED: &str = "<!-- A stored target pointing at alsa_output...analog-stereo here is the
     restore-stream poison that pins the loopback to the physical sink
     and drives the endless mislink loop (#100). Fix: stop wireplumber,
     remove the Arctis lines from ~/.local/state/wireplumber/restore-stream,
     restart wireplumber. -->";
const SAFE_MODE: &str = "<!-- Safe mode ARMED suppresses EQ config regeneration (#88): missing
     sonar-*-eq.conf below means those EQ nodes never load and every
     loopback orphans on an absent target = no audio. Recovery: reset
     safe mode from the app (re-enables EQ), then restart the daemon. -->";
const DROP_INS: &str = "<!-- A filter-chain declared here loads IN ADDITION to the ones
     filter-chain.service already loads from the directory above.
     Both copies answer to the same node.name, so every route ASM
     sets by name becomes ambiguous and the audio stops at the
     virtual sink: meters move, headset stays silent (#205).
     Check this against the duplicate-name warning in the graph. -->";
const CLIPS: &str = "<!-- Clips takes one of two routes and they fail for different
     reasons. With a ScreenCast portal it asks the portal, which is
     what gives window and multi-monitor selection. Without one —
     xdg-desktop-portal-gtk, so XFCE/MATE/Cinnamon — it captures X11
     directly. Neither works on Wayland with no portal (#214). -->";
const USB_ACCESS: &str = r#"<!-- Read straight from sysfs and the device node, so this section
     still fills in when ASM cannot open the device at all, which is
     the case every permission report is about (#190).
     "writable ... NO" with a rules file present and no named ACL
     entry = the rules did not reach THIS device (udev ran after the
     dongle enumerated); replugging it, or `udevadm trigger`, applies
     them. No SteelSeries device listed at all = nothing for the
     rules to match, and the problem is upstream of ASM. -->"#;
const COREDUMP: &str = "<!-- Captured from the systemd coredump store. Empty on non-systemd
     distros or when no coredump was recorded. -->";
const CONFS: &str = "<!-- A LADSPA plugin referenced here but absent on the host filesystem
     is the most likely segfault cause (issue #88). -->";
const SAVED_ROUTING: &str = "<!-- The router re-applies these every few seconds. A stale entry here
     sends an app back to the wrong output however it is moved (#444). -->";
const NO_KERNEL_LOG: &str = "(none — or kernel journal unreadable: needs the systemd-journal/wheel \
                             group and a persistent journal)";

fn head(text: &str, chars: usize) -> &str {
    text.char_indices().nth(chars).map_or(text, |(i, _)| &text[..i])
}

fn tail(text: &str, chars: usize) -> &str {
    let start = chars.checked_sub(1).and_then(|n| text.char_indices().rev().nth(n));
    start.map_or(text, |(i, _)| &text[i..])
}

/// A report being written.
#[derive(Default)]
struct Text(String);

impl Text {
    fn line(&mut self, line: &str) {
        self.0 += line;
        self.0 += "\n";
    }

    /// A titled block, with a comment for whoever reads the report.
    fn block(&mut self, title: &str, comment: &str, language: &str, body: &str) {
        self.line(&format!("## {title}"));
        if !comment.is_empty() {
            self.line(comment);
        }
        self.line(&format!("```{language}\n{body}\n```\n"));
    }

    /// The same, left out when there is nothing to show.
    fn section(&mut self, title: &str, comment: &str, body: &str) {
        if !body.is_empty() {
            self.block(title, comment, "", body);
        }
    }
}

/// What was playing at one moment, best taken while the problem is there.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Snapshot {
    pub taken_at: String,
    pub playing: String,
    pub routing_log: String,
}

impl Snapshot {
    fn text(&self) -> String {
        format!(
            "**Taken while the problem was happening: {}**\n\n## Playing right now\n{}\n\n",
            self.taken_at, self.playing
        )
    }
}

/// What was collected for a report.
pub struct SystemInfo {
    environment: String,
    short_environment: String,
    playing: String,
    /// What comes before and after the crash.
    first: String,
    rest: String,
    redactor: Redactor,
}

impl SystemInfo {
    /// The whole report, to attach to an issue.
    pub fn report(&self, traceback: &str, live: Option<&Snapshot>) -> String {
        let mut out = Text(self.environment.clone());
        match live {
            Some(live) => {
                out.0 += &live.text();
                let title = "Routing log (last lines mentioning Redirect/move/default/link)";
                out.section(title, "", &live.routing_log);
            }
            None => out.line(&format!("## Playing right now\n{}\n", self.playing)),
        }
        out.0 += &self.first;
        out.section("Crash traceback", "", pyfmt::strip(traceback));
        out.0 += &self.rest;
        self.redactor.redact(&out.0)
    }

    /// The text of the issue itself. `attachment` is where the whole report
    /// was written, "" when it was not.
    pub fn short_report(&self, traceback: &str, attachment: &str, live: Option<&Snapshot>) -> String {
        let mut out = Text(self.short_environment.clone());
        if let Some(live) = live {
            out.0 += &live.text();
        }
        let lines = pyfmt::splitlines(pyfmt::strip(traceback));
        out.section("Crash traceback (last 30 lines)", "", &last_lines(&lines, 30));
        if !attachment.is_empty() {
            out.line(&format!(
                "## Full diagnostic\n\
                 > Drag-and-drop **`{}`** into the issue editor below.\n\
                 > File location on disk: `{attachment}`\n\
                 > Contains: USB tree, udev rules, PA/PW sinks, WirePlumber state, journalctl logs.\n",
                file_name(attachment)
            ));
        }
        out.0 += QUESTIONS;
        self.redactor.redact(&out.0)
    }
}

impl Machine {
    pub fn snapshot(&self) -> Snapshot {
        Snapshot {
            taken_at: self.date_text(self.clock.wall()),
            playing: self.playing(),
            routing_log: collect::routing_lines(&self.daemon_log("1000")),
        }
    }

    /// Looks at everything a report shows. Takes some seconds.
    pub fn collect(&self) -> SystemInfo {
        let installations = self.installations();
        let log = self.daemon_log("100");
        let gamescope = self.gamescope();
        let desktop = self.env_or_unset("XDG_CURRENT_DESKTOP");

        let system = format!(
            "- **ASM version**: {}\n- **OS**: {} (kernel {})\n- **PipeWire**: {}\n- **Desktop / Session**: \
             {desktop} / {}",
            self.version,
            self.distribution(),
            self.kernel,
            self.pipewire_version(),
            self.env_or_unset("XDG_SESSION_TYPE")
        );
        // The daemon looks for headsets itself, without help from udev.
        let monitor = "- **USB monitor backend**: polling";
        let container = format!("- **Container environment**: {}", self.container());
        let environment = [
            "## Environment".into(),
            system.clone(),
            format!("- **D-Bus session**: `{}`", self.dbus_session()),
            monitor.into(),
            container.clone(),
            format!("- **PIPEWIRE_RUNTIME_DIR**: `{}`", self.env_or_unset("PIPEWIRE_RUNTIME_DIR")),
            format!("- **PULSE_SERVER**: `{}`", self.env_or_unset("PULSE_SERVER")),
            format!(
                "- **PipeWire services**: pipewire={} pipewire-pulse={}",
                self.unit_state("pipewire"),
                self.unit_state("pipewire-pulse")
            ),
            format!("- **filter-chain.service**: {}", self.unit_state("filter-chain")),
            format!("- **Default output**: `{}`", self.default_sink()),
            format!("- **Gamescope session**: {}\n\n", gamescope.unwrap_or("no")),
        ];
        let methods = or(installations.join(", "), "?");

        let mut first = Text::default();
        if let Some(detection) = gamescope {
            first.line(&format!(
                "## Gamescope / Steam Game Mode\n{GAMESCOPE}\n- **Detection**: {detection}\n\
                 - **XDG_CURRENT_DESKTOP**: `{desktop}`\n- **XDG_SESSION_DESKTOP**: `{}`\n",
                self.env_or_unset("XDG_SESSION_DESKTOP")
            ));
        }
        let activity = collect::watchdog_activity(&log);
        first.section("Loopback watchdog activity (from recent daemon logs)", WATCHDOG, &activity);
        let list: Vec<_> = installations.iter().map(|i| format!("- {i}")).collect();
        first.section("ASM installation(s) detected", INSTALLATIONS, &list.join("\n"));

        SystemInfo {
            environment: environment.join("\n"),
            short_environment: format!(
                "## Environment\n{system}\n{monitor}\n{container}\n- **Install methods**: {methods}\n\n"
            ),
            playing: self.playing(),
            first: first.0,
            rest: self.details(&log),
            redactor: Redactor::of(self),
        }
    }

    fn details(&self, log: &str) -> String {
        let mut out = Text::default();
        out.block("Device status (what the daemon decodes)", "", "json", &self.device_status());
        out.section("USB HID devices", "", &self.usb_hid());
        out.section("Headset access (hidraw)", "", &self.headset_access());
        out.section("USB resume/reset state (issue #238)", "", &self.usb_resets());
        for (title, what) in [("audio cards", "cards"), ("sinks", "sinks"), ("sources", "sources")] {
            let list = self.output(&["pactl", "list", what, "short"], 5.0);
            out.section(&format!("PipeWire {title}"), "", &list);
        }
        // Without it, a headset with no microphone cannot be told from a card
        // set to "output only" (#509).
        let cards = Value::loads(&self.output(&["pactl", "--format=json", "list", "cards"], 5.0)).unwrap_or_default();
        let active = |c: &Value| Some(format!("{}: {}", c.get("name").as_str()?, c.get("active_profile").as_str()?));
        let active: Vec<String> = cards.as_list().into_iter().flatten().filter_map(active).collect();
        out.section("PipeWire audio cards — active profile", "", &active.join("\n"));
        let objects = self.pw_objects();
        let ours = match &objects {
            Some(objects) => graph::arctis_nodes(objects),
            None => graph::arctis_blocks(&self.output(&["pactl", "list", "sinks"], 5.0), "Sink"),
        };
        let ours = or(ours, "(none — PipeWire does not see any Arctis node)");
        out.section("PipeWire — Arctis nodes", ARCTIS_NODES, &ours);
        out.section("Audio graph — node states and links", GRAPH, &graph::audio_graph(objects.as_deref()));
        out.section("PipeWire clients and their access level", CLIENTS, &graph::clients(objects.as_deref()));
        let top = self.output(&["pw-top", "-b", "-n", "1"], 15.0);
        let top = or(top, "(pw-top unavailable — install pipewire-utils?)");
        out.section("Nodes actually processing audio (`pw-top`)", PW_TOP, &top);
        out.section("ALSA PCM state (kernel view)", PCMS, &self.alsa_pcm_state());
        out.block("ASM settings (redacted)", SETTINGS, "json", &self.settings());
        out.block("Behaviour check", BEHAVIOUR, "", &(self.behaviour)(self.watch_summary().as_ref()).join("\n"));
        out.section("User device YAML overrides", OVERRIDES, &self.device_overrides());
        let status = self.output_if_ok(&["wpctl", "status"], 5.0).unwrap_or_default();
        out.section("WirePlumber (`wpctl status`)", "", tail(&status, 3000));
        out.section("WirePlumber restore-stream — Arctis targets", RESTORED, &self.restored_streams());
        self.filter_chain_presence(&mut out);
        if (self.setting)("clips_enabled").truthy() {
            out.section("Clips — how it can capture this screen", CLIPS, &self.clips_capture());
        }
        self.udev_rules(&mut out);

        let filter_chain = self.unit_log("filter-chain", "80");
        let core = self.output(&["coredumpctl", "info", "--no-pager", "pipewire"], 10.0);
        let core = last_lines(&pyfmt::splitlines(&core), 200);
        out.section("Recent daemon logs", "", tail(log, 4000));
        out.section(
            "PipeWire logs (`journalctl --user -u pipewire`, last 20)",
            "",
            tail(&self.unit_log("pipewire", "20"), 3000),
        );
        let overrides = match self.read(&format!("{}/.config/arctis_manager/routing_overrides.json", self.home)) {
            Ok(text) => text,
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => "(none saved)".into(),
            Err(e) => format!("(could not read: {e})"),
        };
        out.block("Saved app routing (`routing_overrides.json`)", SAVED_ROUTING, "json", tail(&overrides, 3000));
        out.section(
            "Media router logs (`journalctl --user -u arctis-video-router`, last 60)",
            "",
            tail(&self.unit_log("arctis-video-router", "60"), 5000),
        );
        out.section(
            "filter-chain logs (`journalctl --user -u filter-chain`, last 80)",
            "",
            tail(&filter_chain, 6000),
        );
        for (boot, title) in [("0", "this boot"), ("-1", "previous boot")] {
            let title = format!("Kernel USB/sound messages ({title})");
            out.section(&title, "", &or(self.kernel_log(boot), NO_KERNEL_LOG));
        }
        let title = "filter-chain coredump backtrace (`coredumpctl info pipewire`)";
        out.section(title, COREDUMP, tail(&core, 6000));
        out.section("Streamer mode", "", &self.streamer_mode());
        let confs = self.filter_chain_texts();
        if !confs.is_empty() {
            let title = "ASM filter-chain configs (`~/.config/pipewire/filter-chain.conf.d/`)";
            out.line(&format!("## {title}\n{CONFS}\n\n{confs}\n"));
        }
        out.0 += QUESTIONS;
        out.0
    }

    fn filter_chain_presence(&self, out: &mut Text) {
        let active = self.filter_chain_confs("filter-chain.conf.d");
        let disabled = self.filter_chain_confs("filter-chain.conf.d.disabled");
        let missing: Vec<_> = EQ_CONFS.into_iter().filter(|c| !active.iter().any(|a| a == c)).collect();
        out.line("## Filter-chain safe mode & config presence");
        out.line(SAFE_MODE);
        out.line(&format!("- **Safe mode**: {}", self.safe_mode()));
        if !missing.is_empty() {
            let missing = missing.join(", ");
            out.line(&format!("- ⚠️ **Missing EQ configs (no audio on these channels)**: `{missing}`"));
        }
        out.line(&format!(
            "\n`filter-chain.conf.d/` (active — read by `filter-chain.service`):\n```\n{}\n```\n\
             `filter-chain.conf.d.disabled/` (moved aside by ASM safe mode):\n```\n{}\n```\n\n\
             `pipewire.conf.d/` (read by the pipewire daemon itself):\n{DROP_INS}\n```\n{}\n```\n",
            or(active.join("\n"), "(empty — no ASM filter-chain configs loaded)"),
            or(disabled.join("\n"), "(none)"),
            or(self.drop_ins(), "(no drop-ins)")
        ));
    }

    fn udev_rules(&self, out: &mut Text) {
        let paths: Vec<_> =
            RULES_PATHS.into_iter().chain(UACCESS_RULES_PATHS).filter(|p| self.exists(p)).collect();
        if !paths.is_empty() {
            let texts = paths.iter().map(|p| {
                let text = self.read(p).unwrap_or_else(|e| format!("(could not read: {})", os_error(&e)));
                format!("### {p}\n{text}")
            });
            let valid = if (self.udev_rules_valid)() { "✅ valid" } else { "❌ invalid/missing" };
            out.line(&format!(
                "## udev rules\n- `is_udev_rules_valid()`: {valid}\n- Paths present: `{}`\n```\n{}\n```\n",
                pyfmt::repr_strs(&paths),
                head(&texts.collect::<Vec<_>>().join("\n"), 6000)
            ));
        }
        out.section("USB device access", USB_ACCESS, head(&self.usb_access(&paths), 6000));
    }

    /// Where written reports are.
    pub fn reports_dir(&self) -> String {
        format!("{}/.cache/arctis-sound-manager/reports", self.home)
    }

    /// Writes a report to a file and returns its path.
    pub fn write_report(&self, text: &str) -> io::Result<String> {
        let [y, mo, d, h, mi, s] = self.date(self.clock.wall());
        let name = format!("bug-report-{y:04}{mo:02}{d:02}-{h:02}{mi:02}{s:02}.md");
        let path = format!("{}/{name}", self.reports_dir());
        self.write(&path, text)?;
        Ok(path)
    }
}
