//! What asm-setup does for the user who runs it: the PipeWire files, the
//! device profile overrides, the default HRIR, the desktop entry and the udev
//! rules (both through asm-cli), and the services with their autostart.

mod dinit;
mod hrir;
mod systemd;

use asm_autostart::{Autostart, Desktop, Lookup};
use asm_base::{Clock, Cmd, ExecRunner, RealClock, RunError, Runner, Value, pyfmt};
use asm_svc::{Controller, Init, Which};
use asm_udevcheck::{Status, Subsystem};
use std::collections::BTreeSet;
use std::io::{self, Write};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::Arc;
use std::time::{Duration, Instant};

const SHARE_DIR: &str = "/usr/share/arctis-sound-manager";
const ETC_RULES: &str = asm_udevcheck::RULES_PATHS[0];

/// Runs a command that talks to the user itself (progress, a password);
/// returns its exit code. The seconds are a time limit.
type Foreground = Box<dyn Fn(&[&str], Option<f64>) -> std::result::Result<i32, RunError>>;

/// The system that is set up.
pub struct System {
    home: PathBuf,
    /// $XDG_CONFIG_HOME or ~/.config.
    config: PathBuf,
    /// Put before every absolute path outside `home`; paths are printed and
    /// written without it.
    root: PathBuf,
    packaged_devices: PathBuf,
    hrir_assets: PathBuf,
    is_root: bool,
    which: Which,
    lookup: Lookup,
    /// Fixes the init system instead of detecting it.
    init: Option<Init>,
    runner: Arc<dyn Runner>,
    foreground: Foreground,
    clock: Arc<dyn Clock>,
    /// The asm-cli to use when it is not on PATH.
    own_cli: PathBuf,
    udev_status: Box<dyn Fn() -> Status>,
    expected_pids: Box<dyn Fn() -> BTreeSet<i64>>,
}

/// Why the setup ended early, or with something left to repair.
#[derive(Debug)]
pub enum Failure {
    IsRoot,
    /// There are damaged device profiles; everything else was done.
    BadProfiles,
    Io(PathBuf, io::Error),
}

impl Failure {
    pub fn exit_code(&self) -> u8 {
        if matches!(self, Failure::IsRoot) { 2 } else { 1 }
    }
}

impl std::fmt::Display for Failure {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Failure::IsRoot => f.write_str(
                "asm-setup: refusing to run as root — this script configures the\n\
                 current user's PipeWire / systemd / $HOME, not the system as a\n\
                 whole. Re-run as the regular user that will use the headset:\n  asm-setup\n\
                 (or, from the package post-install hook, su -l $REAL_USER -c 'asm-setup').",
            ),
            // Said on the way.
            Failure::BadProfiles => Ok(()),
            Failure::Io(path, e) => write!(f, "asm-setup: {}: {e}", path.display()),
        }
    }
}

type Result<T = ()> = std::result::Result<T, Failure>;

/// Names the file an error is about.
trait At<T> {
    fn at(self, path: &Path) -> Result<T>;
}
impl<T> At<T> for io::Result<T> {
    fn at(self, path: &Path) -> Result<T> {
        self.map_err(|e| Failure::Io(path.into(), e))
    }
}

fn foreground(argv: &[&str], timeout: Option<f64>) -> std::result::Result<i32, RunError> {
    let (program, args) = argv.split_first().ok_or_else(|| RunError::Other("empty argv".into()))?;
    let other = |e: io::Error| RunError::Other(format!("{program}: {e}"));
    let child = Command::new(program).args(args).stdin(Stdio::inherit()).spawn();
    let mut child = child.map_err(|e| match e.kind() {
        io::ErrorKind::NotFound => RunError::NotFound(program.to_string()),
        _ => other(e),
    })?;
    let Some(limit) = timeout.map(Duration::from_secs_f64) else {
        return Ok(child.wait().map_err(other)?.code().unwrap_or(-1));
    };
    let start = Instant::now();
    loop {
        if let Some(status) = child.try_wait().map_err(other)? {
            return Ok(status.code().unwrap_or(-1));
        }
        if start.elapsed() >= limit {
            let _ = child.kill();
            let _ = child.wait();
            return Err(RunError::Timeout(program.to_string()));
        }
        std::thread::sleep(Duration::from_millis(50));
    }
}

