//! What Clips needs from the machine, the package commands that provide it,
//! and running them.

use crate::{find, general_get, general_set};
use asm_base::{Cmd, Runner, pyfmt};
use std::collections::BTreeSet;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Severity {
    Blocking,
    Degraded,
    Optional,
}

impl Severity {
    pub fn as_str(self) -> &'static str {
        match self {
            Severity::Blocking => "blocking",
            Severity::Degraded => "degraded",
            Severity::Optional => "optional",
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum PackageManager {
    Dnf,
    Apt,
    Pacman,
    Zypper,
}

use PackageManager::*;

const DISTROS: [(PackageManager, &[&str]); 4] = [
    (Dnf, &["fedora", "nobara", "rhel", "centos", "rocky", "almalinux"]),
    (Apt, &["debian", "ubuntu", "linuxmint", "pop", "elementary", "neon"]),
    (Pacman, &["arch", "cachyos", "endeavouros", "manjaro", "garuda", "artix"]),
    (Zypper, &["opensuse", "opensuse-tumbleweed", "opensuse-slowroll", "opensuse-leap", "suse", "sles"]),
];

fn os_release() -> String {
    std::fs::read_to_string("/etc/os-release").unwrap_or_default()
}

fn rolling_suse(os_release: &str) -> bool {
    let id = os_release.lines().find_map(|l| l.trim().strip_prefix("ID=")).unwrap_or("");
    matches!(id.trim_matches(['"', '\'']), "opensuse-tumbleweed" | "opensuse-slowroll")
}

impl PackageManager {
    fn of(distro: &str) -> Option<Self> {
        DISTROS.iter().find(|(_, l)| l.contains(&distro)).map(|(m, _)| *m)
    }

    /// This machine's, from `/etc/os-release`.
    pub fn detect() -> Option<Self> {
        Self::from_os_release(&os_release())
    }

    fn from_os_release(text: &str) -> Option<Self> {
        let field = |key: &str| {
            let mut values = pyfmt::splitlines(text)
                .into_iter()
                .filter_map(|l| l.split_once('='))
                .filter(|(k, _)| pyfmt::strip(k) == key)
                .map(|(_, v)| pyfmt::strip(v).trim_matches('"').trim_matches('\'').to_lowercase());
            values.next_back().unwrap_or_default()
        };
        Self::of(&field("ID")).or_else(|| field("ID_LIKE").split_whitespace().find_map(Self::of))
    }

    fn verb(self, remove: bool) -> &'static [&'static str] {
        match (self, remove) {
            (Dnf, false) => &["dnf", "install", "-y"],
            (Dnf, true) => &["dnf", "remove", "-y"],
            (Apt, false) => &["apt-get", "install", "-y"],
            (Apt, true) => &["apt-get", "remove", "-y"],
            (Pacman, false) => &["pacman", "-S", "--noconfirm"],
            (Pacman, true) => &["pacman", "-Rs", "--noconfirm"],
            (Zypper, false) => &["zypper", "install", "-y"],
            // zypper would take along whatever depends on the package.
            (Zypper, true) => &["rpm", "-e", "-v"],
        }
    }

    /// The command that brings the whole system up to date.
    pub fn upgrade_command(self) -> &'static str {
        match self {
            Pacman => "sudo pacman -Syu",
            Apt => "sudo apt update && sudo apt full-upgrade",
            Dnf => "sudo dnf upgrade",
            // Tumbleweed and Slowroll are upgraded as a whole; Leap is not.
            Zypper if rolling_suse(&os_release()) => "sudo zypper dup",
            Zypper => "sudo zypper update",
        }
    }
}

/// How a dependency is recognised.
#[derive(Clone, Copy, Debug)]
enum Detect {
    Programs(&'static [&'static str]),
    Elements(&'static [&'static str]),
    /// These elements and any H.264 encoder.
    Encoding(&'static [&'static str]),
}

/// Package names for dnf, apt, pacman and zypper.
type Packages = [&'static [&'static str]; 4];

