//! The LaunchAgents of macOS: one for the daemon, one for the menu bar icon.
//!
//! They are only written, or removed: launchd reads them at the next login.
//! Loading them would start a second daemon next to the one that runs.

use crate::files;
use std::io;
use std::path::{Path, PathBuf};

const DAEMON: &str = "com.github.arctis-sound-manager.daemon";
const GUI: &str = "com.github.arctis-sound-manager.gui";

pub struct Agents {
    /// `~/Library/LaunchAgents`
    dir: PathBuf,
    log: PathBuf,
    /// Where asm-daemon and asm-gui are.
    programs: PathBuf,
}

fn escape(path: &Path) -> String {
    path.to_string_lossy().replace('&', "&amp;").replace('<', "&lt;").replace('>', "&gt;")
}

impl Agents {
    pub fn new(home: &Path) -> Agents {
        let exe = std::env::current_exe().ok();
        Agents {
            dir: home.join("Library/LaunchAgents"),
            log: home.join("Library/Logs/asm-daemon.log"),
            programs: exe.and_then(|e| Some(e.parent()?.to_path_buf())).unwrap_or_default(),
        }
    }

    fn file(&self, label: &str) -> PathBuf {
        self.dir.join(format!("{label}.plist"))
    }

    fn agent(&self, label: &str, program: &str, arguments: &str, more: &str) -> String {
        format!(
            "<?xml version=\"1.0\" encoding=\"UTF-8\"?>\n\
             <!DOCTYPE plist PUBLIC \"-//Apple//DTD PLIST 1.0//EN\" \"http://www.apple.com/DTDs/PropertyList-1.0.dtd\">\n\
             <plist version=\"1.0\">\n<dict>\n\
             \t<key>Label</key>\n\t<string>{label}</string>\n\
             \t<key>ProgramArguments</key>\n\t<array>\n\t\t<string>{}</string>\n{arguments}\t</array>\n\
             \t<key>RunAtLoad</key>\n\t<true/>\n{more}</dict>\n</plist>\n",
            escape(&self.programs.join(program))
        )
    }

    pub fn enabled(&self) -> bool {
        self.file(DAEMON).exists()
    }

    pub fn enable(&self) -> io::Result<()> {
        let log = escape(&self.log);
        // Again after a crash, not after it was stopped.
        let watched = format!(
            "\t<key>KeepAlive</key>\n\t<dict>\n\t\t<key>SuccessfulExit</key>\n\t\t<false/>\n\t</dict>\n\
             \t<key>ThrottleInterval</key>\n\t<integer>5</integer>\n\
             \t<key>StandardOutPath</key>\n\t<string>{log}</string>\n\
             \t<key>StandardErrorPath</key>\n\t<string>{log}</string>\n"
        );
        files::save(&self.file(DAEMON), self.agent(DAEMON, "asm-daemon", "", &watched).as_bytes())?;
        let gui = self.agent(GUI, "asm-gui", "\t\t<string>--systray</string>\n", "");
        files::save(&self.file(GUI), gui.as_bytes())
    }

    pub fn disable(&self) -> io::Result<()> {
        files::remove(&self.file(DAEMON)).and(files::remove(&self.file(GUI)))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn agents_come_and_go() {
        let home = tempfile::tempdir().unwrap();
        let agents = Agents { programs: "/Apps/A & B.app/Contents/MacOS".into(), ..Agents::new(home.path()) };
        assert!(!agents.enabled());
        agents.enable().unwrap();
        assert!(agents.enabled());
        let daemon = std::fs::read_to_string(agents.file(DAEMON)).unwrap();
        assert!(daemon.contains("<string>/Apps/A &amp; B.app/Contents/MacOS/asm-daemon</string>"), "{daemon}");
        #[cfg(target_os = "macos")]
        for label in [DAEMON, GUI] {
            let lint = std::process::Command::new("/usr/bin/plutil").arg("-lint").arg(agents.file(label)).output();
            assert!(lint.unwrap().status.success(), "{label}");
        }
        agents.disable().unwrap();
        agents.disable().unwrap();
        assert!(std::fs::read_dir(home.path().join("Library/LaunchAgents")).unwrap().next().is_none());
    }
}