impl System {
    pub fn real() -> Self {
        let home = asm_base::assets::home();
        let lookup: Lookup = Arc::new(|k| std::env::var(k).ok());
        let config = lookup("XDG_CONFIG_HOME").filter(|c| !c.is_empty());
        System {
            config: config.map_or_else(|| home.join(".config"), PathBuf::from),
            root: "/".into(),
            packaged_devices: asm_base::assets::devices(),
            hrir_assets: asm_base::assets::dir("ASM_HRIR_DIR", "hrir_assets"),
            // SAFETY: geteuid has no preconditions and cannot fail.
            is_root: unsafe { libc::geteuid() } == 0,
            which: asm_svc::system_which(),
            lookup,
            init: None,
            runner: Arc::new(ExecRunner),
            foreground: Box::new(foreground),
            clock: Arc::new(RealClock),
            own_cli: std::env::current_exe().unwrap_or_default().with_file_name("asm-cli"),
            udev_status: Box::new(asm_udevcheck::status),
            expected_pids: Box::new(asm_udevcheck::expected_pids),
            home,
        }
    }

    /// Sets everything up, telling the user on `out`.
    pub fn set_up(&self, out: &mut dyn Write) -> Result {
        if self.is_root {
            return Err(Failure::IsRoot);
        }
        let which = self.which.clone();
        let dirs: Vec<_> =
            asm_svc::dinit_dirs(&self.home.join(".config")).iter().map(|d| self.at(d)).collect();
        let mut services = Controller::with(self.runner.clone(), self.clock.clone(), which.clone())
            .with_dinit_dirs(dirs.clone());
        if let Some(init) = self.init {
            services = services.with_init(init);
        }
        let services = Arc::new(services);
        let desktop = Desktop { home: self.home.clone(), which, lookup: self.lookup.clone() };
        let autostart =
            Autostart::with(desktop.clone(), services.clone(), self.runner.clone(), dirs);
        Setup { sys: self, out, services, desktop, autostart, pipewire_changed: false }.run()
    }

    /// Where a path really is.
    fn at(&self, path: &Path) -> PathBuf {
        if path.starts_with(&self.home) {
            return path.into();
        }
        path.strip_prefix("/").map_or_else(|_| path.into(), |p| self.root.join(p))
    }

    fn exists(&self, path: &Path) -> bool {
        self.at(path).exists()
    }

    fn read(&self, path: &Path) -> io::Result<String> {
        Ok(String::from_utf8_lossy(&std::fs::read(self.at(path))?).into_owned())
    }

    /// The program's path, or where a package puts it.
    fn program(&self, name: &str) -> String {
        (self.which)(name).unwrap_or_else(|| format!("/usr/bin/{name}"))
    }
}

/// The names in a directory with the given ending, sorted.
fn names(dir: &Path, ending: &str) -> Vec<String> {
    let entries = std::fs::read_dir(dir).into_iter().flatten().flatten();
    let names = entries.map(|e| e.file_name().to_string_lossy().into_owned());
    let mut names: Vec<_> = names.filter(|n| n.ends_with(ending)).collect();
    names.sort();
    names
}

/// Whether the daemon would find a device in the file.
fn is_valid_profile(path: &Path) -> bool {
    let yaml = std::fs::read_to_string(path).ok().and_then(|t| asm_yaml::load(&t).ok());
    yaml.as_ref().and_then(Value::as_dict).is_some_and(|d| d.contains_key("device"))
}

/// One run of the setup.
struct Setup<'a> {
    sys: &'a System,
    out: &'a mut dyn Write,
    services: Arc<Controller>,
    desktop: Desktop,
    autostart: Autostart,
    /// A file PipeWire itself reads at its start was added or removed.
    pipewire_changed: bool,
}