/// One Clips dependency.
#[derive(Clone, Copy, Debug)]
pub struct DepCheck {
    pub name: &'static str,
    pub severity: Severity,
    pub feature: &'static str,
    detect: Detect,
    install: Packages,
    /// None: shared with too much else to offer removing it.
    remove: Option<Packages>,
}

fn command(packages: &Packages, manager: PackageManager, remove: bool) -> Vec<String> {
    let names = packages[manager as usize];
    manager.verb(remove).iter().chain(names).map(|s| s.to_string()).collect()
}

impl DepCheck {
    /// The command installing it; None on an unknown distribution.
    pub fn install_command(&self) -> Option<Vec<String>> {
        Some(command(&self.install, PackageManager::detect()?, false))
    }

    fn present(&self, run: &dyn Runner) -> bool {
        match self.detect {
            Detect::Programs(l) => l.iter().all(|p| run.look_path(p)),
            Detect::Elements(l) => l.iter().all(|e| gst_element_available(run, e)),
            Detect::Encoding(l) => {
                l.iter().all(|e| gst_element_available(run, e))
                    && H264_ENCODERS.iter().any(|e| {
                        gst_element_available(run, e) && (*e != "openh264enc" || asm_sysdeps::openh264_encodes())
                    })
            }
        }
    }
}

const H264_ENCODERS: [&str; 7] = [
    "x264enc", "openh264enc", "nvh264enc", "vah264enc", "vah264lpenc", "vaapih264enc",
    "rkmpph264enc",
];

/// Asks gst-inspect-1.0, which sees plugins installed since we started.
fn gst_element_available(run: &dyn Runner, element: &str) -> bool {
    find(run, "gst-inspect-1.0")
        .is_some_and(|bin| run.run(&Cmd::new(&[bin.as_str(), element]).timeout(10.0)).is_ok_and(|r| r.ok()))
}

