use crate::distro::{self, PackageManager};
use crate::{CHECKS, CLIP_CHECKS, Check, CheckResult};
use asm_base::{Cmd, ExecRunner, Output, pyfmt};
use asm_sonarrt::Plugins;
use asm_svc::Init;
use asm_updatecheck::{Fetch, http_get};
use std::path::PathBuf;
use std::sync::{Arc, OnceLock};

const HOST_TIMEOUT: f64 = 5.0;
const H264_ENCODERS: [&str; 7] = [
    "x264enc", "openh264enc", "nvh264enc", "vah264enc", "vah264lpenc", "vaapih264enc", "rkmpph264enc",
];

/// How to tell that a dependency is there.
pub(crate) enum Probe {
    /// All these commands.
    Commands(&'static [&'static str]),
    AnyCommand(&'static [&'static str]),
    /// On the host, also when ASM is in a container.
    HostCommand(&'static str),
    Ladspa(&'static [&'static str]),
    UdevRules,
    HostBridge,
    Hrir,
    FilterChain,
    PipewirePulse,
    PipewireVersion,
    SessionBus,
    GhLogin,
    GstElements(&'static [&'static str]),
    GstEncoding,
}

/// The machine that is checked.
pub struct System {
    /// Also holds the home, the commands and the environment looked at.
    pub plugins: Plugins,
    pub(crate) os_release: PathBuf,
    pub(crate) uid: u32,
    pub(crate) init: OnceLock<Init>,
    pub(crate) clips_enabled: fn() -> bool,
    pub(crate) udev_rules_valid: fn() -> bool,
    pub(crate) openh264_encodes: fn() -> bool,
    pub(crate) fetch: Fetch,
    /// Where musl's loader would be.
    pub(crate) lib_dirs: Vec<PathBuf>,
}

impl Default for System {
    fn default() -> Self {
        Self::new()
    }
}

impl System {
    pub fn new() -> Self {
        System {
            plugins: Plugins::new(asm_base::assets::home(), Arc::new(ExecRunner)),
            os_release: "/etc/os-release".into(),
            // SAFETY: getuid only returns a number.
            uid: unsafe { libc::getuid() },
            init: OnceLock::new(),
            clips_enabled: || asm_general::Settings::load(None).get_bool("clips_enabled"),
            udev_rules_valid: || asm_udevcheck::status() == asm_udevcheck::Status::Ok,
            openh264_encodes,
            fetch: Arc::new(http_get),
            lib_dirs: vec!["/lib".into(), "/usr/lib".into()],
        }
    }

    pub(crate) fn has(&self, command: &str) -> bool {
        (self.plugins.which)(command).is_some()
    }

    fn env(&self, name: &str) -> String {
        (self.plugins.lookup)(name).unwrap_or_default()
    }

    fn run(&self, argv: &[&str], timeout: f64) -> Option<Output> {
        self.plugins.runner.run(&Cmd::new(argv).timeout(timeout)).ok()
    }

    fn succeeds(&self, argv: &[&str], timeout: f64) -> bool {
        self.run(argv, timeout).is_some_and(|o| o.ok())
    }

    pub fn detect_distro(&self) -> String {
        let text = std::fs::read(&self.os_release).unwrap_or_default();
        distro::from_os_release(&String::from_utf8_lossy(&text))
    }

    fn init(&self) -> Init {
        *self.init.get_or_init(|| asm_svc::detect_init(&self.plugins.which))
    }

    /// The command that installs a dependency here, without `sudo`; None
    /// when there is none for this distribution.
    pub fn install_command_for(&self, check: &Check) -> Option<Vec<String>> {
        check.install.command(PackageManager::of(&self.detect_distro()), || self.init())
    }

    pub fn running_in_container(&self) -> bool {
        self.plugins.container_env().is_some()
    }

    /// Runs on the host, from inside a container that can reach it.
    fn run_on_host(&self, argv: &[&str]) -> Option<Output> {
        let mut full = self.plugins.host_exec().filter(|e| !e.is_empty())?;
        full.extend(argv.iter().map(|a| a.to_string()));
        self.plugins.runner.run(&Cmd::new(&full).timeout(HOST_TIMEOUT)).ok()
    }

    /// The host's distribution; None outside a container, and when the host
    /// cannot be asked.
    pub fn host_distro(&self) -> Option<String> {
        let out = self.run_on_host(&["cat", "/etc/os-release"]).filter(|o| o.ok())?;
        Some(distro::os_release_field(&out.out(), "ID")).filter(|id| !id.is_empty())
    }

    /// Whether packages cannot be installed on the host of this container.
    pub fn host_is_immutable(&self) -> bool {
        let probe = "test -e /run/ostree-booted || test ! -w /usr";
        self.run_on_host(&["sh", "-c", probe]).is_some_and(|o| o.ok())
    }

