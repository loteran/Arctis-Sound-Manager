use crate::PackageManager;
use crate::system::Probe;
use asm_svc::Init;

/// How bad it is that a dependency is missing, the least first.
#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord)]
pub enum Severity {
    Optional,
    Degraded,
    Blocking,
}

impl Severity {
    pub fn as_str(self) -> &'static str {
        match self {
            Severity::Optional => "optional",
            Severity::Degraded => "degraded",
            Severity::Blocking => "blocking",
        }
    }
}

/// Which side needs a dependency when ASM runs in a container.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Scope {
    Container,
    Host,
}

impl Scope {
    pub fn as_str(self) -> &'static str {
        match self {
            Scope::Container => "container",
            Scope::Host => "host",
        }
    }
}

pub(crate) enum Install {
    Nothing,
    /// The packages for dnf, apt, pacman and zypper.
    Packages([&'static [&'static str]; 4]),
    /// Packaged by a copr on Fedora, built from source on Debian.
    Rnnoise,
    /// One of ASM's own commands.
    Own(&'static [&'static str]),
    RestartPipewire,
}

/// One dependency. Its name identifies it.
pub struct Check {
    pub name: &'static str,
    pub severity: Severity,
    /// What does not work without it.
    pub feature: &'static str,
    /// What the user has to do; "" when the command is all.
    pub user_action: &'static str,
    pub scope: Scope,
    pub(crate) probe: Probe,
    pub(crate) install: Install,
}

#[derive(Clone, Copy)]
pub struct CheckResult {
    pub check: &'static Check,
    pub ok: bool,
}

/// The failed checks that are at least this bad.
pub fn failing(results: &[CheckResult], least: Severity) -> Vec<CheckResult> {
    results.iter().filter(|r| !r.ok && r.check.severity >= least).copied().collect()
}

const RNNOISE_COPR: &str = "dnf copr enable -y lkiesow/noise-suppression-for-voice \
    && dnf install -y ladspa-realtime-noise-suppression-plugin";
const RNNOISE_SOURCE: &str = "set -e; \
    apt-get install -y --no-install-recommends git cmake build-essential; \
    tmp=\"$(mktemp -d)\"; \
    git clone --depth 1 https://github.com/werman/noise-suppression-for-voice.git \"$tmp\"; \
    cmake -S \"$tmp\" -B \"$tmp/build\" \
    -DBUILD_VST_PLUGIN=OFF -DBUILD_VST3_PLUGIN=OFF -DBUILD_LV2_PLUGIN=OFF \
    -DBUILD_AU_PLUGIN=OFF -DBUILD_AUV3_PLUGIN=OFF -DBUILD_TESTS=OFF \
    -DBUILD_LADSPA_PLUGIN=ON; \
    cmake --build \"$tmp/build\" -j\"$(nproc)\"; \
    install -Dm644 \"$tmp/build/bin/ladspa/librnnoise_ladspa.so\" \
    /usr/lib/ladspa/librnnoise_ladspa.so; \
    rm -rf \"$tmp\"";

impl Install {
    /// The command, without what gives it its privileges.
    pub(crate) fn command(&self, manager: Option<PackageManager>, init: impl Fn() -> Init) -> Option<Vec<String>> {
        let packages = |of: &[&'static [&'static str]; 4]| {
            let manager = manager?;
            Some([&manager.install()[..], of[manager as usize]].concat())
        };
        let argv = match self {
            Install::Nothing => return None,
            Install::Packages(p) => packages(p)?,
            Install::Rnnoise => match manager? {
                PackageManager::Dnf => vec!["bash", "-c", RNNOISE_COPR],
                PackageManager::Apt => vec!["bash", "-c", RNNOISE_SOURCE],
                PackageManager::Pacman => packages(&[&[], &[], &["noise-suppression-for-voice"], &[]])?,
                PackageManager::Zypper => packages(&[&[], &[], &[], &["ladspa-rnnoise"]])?,
            },
            Install::Own(argv) => argv.to_vec(),
            Install::RestartPipewire if init() == Init::Dinit => {
                vec!["sh", "-c", "dinitctl restart pipewire && dinitctl restart pipewire-pulse"]
            }
            Install::RestartPipewire => vec!["systemctl", "--user", "restart", "pipewire", "pipewire-pulse"],
        };
        Some(argv.into_iter().map(String::from).collect())
    }
}

const fn check(severity: Severity, name: &'static str, feature: &'static str, probe: Probe, install: Install) -> Check {
    Check { name, severity, feature, user_action: "", scope: Scope::Container, probe, install }
}

use Install::*;
use Severity::*;

