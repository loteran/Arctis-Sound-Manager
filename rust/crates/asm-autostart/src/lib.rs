//! "Start at login", whichever way the system does it: systemd user units,
//! dinit, XDG autostart entries, or a line in the Hyprland / Sway config; on
//! macOS LaunchAgents.

mod desktop;
mod files;
mod launchd;

pub use desktop::{Desktop, Lookup};

use asm_base::{Cmd, ExecRunner, Runner};
use asm_svc::{Controller, Init, Which};
use launchd::Agents;
use std::io;
use std::path::PathBuf;
use std::sync::Arc;

const DAEMON: &str = "arctis-manager";
const GUI: &str = "arctis-gui";
const GUI_SERVICE: &str = "app-ArctisManager.service";
/// What the tray's unit was called before 1.3.0.
const LEGACY_GUI_SERVICE: &str = "arctis-gui.service";

/// The systemd user unit of the tray.
pub fn gui_service_unit(asm_gui: &str) -> String {
    format!(
        "[Unit]\n\
         Description=Arctis Sound Manager — System Tray\n\
         After=graphical-session.target arctis-manager.service\n\
         Wants=arctis-manager.service\n\
         # Uninstalled (pipx, or a home the package could not clean): do not retry forever.\n\
         ConditionPathExists={asm_gui}\n\n\
         [Service]\n\
         Type=simple\n\
         ExecStart={asm_gui} --systray\n\
         Restart=on-failure\n\
         RestartSec=5\n\n\
         [Install]\n\
         WantedBy=graphical-session.target\n"
    )
}

/// The service manager. Services are named as [`asm_svc::resolve`] takes them.
trait Services: Send + Sync {
    fn init(&self) -> Init;
    /// Whether a systemd user instance answers.
    fn systemd_user_available(&self) -> bool;
    /// Whether dinit starts the service at login.
    fn dinit_enabled(&self, service: &str) -> bool;
    fn enable(&self, service: &str) -> bool;
    fn disable(&self, service: &str) -> bool;
    fn is_enabled(&self, service: &str) -> bool;
    fn daemon_reload(&self) -> bool;
}

struct System {
    controller: Arc<Controller>,
    runner: Arc<dyn Runner>,
    which: Which,
    dinit_dirs: Vec<PathBuf>,
}

impl Services for System {
    fn init(&self) -> Init {
        self.controller.init()
    }
    fn systemd_user_available(&self) -> bool {
        // Whatever it answers ("degraded" fails), it is there.
        let cmd = Cmd::new(&["systemctl", "--user", "is-system-running"]).timeout(2.0);
        (self.which)("systemctl").is_some() && self.runner.run(&cmd).is_ok()
    }
    fn dinit_enabled(&self, service: &str) -> bool {
        asm_svc::dinit_service_enabled(&self.dinit_dirs, service)
    }
    fn enable(&self, service: &str) -> bool {
        self.controller.enable(service, false)
    }
    fn disable(&self, service: &str) -> bool {
        self.controller.disable(service)
    }
    fn is_enabled(&self, service: &str) -> bool {
        self.controller.is_enabled(service)
    }
    fn daemon_reload(&self) -> bool {
        self.controller.daemon_reload()
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Backend {
    Systemd,
    Dinit,
    Xdg,
    Hyprland,
    Sway,
    Launchd,
}

impl Backend {
    const ALL: [Backend; 6] =
        [Backend::Systemd, Backend::Dinit, Backend::Xdg, Backend::Hyprland, Backend::Sway, Backend::Launchd];

    fn name(self) -> &'static str {
        match self {
            Backend::Systemd => "systemd",
            Backend::Dinit => "dinit",
            Backend::Xdg => "xdg",
            Backend::Hyprland => "hyprland",
            Backend::Sway => "sway",
            Backend::Launchd => "launchd",
        }
    }
}

pub struct Autostart {
    desktop: Desktop,
    services: Box<dyn Services>,
    packaged_units: PathBuf,
    /// On macOS, where nothing else starts anything.
    launchd: Option<Agents>,
}

impl Default for Autostart {
    fn default() -> Self {
        Self::new()
    }
}

impl Autostart {
    pub fn new() -> Self {
        let desktop = Desktop::system();
        let config = (desktop.lookup)("XDG_CONFIG_HOME").filter(|c| !c.is_empty());
        let config = config.map_or_else(|| desktop.home.join(".config"), PathBuf::from);
        let dirs = asm_svc::dinit_dirs(&config);
        let launchd = cfg!(target_os = "macos").then(|| Agents::new(&desktop.home));
        Autostart { launchd, ..Self::with(desktop, Arc::new(Controller::new()), Arc::new(ExecRunner), dirs) }
    }

