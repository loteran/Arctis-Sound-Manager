//! The menu entry, the icon and the user services, for an ASM that no
//! package manager installed.

use crate::cli::{Cli, Done, OnFile};
use asm_autostart::{Desktop, gui_service_unit};
use asm_svc::Init;
use std::io;
use std::os::unix::fs::PermissionsExt;
use std::path::{Path, PathBuf};

fn daemon_unit(asm_daemon: &str) -> String {
    format!(
        "[Unit]
Description=Arctis Sound Manager
After=pipewire.service pipewire-pulse.service
Wants=pipewire.service
StartLimitInterval=1min
StartLimitBurst=5

[Service]
Type=simple
ExecStart={asm_daemon}
Restart=on-failure
RestartSec=5

[Install]
WantedBy=graphical-session.target
"
    )
}

fn remove(path: &Path) -> Done {
    let result = std::fs::remove_file(path);
    result.or_else(|e| if e.kind() == io::ErrorKind::NotFound { Ok(()) } else { Err(e) }).on(path)
}

fn write(path: &Path, text: impl AsRef<[u8]>) -> Done {
    if let Some(dir) = path.parent() {
        std::fs::create_dir_all(dir).on(dir)?;
    }
    std::fs::write(path, text).on(path)
}

impl Cli {
    fn icon(&self) -> PathBuf {
        self.home.join(".local/share/icons/arctis-manager.svg")
    }

    fn applications(&self) -> PathBuf {
        self.home.join(".local/share/applications")
    }

    fn user_unit(&self, name: &str) -> PathBuf {
        self.home.join(".config/systemd/user").join(name)
    }

    fn dinit_folder(&self) -> PathBuf {
        let config = Some(self.env("XDG_CONFIG_HOME")).filter(|c| !c.is_empty());
        config.map_or(self.home.join(".config"), PathBuf::from).join("dinit.d")
    }

    fn autostart(&self) -> Desktop {
        Desktop { home: self.home.clone(), which: self.which.clone(), lookup: self.lookup.clone() }
    }

    pub fn write_desktop_entries(&self) -> Done {
        self.say("Writing desktop entries...");
        let logo = (self.asset)("gui/images", "steelseries_logo.svg");
        write(&self.icon(), std::fs::read(&logo).on(&logo)?)?;

        let template = (self.asset)("desktop", "ArctisManager.desktop");
        let mut entry = std::fs::read_to_string(&template).on(&template)?;
        let gui = (self.which)("asm-gui");
        if let Some(gui) = &gui {
            entry = entry.replace("exec asm-gui", gui);
        }
        let applications = self.applications();
        let window = applications.join("ArctisManager.desktop");
        write(&window, entry)?;
        std::fs::set_permissions(&window, std::fs::Permissions::from_mode(0o755)).on(&window)?;

        let scheme = ["xdg-mime", "default", "ArctisManager.desktop", "x-scheme-handler/arctis-asm"];
        let registered = self.capture(&scheme, None);
        // Only makes the menu notice sooner.
        let _ = self.capture(&["update-desktop-database", &applications.to_string_lossy()], None);
        self.say(match registered {
            Ok(_) => "    [ok] Registered arctis-asm:// URL handler".into(),
            Err(e) => format!("    [!] Could not register the arctis-asm:// URL handler ({e})"),
        });
        remove(&applications.join("ArctisManagerSystray.desktop"))?;

        let daemon = (self.which)("asm-daemon");
        if self.init == Init::Dinit {
            let folder = self.dinit_folder();
            let daemon = daemon.unwrap_or("/usr/bin/asm-daemon".into());
            let service = format!(
                "type = process\ncommand = {daemon}\nrestart = true\ndepends-on = pipewire\n\
                 logfile = /tmp/arctis-manager.log\n"
            );
            write(&folder.join("arctis-manager"), service)?;
            self.autostart().write_xdg_autostart().on(&self.home)?;
            self.say(format!("    [ok] Dinit service file written to {}", folder.display()));
            self.say("    [ok] XDG autostart entry written for arctis-gui");
            return Ok(());
        }
        let units = [
            ("arctis-manager.service", daemon.map(|d| daemon_unit(&d)), "asm-daemon", "daemon"),
            ("arctis-gui.service", gui.map(|g| gui_service_unit(&g)), "asm-gui", "GUI"),
        ];
        for (name, unit, program, what) in units {
            let Some(unit) = unit else {
                self.say(format!("    [!] {program} not found in PATH — skipping {what} service file."));
                continue;
            };
            let path = self.user_unit(name);
            write(&path, unit)?;
            self.say(format!("    [ok] Service file written: {}", path.display()));
        }
        Ok(())
    }

    pub fn remove_desktop_entries(&self) -> Done {
        self.say("Removing desktop entries...");
        let applications = self.applications();
        remove(&self.icon())?;
        remove(&applications.join("ArctisManager.desktop"))?;
        remove(&applications.join("ArctisManagerSystray.desktop"))?;
        remove(&self.user_unit("arctis-gui.service"))?;
        if self.init == Init::Dinit {
            remove(&self.dinit_folder().join("arctis-manager"))?;
            self.autostart().remove_xdg_autostart().on(&self.home)?;
        }
        Ok(())
    }
}