/// What ASM needs.
pub static CHECKS: [Check; 24] = [
    check(
        Blocking,
        "LADSPA SWH plugins (plate_1423 / sc4m_1916 / gate_1410)",
        "Spatial Audio, Smart Volume, mic noise gate",
        Probe::Ladspa(&["plate_1423.so", "sc4m_1916.so", "gate_1410.so"]),
        Packages([&["ladspa-swh-plugins"], &["swh-plugins"], &["swh-plugins"], &["ladspa-swh-plugins"]]),
    ),
    Check {
        user_action: "On Debian, Ubuntu and derivatives the plugin is not packaged, so Install \
                      builds it from source (downloads git/cmake/build-essential, compiles \
                      the LADSPA plugin only — takes a moment). Without it, only ClearCast \
                      mic noise suppression is unavailable.",
        ..check(
            Degraded,
            "rnnoise LADSPA plugin",
            "ClearCast mic noise suppression",
            Probe::Ladspa(&["librnnoise*.so"]),
            Rnnoise,
        )
    },
    Check {
        scope: Scope::Host,
        ..check(
            Blocking,
            "udev rules",
            "non-root USB access",
            Probe::UdevRules,
            Own(&["asm-cli", "udev", "write-rules", "--force", "--reload"]),
        )
    },
    Check {
        user_action: "This container has no bridge to the host, so ASM cannot write \
                      udev rules from in here. Run ASM on the host itself, or \
                      recreate the container with distrobox, which provides \
                      distrobox-host-exec. There is no package to install for this.",
        ..check(
            Degraded,
            "distrobox-host-exec",
            "reaching the host from inside a container (udev rules)",
            Probe::HostBridge,
            Nothing,
        )
    },
    check(
        Blocking,
        "HRIR file (EAC_Default.wav)",
        "Spatial Audio (HeSuVi convolution)",
        Probe::Hrir,
        Own(&["asm-setup"]),
    ),
    check(
        Blocking,
        "filter-chain.service",
        "Sonar EQ + HeSuVi runtime",
        Probe::FilterChain,
        Own(&["asm-setup"]),
    ),
    check(
        Blocking,
        "pactl CLI (pulseaudio-utils)",
        "audio routing + default-sink save/restore",
        Probe::Commands(&["pactl"]),
        Packages([&["pulseaudio-utils"], &["pulseaudio-utils"], &["libpulse"], &["pulseaudio-utils"]]),
    ),
    check(
        Degraded,
        "pw-link (PipeWire CLI)",
        "loopback link cleanup",
        Probe::Commands(&["pw-link"]),
        Packages([&["pipewire"], &["pipewire-bin"], &["pipewire"], &["pipewire-tools"]]),
    ),
    check(
        Blocking,
        "pw-loopback (PipeWire CLI)",
        "virtual Game/Chat/Media sinks",
        Probe::Commands(&["pw-loopback"]),
        Packages([&["pipewire"], &["pipewire-bin"], &["pipewire"], &["pipewire-tools"]]),
    ),
    check(
        Blocking,
        "WirePlumber",
        "PipeWire session/policy management + routing",
        Probe::Commands(&["wireplumber"]),
        Packages([&["wireplumber"]; 4]),
    ),
    check(
        Blocking,
        "pipewire-pulse running",
        "all audio control (pulsectl)",
        Probe::PipewirePulse,
        RestartPipewire,
    ),
    check(
        Blocking,
        "PipeWire >= 1.0",
        "virtual sinks + filter-chain modules",
        Probe::PipewireVersion,
        Packages([&["pipewire"]; 4]),
    ),
    check(
        Blocking,
        "wpctl (wireplumber)",
        "volume control + sink switching",
        Probe::Commands(&["wpctl"]),
        Packages([&["wireplumber"]; 4]),
    ),
    check(
        Degraded,
        "pw-dump (pipewire CLI)",
        "orphan stream detection in router",
        Probe::Commands(&["pw-dump"]),
        Packages([&["pipewire"], &["pipewire"], &["pipewire"], &["pipewire-tools"]]),
    ),
    check(
        Optional,
        "pw-record (pipewire CLI)",
        "automatic ducking (lower the others when Chat speaks)",
        Probe::Commands(&["pw-record"]),
        Packages([&["pipewire"], &["pipewire-bin"], &["pipewire"], &["pipewire-tools"]]),
    ),
    check(
        Optional,
        "pw-top (pipewire CLI)",
        "audio glitch (xrun) detection on the surround chain",
        Probe::Commands(&["pw-top"]),
        Packages([&["pipewire"], &["pipewire"], &["pipewire"], &["pipewire-tools"]]),
    ),
    check(
        Optional,
        "bluetoothctl (BlueZ CLI)",
        "reconnecting a Bluetooth channel output that dropped",
        Probe::Commands(&["bluetoothctl"]),
        Packages([&["bluez"], &["bluez"], &["bluez-utils"], &["bluez"]]),
    ),
    check(
        Degraded,
        "pw-metadata",
        "EQ profile metadata + default-sink switching",
        Probe::Commands(&["pw-metadata"]),
        Packages([&["pipewire"], &["pipewire"], &["pipewire"], &["pipewire-tools"]]),
    ),
    check(
        Degraded,
        "dbus-send",
        "bug-report dialog D-Bus diagnostic dump",
        Probe::Commands(&["dbus-send"]),
        Packages([&["dbus-tools"], &["dbus-bin"], &["dbus"], &["dbus-1-tools"]]),
    ),
    Check {
        scope: Scope::Host,
        ..check(
            Blocking,
            "pkexec (polkit)",
            "install missing system packages from the GUI",
            Probe::HostCommand("pkexec"),
            Packages([&["polkit"], &["policykit-1"], &["polkit"], &["pkexec"]]),
        )
    },
    Check {
        user_action: "Log into a graphical session (KDE / GNOME / sway / …) so /run/user/$UID/bus exists.",
        ..check(Blocking, "D-Bus session bus", "all GUI ↔ daemon comms", Probe::SessionBus, Nothing)
    },
    check(
        Degraded,
        "HRIR downloader (curl or wget)",
        "re-downloading the HRIR file via asm-setup",
        Probe::AnyCommand(&["curl", "wget"]),
        Packages([&["curl"]; 4]),
    ),
    check(
        Degraded,
        "pgrep (procps)",
        "detecting running asm-daemon processes in asm-setup",
        Probe::Commands(&["pgrep"]),
        Packages([&["procps-ng"], &["procps"], &["procps-ng"], &["procps"]]),
    ),
    Check {
        user_action: "After install, run `gh auth login` once.",
        ..check(
            Optional,
            "gh CLI (authenticated)",
            "one-click bug-report auto-submit",
            Probe::GhLogin,
            Packages([&["gh"], &["gh"], &["github-cli"], &["gh"]]),
        )
    },
];