/// Everything Clips uses.
pub const CLIP_DEP_CHECKS: [DepCheck; 9] = [
    DepCheck {
        name: "GStreamer: screen capture (pipewiresrc)",
        severity: Severity::Blocking,
        feature: "clip capture",
        detect: Detect::Elements(&["pipewiresrc"]),
        install: [
            &["pipewire-gstreamer"], &["gstreamer1.0-pipewire"], &["gst-plugin-pipewire"],
            &["gstreamer-plugin-pipewire"],
        ],
        remove: Some([
            &["pipewire-gstreamer"], &["gstreamer1.0-pipewire"], &["gst-plugin-pipewire"],
            &["gstreamer-plugin-pipewire"],
        ]),
    },
    DepCheck {
        name: "GStreamer: encoding and muxing",
        severity: Severity::Blocking,
        feature: "clip capture",
        detect: Detect::Encoding(&["appsrc", "opusenc", "pulsesrc", "matroskamux", "h264parse"]),
        install: [
            &[
                "gstreamer1-plugins-base", "gstreamer1-plugins-good", "gstreamer1-plugins-bad-free",
                "gstreamer1-plugins-ugly-free", "gstreamer1-plugin-openh264",
            ],
            &[
                "gstreamer1.0-plugins-base", "gstreamer1.0-plugins-good", "gstreamer1.0-plugins-bad",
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
        ],
        remove: Some([
            &["gstreamer1-plugins-ugly-free", "gstreamer1-plugin-openh264"],
            &["gstreamer1.0-plugins-ugly"],
            &["gst-plugins-ugly"],
            &[], // codecs that come with the system
        ]),
    },
    DepCheck {
        name: "xrandr",
        severity: Severity::Optional,
        feature: "clip capture on X11 (picks the monitor to record)",
        detect: Detect::Programs(&["xrandr"]),
        install: [&["xrandr"], &["x11-xserver-utils"], &["xorg-xrandr"], &["xrandr"]],
        remove: None,
    },
    DepCheck {
        name: "xdotool",
        severity: Severity::Optional,
        feature: "clip capture on X11 (records the monitor you are looking at)",
        detect: Detect::Programs(&["xdotool"]),
        install: [&["xdotool"]; 4],
        remove: None,
    },
    DepCheck {
        name: "gst-inspect-1.0",
        severity: Severity::Optional,
        feature: "bug reports (lists the GStreamer elements present)",
        detect: Detect::Programs(&["gst-inspect-1.0"]),
        install: [&["gstreamer1"], &["gstreamer1.0-tools"], &["gstreamer"], &["gstreamer-utils"]],
        remove: None,
    },
    DepCheck {
        name: "ffmpeg / ffprobe",
        severity: Severity::Degraded,
        feature: "clip thumbnails, track levels and export",
        detect: Detect::Programs(&["ffmpeg", "ffprobe"]),
        install: [&["ffmpeg-free"], &["ffmpeg"], &["ffmpeg"], &["ffmpeg"]],
        remove: Some([&["ffmpeg-free"], &["ffmpeg"], &["ffmpeg"], &["ffmpeg"]]),
    },
    DepCheck {
        name: "gio (glib2)",
        severity: Severity::Optional,
        feature: "deleting clips to the trash rather than permanently",
        detect: Detect::Programs(&["gio"]),
        install: [&["glib2"], &["libglib2.0-bin"], &["glib2"], &["glib2-tools"]],
        remove: None,
    },
    DepCheck {
        name: "xdg-open (xdg-utils)",
        severity: Severity::Optional,
        feature: "opening a clip or its folder in another app",
        detect: Detect::Programs(&["xdg-open"]),
        install: [&["xdg-utils"]; 4],
        remove: None,
    },
    DepCheck {
        name: "canberra-gtk-play",
        severity: Severity::Optional,
        feature: "the themed shutter sound when a clip is saved",
        detect: Detect::Programs(&["canberra-gtk-play"]),
        install: [&["libcanberra-gtk3"], &["libcanberra-gtk3-module"], &["libcanberra"], &["canberra-gtk-play"]],
        remove: None,
    },
];

/// Every check, and whether this machine passes it.
pub fn probe(run: &dyn Runner) -> Vec<(DepCheck, bool)> {
    CLIP_DEP_CHECKS.iter().map(|c| (*c, c.present(run))).collect()
}

/// The dependencies this machine does not have.
pub fn missing_checks(run: &dyn Runner) -> Vec<DepCheck> {
    probe(run).into_iter().filter(|(_, ok)| !ok).map(|(c, _)| c).collect()
}

/// The names of the dependencies this machine has.
pub fn present_names(run: &dyn Runner) -> Vec<&'static str> {
    probe(run).into_iter().filter(|(_, ok)| *ok).map(|(c, _)| c.name).collect()
}

/// Whether everything capturing cannot do without is there.
pub fn runtime_ready(run: &dyn Runner) -> bool {
    CLIP_DEP_CHECKS.iter().filter(|c| c.severity == Severity::Blocking).all(|c| c.present(run))
}

/// Clips is switched on and can run.
pub fn clips_active(run: &dyn Runner) -> bool {
    general_get("clips_enabled").truthy() && runtime_ready(run)
}

pub fn set_enabled(on: bool) {
    if let Err(e) = general_set("clips_enabled", on.into()) {
        log::warn!("could not persist clips_enabled={}: {e}", pyfmt::bool_str(on));
    }
}

/// The package-manager command for each of `checks`.
pub fn install_argvs(checks: &[DepCheck]) -> Vec<Vec<String>> {
    checks.iter().filter_map(DepCheck::install_command).collect()
}

/// The removal commands for what Clips installs, and their packages, sorted.
pub fn remove_argvs() -> (Vec<Vec<String>>, Vec<String>) {
    let Some(manager) = PackageManager::detect() else { return Default::default() };
    let argvs: Vec<_> = CLIP_DEP_CHECKS
        .iter()
        .filter_map(|c| c.remove.as_ref())
        .filter(|p| !p[manager as usize].is_empty())
        .map(|p| command(p, manager, true))
        .collect();
    let packages: BTreeSet<_> = argvs.iter().flat_map(|a| packages_in(a)).collect();
    (argvs, packages.into_iter().collect())
}

