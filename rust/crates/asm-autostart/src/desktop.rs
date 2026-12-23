//! Starting the GUI with the desktop: the XDG autostart entry, and
//! ~/.xprofile for sessions where nothing reads those entries.

use crate::files;
use asm_svc::Which;
use std::io;
use std::os::unix::fs::PermissionsExt;
use std::path::{Path, PathBuf};
use std::sync::Arc;

/// Reads an environment variable.
pub type Lookup = Arc<dyn Fn(&str) -> Option<String> + Send + Sync>;

/// The user's session as far as autostart needs it.
#[derive(Clone)]
pub struct Desktop {
    pub home: PathBuf,
    pub which: Which,
    pub lookup: Lookup,
}

impl Desktop {
    pub fn system() -> Self {
        Desktop {
            home: asm_base::assets::home(),
            which: asm_svc::system_which(),
            lookup: Arc::new(|k| std::env::var(k).ok()),
        }
    }

    /// The desktops of XDG_CURRENT_DESKTOP, in lower case.
    pub(crate) fn names(&self) -> Vec<String> {
        let value = (self.lookup)("XDG_CURRENT_DESKTOP").unwrap_or_default().to_lowercase();
        value.split(':').map(str::trim).filter(|s| !s.is_empty()).map(String::from).collect()
    }

    pub(crate) fn config(&self, name: &str) -> PathBuf {
        self.home.join(".config").join(name)
    }

    fn entry(&self) -> PathBuf {
        self.config("autostart/arctis-gui-autostart.desktop")
    }

    fn xprofile(&self) -> PathBuf {
        self.home.join(".xprofile")
    }

    fn asm_gui(&self) -> String {
        (self.which)("asm-gui").unwrap_or_else(|| "/usr/bin/asm-gui".into())
    }

    /// Whether the session, or an installed helper, runs autostart entries.
    pub fn has_xdg_autostart_consumer(&self) -> bool {
        const DESKTOPS: [&str; 12] = [
            "kde", "plasma", "gnome", "unity", "pantheon", "xfce", "mate", "lxde", "lxqt", "cinnamon", "budgie",
            "deepin",
        ];
        const PROGRAMS: [&str; 12] = [
            "xfce4-session", "gnome-session", "ksmserver", "plasma-workspace", "mate-session",
            "cinnamon-session", "lxsession", "lxqt-session", "budgie-wm", "dex", "xdg-launch", "fyi",
        ];
        self.names().iter().any(|n| DESKTOPS.contains(&n.as_str()))
            || PROGRAMS.iter().any(|p| (self.which)(p).is_some())
    }

    pub fn write_xdg_autostart(&self) -> io::Result<()> {
        let text = format!(
            "[Desktop Entry]\nType=Application\nName=Arctis Sound Manager\nExec={} --systray\n\
             Hidden=false\nNoDisplay=false\nX-GNOME-Autostart-enabled=true\n",
            self.asm_gui()
        );
        files::save(&self.entry(), text.as_bytes())?;
        if self.has_xdg_autostart_consumer() {
            self.remove_xprofile_fallback();
        }
        Ok(())
    }

    pub fn remove_xdg_autostart(&self) -> io::Result<()> {
        files::remove(&self.entry())
    }

    pub(crate) fn is_xdg_autostart_enabled(&self) -> bool {
        self.entry().exists()
    }

    /// Starts the GUI from ~/.xprofile; false when that could not be written.
    pub fn write_xprofile_fallback(&self) -> bool {
        let (path, gui) = (self.xprofile(), self.asm_gui());
        let line = format!("[ -x \"{gui}\" ] && \"{gui}\" --systray &");
        let result = files::add_marked_line(&path, "#!/bin/sh\n", &line).map(|added| {
            if added {
                let _ = std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o755));
            }
        });
        logged(&path, result)
    }

    /// Takes our line out again; false when that failed.
    pub fn remove_xprofile_fallback(&self) -> bool {
        let path = self.xprofile();
        logged(&path, files::remove_marked_lines(&path))
    }
}

fn logged(path: &Path, result: io::Result<()>) -> bool {
    result.inspect_err(|e| log::warn!("autostart: could not update {}: {e}", path.display())).is_ok()
}