impl Setup<'_> {
    /// Tells the user something. The setup goes on when nobody listens.
    fn say(&mut self, text: impl std::fmt::Display) {
        let _ = writeln!(self.out, "{text}");
    }

    fn write(&self, path: &Path, text: &str) -> io::Result<()> {
        if let Some(dir) = path.parent() {
            std::fs::create_dir_all(dir)?;
        }
        std::fs::write(path, text)
    }

    /// Runs asm-cli with the user looking on; true when it succeeded.
    fn cli(&mut self, args: &[&str]) -> bool {
        let own = || self.sys.own_cli.to_string_lossy().into_owned();
        let program = (self.sys.which)("asm-cli").unwrap_or_else(own);
        match (self.sys.foreground)(&[&[program.as_str()], args].concat(), None) {
            Ok(code) => code == 0,
            Err(e) => {
                self.say(format_args!("  [!] {e}"));
                false
            }
        }
    }

    fn run(mut self) -> Result {
        self.deploy_pipewire_files()?;
        self.reconcile_devices();
        self.install_hrir()?;

        self.say("\n==> Writing desktop entry and service file...");
        if self.cli(&["desktop", "write"]) {
            self.say("  [ok] desktop entry and service file written");
        } else {
            self.say("  [!] desktop write failed — run manually: asm-cli desktop write");
        }

        self.say("\n==> Installing udev rules...");
        let done = self.sys.home.join(".config/arctis_manager/.setup_done");
        self.write(&done, "").at(&done)?;
        self.udev_rules();
        self.remove_stale_gui_unit();

        self.say("\n==> Enabling services...");
        if self.services.init() == Init::Dinit {
            self.set_up_dinit()?;
        } else {
            self.set_up_systemd()?;
        }
        self.check_profiles()?;
        let report = self.sys.home.join(".config/arctis_manager/crash_report.json");
        let _ = std::fs::remove_file(report);
        self.say("\n==> Setup complete!");
        Ok(())
    }

    fn deploy_pipewire_files(&mut self) -> Result {
        const LEGACY_SINKS: &str = "10-arctis-virtual-sinks.conf";
        const SURROUND: &str = "sink-virtual-surround-7.1-hesuvi.conf";
        let source = self.sys.at(&Path::new(SHARE_DIR).join("pipewire"));
        if !source.is_dir() {
            self.say("  [info] No PipeWire configs found in /usr/share — using install.sh layout");
            return Ok(());
        }
        let pipewire = self.sys.home.join(".config/pipewire/pipewire.conf.d");
        let filter_chain = self.sys.home.join(".config/pipewire/filter-chain.conf.d");
        for dir in [&pipewire, &filter_chain] {
            std::fs::create_dir_all(dir).at(dir)?;
        }
        for name in names(&source, ".conf") {
            if name == LEGACY_SINKS {
                self.say(format_args!("  [skip] {name} — loopbacks are now dynamic (managed by daemon)"));
                self.pipewire_changed |= pipewire.join(&name).exists();
                self.remove(
                    &pipewire.join(name), "Removed legacy static loopback config from pipewire.conf.d",
                )?;
                continue;
            }
            let ours = name.contains("hesuvi") || name.contains("surround");
            self.pipewire_changed |= !ours && !pipewire.join(&name).exists();
            let target = if ours { &filter_chain } else { &pipewire }.join(&name);
            if target.exists() {
                self.say(format_args!("  [skip] {} already exists", target.display()));
                continue;
            }
            let from = source.join(&name);
            let bytes = std::fs::read(&from).at(&from)?;
            let text = String::from_utf8_lossy(&bytes);
            if text.contains("${HRIR_DIR}") {
                let hrir_dir = self.sys.home.join(".local/share/pipewire/hrir_hesuvi");
                let text = text.replace("${HRIR_DIR}", &hrir_dir.to_string_lossy());
                self.write(&target, &text.replace("\r\n", "\n").replace('\r', "\n")).at(&target)?;
            } else {
                std::fs::copy(&from, &target).at(&target)?;
            }
            self.say(format_args!("  [ok] {name} → {}", target.display()));
        }
        self.pipewire_changed |= pipewire.join(SURROUND).exists();
        self.remove(&pipewire.join(SURROUND), "Removed stale surround config from pipewire.conf.d")
    }

    fn remove(&mut self, path: &Path, done: &str) -> Result {
        if path.exists() {
            std::fs::remove_file(path).at(path)?;
            self.say(format_args!("  [ok] {done}"));
        }
        Ok(())
    }

    /// Clears copies of the packaged profiles out of the user's directory.
    fn reconcile_devices(&mut self) {
        let dir = self.sys.config.join("arctis_manager/devices");
        let report = asm_devoverride::reconcile(&dir, &self.sys.packaged_devices);
        for name in &report.removed {
            self.say(format_args!("  [ok] removed redundant profile copy {name} (ASM uses its own)"));
        }
        let disabled = asm_devoverride::disabled_dir(&dir);
        for name in &report.disabled {
            self.say(format_args!(
                "  [!] {name} shadowed the packaged profile and was not receiving updates — moved to {}/",
                disabled.display()
            ));
        }
        for name in &report.kept {
            self.say(format_args!("  [ok] keeping your own profile {name}"));
        }
        if report.removed.is_empty() && report.disabled.is_empty() && report.kept.is_empty() {
            self.say("  [ok] device profiles read from the package");
        }
    }

    fn udev_rules(&mut self) {
        const MANUAL: &str = "run manually: asm-cli udev write-rules --force --reload";
        if (self.sys.udev_status)() != Status::Ok {
            if self.cli(&asm_udevcheck::WRITE_ARGS) {
                self.say("  [ok] udev rules installed (reload+trigger included)");
            } else {
                self.say(format_args!("  [!] udev rules failed — {MANUAL}"));
            }
            return;
        }
        self.say("  [ok] udev rules already valid — skipping write (installed by package)");
        // A file of an earlier version in /etc hides the package's.
        let Ok(rules) = self.sys.read(Path::new(ETC_RULES)) else { return };
        let covered = asm_udevcheck::pids_in_rules(&rules, Subsystem::Usb);
        let missing: Vec<_> =
            (self.sys.expected_pids)().difference(&covered).map(|p| format!("0x{p:04x}")).collect();
        if missing.is_empty() {
            return;
        }
        self.say(format_args!(
            "  [!] Stale /etc udev rules found (missing {}) — updating in-place...", missing.join(", ")
        ));
        if self.cli(&asm_udevcheck::WRITE_ARGS) {
            self.say("  [ok] /etc rules updated and reloaded");
        } else {
            self.say(format_args!("  [!] could not update /etc rules — {MANUAL}"));
        }
    }

    fn check_profiles(&mut self) -> Result {
        let dir = self.sys.config.join("arctis_manager/devices");
        let mut bad = names(&dir, ".yaml");
        bad.retain(|n| !is_valid_profile(&dir.join(n)));
        if bad.is_empty() {
            return Ok(());
        }
        self.say(format_args!(
            "  [!] Invalid device YAMLs in {}: {} — daemon will skip them.", dir.display(), pyfmt::repr_strs(&bad)
        ));
        self.say("\n==> Setup complete with warnings (see above).");
        Err(Failure::BadProfiles)
    }

    /// Runs `systemctl --user` and says how it went.
    fn systemctl(&mut self, args: &[&str]) {
        let label = args.join(" ");
        if (self.sys.which)("systemctl").is_none() {
            self.say(format_args!("  [skip] systemctl not found (non-systemd init) — skipping: {label}"));
            return;
        }
        let error = match self.sys.runner.run(&Cmd::new(&[&["systemctl", "--user"], args].concat())) {
            Ok(out) if out.ok() => return self.say(format_args!("  [ok] systemctl --user {label}")),
            Ok(out) => out.err().trim().to_string(),
            Err(e) => e.to_string(),
        };
        self.say(format_args!("  [!] systemctl --user {label} failed: {error}"));
    }
}

#[cfg(test)]
mod tests;