/// Asks the package manager what removing each package would do: what can go,
/// and what cannot with the packages holding it.
pub fn removal_preview(
    run: &dyn Runner, packages: &[String],
) -> (Vec<String>, Vec<(String, Vec<String>)>) {
    preview(run, PackageManager::detect(), packages)
}

fn preview(
    run: &dyn Runner, manager: Option<PackageManager>, packages: &[String],
) -> (Vec<String>, Vec<(String, Vec<String>)>) {
    let (mut removable, mut blocked) = (Vec::new(), Vec::new());
    let base: &[&str] = match manager {
        Some(Pacman) => &["pacman", "-Rsp"],
        Some(Apt) => &["apt-get", "-s", "remove"],
        _ => return (removable, blocked),
    };
    for pkg in packages {
        let r = match run.run(&Cmd::new(&[base, &[pkg.as_str()]].concat()).timeout(30.0)) {
            Ok(r) => r,
            Err(e) => {
                log::debug!("could not preview removing {pkg}: {e}");
                continue;
            }
        };
        if r.ok() {
            removable.push(pkg.clone());
            continue;
        }
        let output = format!("{}\n{}", r.out(), r.err());
        if output.contains("target not found") || output.to_lowercase().contains("unable to locate") {
            continue; // not installed
        }
        let mut holders: Vec<String> = Vec::new();
        for line in pyfmt::splitlines(&output) {
            let holder = line.split_once("required by").map_or("", |(_, h)| pyfmt::strip(h));
            if !holder.is_empty() && !holders.iter().any(|h| h == holder) {
                holders.push(holder.into());
            }
        }
        blocked.push((pkg.clone(), holders));
    }
    (removable, blocked)
}

/// A package command's packages: without manager, subcommand and flags.
pub fn packages_in(argv: &[String]) -> Vec<String> {
    argv.iter().skip(2).filter(|a| !a.starts_with('-')).cloned().collect()
}

/// One copy-pasteable command doing what `argvs` do.
pub fn manual_command(argvs: &[Vec<String>]) -> Option<String> {
    let base = argvs.first()?.iter().take(2).cloned();
    let mut words: Vec<String> = std::iter::once("sudo".into()).chain(base).collect();
    let mut packages: Vec<String> = Vec::new();
    for p in argvs.iter().flat_map(|a| packages_in(a)) {
        if !packages.contains(&p) {
            packages.push(p);
        }
    }
    if packages.is_empty() {
        return None;
    }
    words.append(&mut packages);
    Some(words.join(" "))
}

/// Whether a failed install was a partial upgrade.
pub fn looks_like_dependency_conflict(output: &str) -> bool {
    const MARKERS: [&str; 6] = [
        "could not satisfy dependencies", "breaks dependency", "unmet dependencies",
        "held broken packages", "nothing provides", "conflicting requests",
    ];
    let low = output.to_lowercase();
    MARKERS.iter().any(|m| low.contains(m))
}

/// The most specific line of a package manager's complaint.
pub fn last_line(output: &str) -> &str {
    let lines = pyfmt::splitlines(pyfmt::strip(output));
    lines.into_iter().rfind(|l| !pyfmt::strip(l).is_empty()).unwrap_or_default()
}

fn running_in_container() -> bool {
    ["FLATPAK_ID", "SNAP", "container", "DISTROBOX_ENTER_PATH", "CONTAINER_ID"]
        .iter()
        .any(|v| std::env::var_os(v).is_some_and(|v| !v.is_empty()))
        || std::path::Path::new("/.dockerenv").exists()
}