    /// Over the given system; `dinit_dirs` is where dinit's services are.
    pub fn with(
        desktop: Desktop, controller: Arc<Controller>, runner: Arc<dyn Runner>, dinit_dirs: Vec<PathBuf>,
    ) -> Self {
        let which = desktop.which.clone();
        let services = Box::new(System { controller, runner, which, dinit_dirs });
        Autostart { desktop, services, packaged_units: "/usr/lib/systemd/user".into(), launchd: None }
    }

    fn user_units(&self) -> PathBuf {
        self.desktop.config("systemd/user")
    }

    /// The file a backend keeps its line or entry in.
    fn file(&self, backend: Backend) -> PathBuf {
        self.desktop.config(match backend {
            Backend::Hyprland => "hypr/hyprland.conf",
            Backend::Sway => "sway/config",
            _ => "autostart/arctis-manager.desktop",
        })
    }

    fn asm_gui(&self) -> String {
        (self.desktop.which)("asm-gui").unwrap_or_else(|| "asm-gui".into())
    }

    fn environment(&self) -> String {
        if (self.desktop.lookup)("HYPRLAND_INSTANCE_SIGNATURE").is_some() {
            return "hyprland".into();
        }
        if (self.desktop.lookup)("SWAYSOCK").is_some() {
            return "sway".into();
        }
        let known = |name: &String| {
            Some(match name.as_str() {
                "gnome" | "unity" | "pantheon" => "gnome",
                "kde" | "plasma" => "kde",
                "xfce" | "hyprland" | "sway" | "cinnamon" | "mate" | "lxqt" | "lxde" | "budgie" | "i3" => name,
                _ => return None,
            }
            .to_string())
        };
        self.desktop.names().iter().find_map(known).unwrap_or_default()
    }

    fn pick(&self) -> Backend {
        if self.launchd.is_some() {
            return Backend::Launchd;
        }
        let environment = self.environment();
        match environment.as_str() {
            "hyprland" if self.available(Backend::Hyprland) => return Backend::Hyprland,
            "sway" if self.available(Backend::Sway) => return Backend::Sway,
            _ => {}
        }
        if self.services.init() == Init::Dinit && self.available(Backend::Dinit) {
            return Backend::Dinit;
        }
        // Only these start graphical-session.target.
        let has_session_target = matches!(
            environment.as_str(),
            "gnome" | "kde" | "xfce" | "cinnamon" | "mate" | "lxqt" | "lxde" | "budgie"
        );
        if has_session_target && self.available(Backend::Systemd) { Backend::Systemd } else { Backend::Xdg }
    }

    fn available(&self, backend: Backend) -> bool {
        if self.launchd.is_some() {
            return backend == Backend::Launchd;
        }
        match backend {
            Backend::Launchd => false,
            Backend::Systemd => self.services.systemd_user_available(),
            Backend::Dinit => (self.desktop.which)("dinitctl").is_some(),
            Backend::Xdg => true,
            Backend::Hyprland | Backend::Sway => self.file(backend).parent().is_some_and(|d| d.exists()),
        }
    }