/// What only Clips needs.
pub static CLIP_CHECKS: [Check; 9] = [
    check(
        Blocking,
        "GStreamer: screen capture (pipewiresrc)",
        "clip capture",
        Probe::GstElements(&["pipewiresrc"]),
        Packages([&["pipewire-gstreamer"], &["gstreamer1.0-pipewire"], &["gst-plugin-pipewire"], &["gstreamer-plugin-pipewire"]]),
    ),
    check(
        Blocking,
        "GStreamer: encoding and muxing",
        "clip capture",
        Probe::GstEncoding,
        Packages([
            &[
                "gstreamer1-plugins-base",
                "gstreamer1-plugins-good",
                "gstreamer1-plugins-bad-free",
                "gstreamer1-plugins-ugly-free",
                "gstreamer1-plugin-openh264",
            ],
            &[
                "gstreamer1.0-plugins-base",
                "gstreamer1.0-plugins-good",
                "gstreamer1.0-plugins-bad",
                "gstreamer1.0-plugins-ugly",
            ],
            &["gst-plugins-base", "gst-plugins-good", "gst-plugins-bad-libs", "gst-plugins-ugly"],
            &[
                "gstreamer-utils",
                "gstreamer-plugins-base",
                "gstreamer-plugins-good",
                "gstreamer-plugins-bad",
                "libopenh264-8",
            ],
        ]),
    ),
    check(
        Optional,
        "xrandr",
        "clip capture on X11 (picks the monitor to record)",
        Probe::Commands(&["xrandr"]),
        Packages([&["xrandr"], &["x11-xserver-utils"], &["xorg-xrandr"], &["xrandr"]]),
    ),
    check(
        Optional,
        "xdotool",
        "clip capture on X11 (records the monitor you are looking at)",
        Probe::Commands(&["xdotool"]),
        Packages([&["xdotool"]; 4]),
    ),
    check(
        Optional,
        "gst-inspect-1.0",
        "bug reports (lists the GStreamer elements present)",
        Probe::Commands(&["gst-inspect-1.0"]),
        Packages([&["gstreamer1"], &["gstreamer1.0-tools"], &["gstreamer"], &["gstreamer-utils"]]),
    ),
    check(
        Degraded,
        "ffmpeg / ffprobe",
        "clip thumbnails, track levels and export",
        Probe::Commands(&["ffmpeg", "ffprobe"]),
        Packages([&["ffmpeg-free"], &["ffmpeg"], &["ffmpeg"], &["ffmpeg"]]),
    ),
    check(
        Optional,
        "gio (glib2)",
        "deleting clips to the trash rather than permanently",
        Probe::Commands(&["gio"]),
        Packages([&["glib2"], &["libglib2.0-bin"], &["glib2"], &["glib2-tools"]]),
    ),
    check(
        Optional,
        "xdg-open (xdg-utils)",
        "opening a clip or its folder in another app",
        Probe::Commands(&["xdg-open"]),
        Packages([&["xdg-utils"]; 4]),
    ),
    check(
        Optional,
        "canberra-gtk-play",
        "the themed shutter sound when a clip is saved",
        Probe::Commands(&["canberra-gtk-play"]),
        Packages([&["libcanberra-gtk3"], &["libcanberra-gtk3-module"], &["libcanberra"], &["canberra-gtk-play"]]),
    ),
];