/// The elevated `sh -c` running `argvs` in turn, to the end if `keep_going`.
pub fn batch_argv(elevate: &[&str], argvs: &[Vec<String>], keep_going: bool) -> Vec<String> {
    let quote = |a: &String| if a.contains(' ') { format!("'{a}'") } else { a.clone() };
    let commands: Vec<String> =
        argvs.iter().map(|a| a.iter().map(quote).collect::<Vec<_>>().join(" ")).collect();
    let script = commands.join(if keep_going { "; " } else { " && " });
    elevate.iter().map(|s| s.to_string()).chain(["sh".into(), "-c".into(), script]).collect()
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum BatchError {
    /// There is no way to ask for administrator rights.
    NoPkexec,
    /// The commands failed, or the user refused; what was said about it.
    Failed(String),
}

/// Runs package commands as one elevated batch.
pub fn run_batch(
    run: &dyn Runner, argvs: &[Vec<String>], keep_going: bool,
) -> Result<(), BatchError> {
    if argvs.is_empty() {
        return Ok(());
    }
    let elevate: &[&str] = if running_in_container() {
        &["sudo", "-n"]
    } else if run.look_path("pkexec") {
        &["pkexec"]
    } else {
        return Err(BatchError::NoPkexec);
    };
    let r = run.run(&Cmd::new(&batch_argv(elevate, argvs, keep_going)).timeout(900.0)).map_err(|e| {
        log::warn!("clip package command failed: {e}");
        BatchError::Failed(e.to_string())
    })?;
    // Going on past failures, only a refused authorisation is one.
    let failed = if keep_going { matches!(r.code, 126 | 127) } else { !r.ok() };
    if failed {
        let said = if r.stderr.is_empty() { r.out() } else { r.err() };
        return Err(BatchError::Failed(pyfmt::strip(&said).to_string()));
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use asm_base::{Output, RunError};

    #[test]
    fn distributions() {
        for (text, want) in [
            ("ID=cachyos\nID_LIKE=arch\n", Some(Pacman)),
            ("NAME=x\nID=\"tuxedo\"\nID_LIKE=\"ubuntu debian\"", Some(Apt)),
            ("# c\nID='Nobara'\n", Some(Dnf)),
            ("ID=\"opensuse-tumbleweed\"\nID_LIKE=\"opensuse suse\"", Some(Zypper)),
            ("ID=void", None),
            ("", None),
        ] {
            assert_eq!(PackageManager::from_os_release(text), want, "{text:?}");
        }
    }

    #[test]
    fn commands_per_manager() {
        let encoding = &CLIP_DEP_CHECKS[1];
        assert_eq!(command(&encoding.install, Pacman, false).join(" "),
            "pacman -S --noconfirm gst-plugins-base gst-plugins-good gst-plugins-bad-libs gst-plugins-ugly");
        assert_eq!(command(&encoding.remove.unwrap(), Dnf, true).join(" "),
            "dnf remove -y gstreamer1-plugins-ugly-free gstreamer1-plugin-openh264");
        assert_eq!(command(&CLIP_DEP_CHECKS[2].install, Apt, false).join(" "),
            "apt-get install -y x11-xserver-utils");
        assert_eq!(command(&CLIP_DEP_CHECKS[0].remove.unwrap(), Zypper, true).join(" "),
            "rpm -e -v gstreamer-plugin-pipewire");
        assert!(rolling_suse("ID=\"opensuse-tumbleweed\"") && !rolling_suse("ID=opensuse-leap"));
    }

    struct Fake;
    impl Runner for Fake {
        fn run(&self, cmd: &Cmd) -> Result<Output, RunError> {
            let err = match cmd.argv.last().map(String::as_str) {
                Some("free") => return Ok(Output::default()),
                Some("absent") => "error: target not found: absent",
                _ => "error: x\n:: removing held breaks dependency 'held' required by a\nb required by a\nc required by  d ",
            };
            Ok(Output { code: 1, stdout: Vec::new(), stderr: err.into() })
        }
    }

    #[test]
    fn previews_removal() {
        let packages = ["free", "absent", "held"].map(String::from);
        let (ok, blocked) = preview(&Fake, Some(Pacman), &packages);
        assert_eq!(ok, ["free"]);
        assert_eq!(blocked, [("held".to_string(), vec!["a".to_string(), "d".to_string()])]);
        assert_eq!(preview(&Fake, Some(Dnf), &packages), Default::default());
    }
}
