package cli

import (
	"os"
	"path/filepath"
	"strings"

	"github.com/loteran/arctis-sound-manager/go/internal/autostart"
)

const serviceTemplate = `[Unit]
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
`

func (r *runCtx) desktopPaths() (icons, icon, apps, window, systray, sysd, service, guiService string) {
	h := r.env.Home
	icons = filepath.Join(h, ".local", "share", "icons")
	icon = filepath.Join(icons, "arctis-manager.svg")
	apps = filepath.Join(h, ".local", "share", "applications")
	window = filepath.Join(apps, "ArctisManager.desktop")
	systray = filepath.Join(apps, "ArctisManagerSystray.desktop")
	sysd = filepath.Join(h, ".config", "systemd", "user")
	service = filepath.Join(sysd, "arctis-manager.service")
	guiService = filepath.Join(sysd, "arctis-gui.service")
	return
}

func (r *runCtx) copyFile(src, dst string) {
	b, err := os.ReadFile(src)
	if err != nil {
		r.crash(err)
	}
	if err := os.WriteFile(dst, b, 0o666); err != nil {
		r.crash(err)
	}
}

func (r *runCtx) autostartEnv() *autostart.Env {
	return &autostart.Env{Home: r.env.Home, Which: r.env.Which, Lookup: r.env.LookupEnv}
}

func (r *runCtx) dinitFolder() string {
	return filepath.Join(xdgConfig(r.env.Home, r.env.LookupEnv), "dinit.d")
}

// writeDesktopEntries is write_desktop_entries.
func (r *runCtx) writeDesktopEntries() {
	icons, icon, apps, window, systray, sysd, service, guiService := r.desktopPaths()
	r.println("Writing desktop entries...")
	if err := os.MkdirAll(icons, 0o777); err != nil {
		r.crash(err)
	}
	r.copyFile(r.env.PackageFile("gui/images/steelseries_logo.svg"), icon)
	if err := os.MkdirAll(apps, 0o777); err != nil {
		r.crash(err)
	}
	r.copyFile(r.env.PackageFile("desktop/ArctisManager.desktop"), window)
	if gui := r.env.Which("asm-gui"); gui != "" {
		b, err := os.ReadFile(window)
		if err != nil {
			r.crash(err)
		}
		if err := os.WriteFile(window, []byte(strings.ReplaceAll(string(b), "exec asm-gui", gui)), 0o666); err != nil {
			r.crash(err)
		}
	}
	if err := os.Chmod(window, 0o755); err != nil {
		r.crash(err)
	}
	if _, err := r.env.RunCapture([]string{"xdg-mime", "default", "ArctisManager.desktop", "x-scheme-handler/arctis-asm"}, 0); err != nil && !isTimeout(err) {
		r.crash(err)
	}
	_, _ = r.env.RunCapture([]string{"update-desktop-database", apps}, 0)
	r.println("    [ok] Registered arctis-asm:// URL handler")
	if exists(systray) {
		if err := os.Remove(systray); err != nil {
			r.crash(err)
		}
	}
	if r.env.DetectInit() == "dinit" {
		folder := r.dinitFolder()
		if err := os.MkdirAll(folder, 0o777); err != nil {
			r.crash(err)
		}
		daemon := r.env.Which("asm-daemon")
		if daemon == "" {
			daemon = "/usr/bin/asm-daemon"
		}
		if err := os.WriteFile(filepath.Join(folder, "arctis-manager"), []byte("type = process\ncommand = "+daemon+
			"\nrestart = true\ndepends-on = pipewire\nlogfile = /tmp/arctis-manager.log\n"), 0o666); err != nil {
			r.crash(err)
		}
		if err := r.autostartEnv().WriteXDGAutostart(); err != nil {
			r.crash(err)
		}
		r.println("    [ok] Dinit service file written to " + folder)
		r.println("    [ok] XDG autostart entry written for arctis-gui")
		return
	}
	if err := os.MkdirAll(sysd, 0o777); err != nil {
		r.crash(err)
	}
	if daemon := r.env.Which("asm-daemon"); daemon != "" {
		if err := os.WriteFile(service, []byte(strings.Replace(serviceTemplate, "{asm_daemon}", daemon, 1)), 0o666); err != nil {
			r.crash(err)
		}
		r.println("    [ok] Service file written: " + service)
	} else {
		r.println("    [!] asm-daemon not found in PATH — skipping daemon service file.")
	}
	if gui := r.env.Which("asm-gui"); gui != "" {
		if err := os.WriteFile(guiService, []byte(strings.Replace(autostart.GUIServiceTemplate, "{asm_gui}", gui, 1)), 0o666); err != nil {
			r.crash(err)
		}
		r.println("    [ok] Service file written: " + guiService)
	} else {
		r.println("    [!] asm-gui not found in PATH — skipping GUI service file.")
	}
}

func isTimeout(err error) bool { return err == ErrTimeout }

// removeDesktopEntries is remove_desktop_entries.
func (r *runCtx) removeDesktopEntries() {
	_, icon, _, window, systray, _, _, guiService := r.desktopPaths()
	r.println("Removing desktop entries...")
	for _, p := range []string{icon, window, systray, guiService} {
		if exists(p) {
			if err := os.Remove(p); err != nil {
				r.crash(err)
			}
		}
	}
	if r.env.DetectInit() == "dinit" {
		p := filepath.Join(r.dinitFolder(), "arctis-manager")
		if exists(p) {
			if err := os.Remove(p); err != nil {
				r.crash(err)
			}
		}
		if err := r.autostartEnv().RemoveXDGAutostart(); err != nil {
			r.crash(err)
		}
	}
}