    fn is_on(&self, backend: Backend) -> bool {
        let file = || files::read(&self.file(backend)).ok().flatten();
        match backend {
            Backend::Systemd => self.services.is_enabled(DAEMON),
            Backend::Dinit => self.services.dinit_enabled(DAEMON) && self.desktop.is_xdg_autostart_enabled(),
            Backend::Xdg => file().is_some_and(|b| {
                let text = String::from_utf8_lossy(&b);
                !text.contains("Hidden=true") && !text.contains("X-GNOME-Autostart-enabled=false")
            }),
            Backend::Hyprland | Backend::Sway => file().is_some_and(|b| files::has_marker(&b)),
            Backend::Launchd => self.launchd.as_ref().is_some_and(Agents::enabled),
        }
    }

    fn enable(&self, backend: Backend) -> io::Result<()> {
        match backend {
            Backend::Systemd => {
                self.services.enable(DAEMON);
                if self.ensure_gui_service()? {
                    self.services.enable(GUI);
                }
            }
            Backend::Dinit => {
                self.services.enable(DAEMON);
                self.desktop.write_xdg_autostart()?;
                self.xprofile_if_needed();
            }
            Backend::Xdg => {
                let text = format!(
                    "[Desktop Entry]\nType=Application\nName=Arctis Sound Manager\n\
                     Comment=Headset audio control (autostart)\nExec={} --systray\nIcon=arctis-manager\n\
                     Terminal=false\nCategories=AudioVideo;Audio;Utility;\nX-GNOME-Autostart-enabled=true\n",
                    self.asm_gui()
                );
                files::save(&self.file(backend), text.as_bytes())?;
                self.xprofile_if_needed();
            }
            Backend::Hyprland | Backend::Sway => {
                let directive = if backend == Backend::Sway { "exec" } else { "exec-once" };
                let line = format!("{directive} = {} --systray", self.asm_gui());
                files::add_marked_line(&self.file(backend), "", &line)?;
            }
            Backend::Launchd => self.launchd.as_ref().map_or(Ok(()), Agents::enable)?,
        }
        Ok(())
    }

    fn disable(&self, backend: Backend) -> io::Result<()> {
        match backend {
            Backend::Systemd => {
                self.services.disable(DAEMON);
                if self.user_units().join(GUI_SERVICE).exists() {
                    self.services.disable(GUI);
                }
                self.retire_legacy_unit()?;
            }
            Backend::Dinit => {
                self.services.disable(DAEMON);
                self.desktop.remove_xdg_autostart()?;
                self.desktop.remove_xprofile_fallback();
            }
            Backend::Xdg => {
                let removed = files::remove(&self.file(backend));
                self.desktop.remove_xprofile_fallback();
                removed?;
            }
            Backend::Hyprland | Backend::Sway => files::remove_marked_lines(&self.file(backend))?,
            Backend::Launchd => self.launchd.as_ref().map_or(Ok(()), Agents::disable)?,
        }
        Ok(())
    }

    fn xprofile_if_needed(&self) {
        if !self.desktop.has_xdg_autostart_consumer() {
            self.desktop.write_xprofile_fallback();
        }
    }

    fn retire_legacy_unit(&self) -> io::Result<()> {
        let legacy = self.user_units().join(LEGACY_GUI_SERVICE);
        if legacy.exists() {
            self.services.disable(LEGACY_GUI_SERVICE);
            std::fs::remove_file(legacy)?;
            self.services.daemon_reload();
        }
        Ok(())
    }

    /// Makes sure the user has a unit for the tray; false without asm-gui.
    fn ensure_gui_service(&self) -> io::Result<bool> {
        if let Err(e) = self.retire_legacy_unit() {
            log::warn!("autostart: could not remove {LEGACY_GUI_SERVICE}: {e}");
        }
        let unit = self.user_units().join(GUI_SERVICE);
        if unit.exists() {
            return Ok(true);
        }
        self.write_gui_service()
    }

    fn write_gui_service(&self) -> io::Result<bool> {
        let Some(gui) = (self.desktop.which)("asm-gui") else { return Ok(false) };
        files::save(&self.user_units().join(GUI_SERVICE), gui_service_unit(&gui).as_bytes())?;
        self.services.daemon_reload();
        Ok(true)
    }