    /// Every check, and those of Clips when it is on.
    pub fn run_all_checks(&self) -> Vec<CheckResult> {
        let clips: &'static [Check] = if (self.clips_enabled)() { &CLIP_CHECKS } else { &[] };
        CHECKS.iter().chain(clips).map(|check| CheckResult { check, ok: self.passes(&check.probe) }).collect()
    }

    fn passes(&self, probe: &Probe) -> bool {
        match probe {
            Probe::Commands(names) => names.iter().all(|n| self.has(n)),
            Probe::AnyCommand(names) => names.iter().any(|n| self.has(n)),
            Probe::HostCommand(name) if self.running_in_container() => {
                let script = r#"command -v "$1" >/dev/null"#;
                self.run_on_host(&["sh", "-c", script, "sh", name]).is_some_and(|o| o.ok())
            }
            Probe::HostCommand(name) => self.has(name),
            Probe::Ladspa(names) => names.iter().all(|n| self.plugins.find_ladspa_plugin(n).is_some()),
            Probe::UdevRules => (self.udev_rules_valid)(),
            Probe::HostBridge => !self.running_in_container() || self.has("distrobox-host-exec"),
            Probe::Hrir => {
                let wav = self.plugins.home.join(".local/share/pipewire/hrir_hesuvi/hrir.wav");
                wav.metadata().is_ok_and(|m| m.is_file() && m.len() > 0)
            }
            Probe::FilterChain if self.init() == Init::Dinit => {
                self.plugins.home.join(".config/dinit.d/pipewire-filter-chain").exists()
            }
            Probe::FilterChain => {
                let argv = ["systemctl", "--user", "list-unit-files", "filter-chain.service", "--no-legend"];
                self.run(&argv, 3.0).is_some_and(|o| o.ok() && o.out().contains("filter-chain.service"))
            }
            Probe::PipewirePulse => self.succeeds(&["pactl", "info"], 2.0),
            Probe::PipewireVersion => {
                let out = self.run(&["pw-cli", "--version"], 2.0).filter(|o| o.ok());
                out.and_then(|o| pipewire_major(&o.out())).is_some_and(|major| major >= 1)
            }
            Probe::SessionBus => {
                !self.env("DBUS_SESSION_BUS_ADDRESS").is_empty()
                    || PathBuf::from(format!("/run/user/{}/bus", self.uid)).exists()
            }
            Probe::GhLogin => self.has("gh") && self.succeeds(&["gh", "auth", "status"], 3.0),
            Probe::GstElements(names) => names.iter().all(|n| self.has_gst_element(n)),
            Probe::GstEncoding => {
                let needed = ["appsrc", "opusenc", "pulsesrc", "matroskamux", "h264parse"];
                needed.iter().all(|n| self.has_gst_element(n))
                    && H264_ENCODERS
                        .iter()
                        .any(|n| self.has_gst_element(n) && (*n != "openh264enc" || (self.openh264_encodes)()))
            }
        }
    }

    fn has_gst_element(&self, name: &str) -> bool {
        let inspect = (self.plugins.which)("gst-inspect-1.0");
        inspect.is_some_and(|i| self.succeeds(&[&i, name], 10.0))
    }
}

/// False when libopenh264 is the empty stand-in that openSUSE and Fedora ship
/// for packages to link to: GStreamer lists its encoder, and it fails on the
/// first frame. A library that cannot be asked may be a good one.
pub fn openh264_encodes() -> bool {
    use std::ffi::{c_int, c_void};
    type Create = unsafe extern "C" fn(*mut *mut c_void) -> c_int;
    type Destroy = unsafe extern "C" fn(*mut c_void);
    for name in ["libopenh264.so.8", "libopenh264.so.7"] {
        // SAFETY: the two functions are declared as in codec_api.h, and the
        // encoder is only handed back to the library that made it.
        unsafe {
            let Ok(lib) = libloading::Library::new(name) else { continue };
            let Ok(create) = lib.get::<Create>(b"WelsCreateSVCEncoder\0") else { continue };
            let Ok(destroy) = lib.get::<Destroy>(b"WelsDestroySVCEncoder\0") else { continue };
            let mut encoder = std::ptr::null_mut();
            if create(&mut encoder) != 0 || encoder.is_null() {
                return false;
            }
            destroy(encoder);
            return true;
        }
    }
    true
}

/// The major version in "Compiled with libpipewire 1.2.7".
fn pipewire_major(text: &str) -> Option<i64> {
    pyfmt::splitlines(text).into_iter().filter(|l| l.contains("libpipewire")).find_map(|line| {
        let mut parts = line.split_whitespace().next_back()?.split('.');
        let (major, minor) = (parts.next()?, parts.next()?);
        pyfmt::int(minor).and_then(|_| pyfmt::int(major))
    })
}