    // ── what the settings page and the daemon use ───────────────────────────

    pub fn enabled(&self) -> bool {
        Backend::ALL.into_iter().any(|b| self.available(b) && self.is_on(b))
    }

    /// Switches every way of starting off, then the fitting one on.
    pub fn set(&self, enabled: bool) {
        let warn = |what: &str, backend: Backend, result: io::Result<()>| {
            if let Err(e) = result {
                log::warn!("autostart: {what} failed ({}): {e}", backend.name());
            }
        };
        let picked = enabled.then(|| self.pick());
        for backend in Backend::ALL {
            // One that is off needs no change, unless all are to be off.
            if Some(backend) != picked && self.available(backend) && (!enabled || self.is_on(backend)) {
                warn("disable", backend, self.disable(backend));
            }
        }
        if let Some(backend) = picked {
            warn("enable", backend, self.enable(backend));
        }
    }

    fn declined_file(&self) -> PathBuf {
        self.desktop.config("arctis_manager/autostart_off")
    }

    /// Whether the user switched it off. The GUI enables the daemon's unit
    /// when it starts, and must not do so then.
    pub fn declined(&self) -> bool {
        self.declined_file().exists()
    }

    /// The user's own switch: [`Self::set`], and remembered. Off covers the
    /// packaged tray unit as well.
    pub fn choose(&self, enabled: bool) {
        let file = self.declined_file();
        let remembered = if enabled { files::remove(&file) } else { files::save(&file, b"") };
        if let Err(e) = remembered {
            log::warn!("autostart: could not remember the choice: {e}");
        }
        self.set(enabled);
        if !enabled && self.available(Backend::Systemd) && self.services.is_enabled(GUI) {
            self.services.disable(GUI);
        }
    }

    /// The link that starts the old tray unit, broken ones included.
    fn legacy_want(&self) -> Option<PathBuf> {
        let entries = std::fs::read_dir(self.user_units()).ok()?.flatten();
        entries
            .filter(|e| e.file_name().to_string_lossy().ends_with(".target.wants"))
            .map(|e| e.path().join(LEGACY_GUI_SERVICE))
            .find(|link| link.symlink_metadata().is_ok())
    }

    /// Carries an enabled tray unit of before 1.3.0 over to its new name
    /// (#191); true when it did.
    pub fn migrate_legacy_gui_autostart(&self) -> bool {
        let want = self.legacy_want();
        if !self.services.is_enabled(LEGACY_GUI_SERVICE) && want.is_none() {
            return false;
        }
        log::info!("autostart: the pre-1.3.0 tray unit is still enabled — moving it to {GUI_SERVICE} (#191)");
        let present = [&self.packaged_units, &self.user_units()].iter().any(|d| d.join(GUI_SERVICE).exists());
        match if present { Ok(true) } else { self.write_gui_service() } {
            Ok(true) => {}
            Ok(false) => {
                log::warn!("autostart: no {GUI_SERVICE}, and asm-gui is not on PATH — cannot move the tray autostart");
                return false;
            }
            Err(e) => {
                log::warn!("autostart: could not write {GUI_SERVICE}: {e}");
                return false;
            }
        }
        if !self.services.enable(GUI) {
            log::warn!("autostart: could not enable {GUI_SERVICE}; the old unit is kept");
            return false;
        }
        self.services.disable(LEGACY_GUI_SERVICE);
        let link = want.filter(|w| w.is_symlink());
        for file in [Some(self.user_units().join(LEGACY_GUI_SERVICE)), link].into_iter().flatten() {
            if let Err(e) = files::remove(&file) {
                log::warn!("autostart: could not remove {}: {e}", file.display());
            }
        }
        self.services.daemon_reload();
        log::info!("autostart: tray autostart restored as {GUI_SERVICE}");
        true
    }
}

#[cfg(test)]
mod tests;
