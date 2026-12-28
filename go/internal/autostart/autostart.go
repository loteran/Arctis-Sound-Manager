// Package autostart is autostart.py (plus the XDG / ~/.xprofile helpers of
// init_system.py it uses): "launch ASM at login" across systemd user units,
// dinit, XDG autostart entries and the Hyprland / Sway configs.
//
// Every system access goes through Env, so tests run against a temporary
// home with fake services.
package autostart

import (
	"log/slog"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"time"

	"github.com/loteran/arctis-sound-manager/go/internal/svc"
)

// Services is the part of service_control the backends use.
type Services interface {
	Enable(service string, now bool) bool
	Disable(service string) bool
	IsEnabled(service string) bool
	DaemonReload() bool
}

// Env is the system as autostart.py sees it.
type Env struct {
	Home string
	// Which is shutil.which ("" when absent).
	Which func(string) string
	// Getenv / Lookup read the environment.
	Lookup func(string) (string, bool)
	// DetectInit is init_system.detect_init.
	DetectInit func() string
	// SystemdUserAvailable is systemd_user_available().
	SystemdUserAvailable func() bool
	// DinitEnabled is init_system.is_dinit_service_enabled.
	DinitEnabled func(string) bool
	SC           Services
	Log          *slog.Logger
}

// New is Env wired to the real system.
func New(log *slog.Logger) *Env {
	if log == nil {
		log = slog.Default()
	}
	home, _ := os.UserHomeDir()
	which := func(n string) string {
		p, err := exec.LookPath(n)
		if err != nil {
			return ""
		}
		if a, err := filepath.Abs(p); err == nil {
			return a
		}
		return p
	}
	c := svc.New(log)
	e := &Env{Home: home, Which: which, Lookup: os.LookupEnv, SC: c, Log: log,
		DetectInit:   c.DetectInit,
		DinitEnabled: func(s string) bool { return svc.DinitServiceEnabled(dinitDirs(home), s) },
	}
	e.SystemdUserAvailable = func() bool {
		if which("systemctl") == "" {
			return false
		}
		cmd := exec.Command("systemctl", "--user", "is-system-running")
		done := make(chan error, 1)
		if err := cmd.Start(); err != nil {
			return false
		}
		go func() { done <- cmd.Wait() }()
		select {
		case <-done:
			return true
		case <-time.After(2 * time.Second):
			_ = cmd.Process.Kill()
			return false
		}
	}
	return e
}

func dinitDirs(home string) []string {
	cfg := os.Getenv("XDG_CONFIG_HOME")
	if cfg == "" {
		cfg = filepath.Join(home, ".config")
	}
	return []string{filepath.Join(cfg, "dinit.d"), "/etc/dinit.d", "/usr/lib/dinit.d"}
}

const (
	guiService       = "app-ArctisManager.service"
	legacyGUIService = "arctis-gui.service"
	// AutostartMarker is _AUTOSTART_MARKER (= init_system._XPROFILE_MARKER).
	AutostartMarker = "# arctis-sound-manager-autostart"
)

// GUIServiceTemplate is _GUI_SERVICE_TEMPLATE.
const GUIServiceTemplate = `[Unit]
Description=Arctis Sound Manager — System Tray
After=graphical-session.target arctis-manager.service
Wants=arctis-manager.service

[Service]
Type=simple
ExecStart={asm_gui} --systray
Restart=on-failure
RestartSec=5

[Install]
WantedBy=graphical-session.target
`

func (e *Env) getenv(k string) string { v, _ := e.Lookup(k); return v }

func (e *Env) userUnits() string { return filepath.Join(e.Home, ".config", "systemd", "user") }

func exists(p string) bool { _, err := os.Stat(p); return err == nil }

func readText(p string) string {
	b, _ := os.ReadFile(p)
	return strings.ToValidUTF8(string(b), "�")
}

// DetectEnvironment is detect_environment.
func (e *Env) DetectEnvironment() string {
	if _, ok := e.Lookup("HYPRLAND_INSTANCE_SIGNATURE"); ok {
		return "hyprland"
	}
	if _, ok := e.Lookup("SWAYSOCK"); ok {
		return "sway"
	}
	for _, part := range strings.Split(e.getenv("XDG_CURRENT_DESKTOP"), ":") {
		tok := strings.ToLower(strings.TrimSpace(part))
		switch tok {
		case "":
			continue
		case "gnome", "unity", "pantheon":
			return "gnome"
		case "kde", "plasma":
			return "kde"
		case "xfce", "hyprland", "sway", "cinnamon", "mate", "lxqt", "lxde", "budgie", "i3":
			return tok
		}
	}
	return "unknown"
}

// ── init_system.py helpers ──────────────────────────────────────────────────

func (e *Env) xdgGUIAutostart() string {
	return filepath.Join(e.Home, ".config", "autostart", "arctis-gui-autostart.desktop")
}
func (e *Env) xprofile() string { return filepath.Join(e.Home, ".xprofile") }

// HasXDGAutostartConsumer is _has_xdg_autostart_consumer.
func (e *Env) HasXDGAutostartConsumer() bool {
	known := map[string]bool{"kde": true, "plasma": true, "gnome": true, "unity": true, "pantheon": true,
		"xfce": true, "mate": true, "lxde": true, "lxqt": true, "cinnamon": true, "budgie": true, "deepin": true}
	for _, tok := range strings.Split(strings.ToLower(e.getenv("XDG_CURRENT_DESKTOP")), ":") {
		if known[strings.TrimSpace(tok)] {
			return true
		}
	}
	for _, b := range []string{"xfce4-session", "gnome-session", "ksmserver", "plasma-workspace",
		"mate-session", "cinnamon-session", "lxsession", "lxqt-session", "budgie-wm"} {
		if e.Which(b) != "" {
			return true
		}
	}
	for _, t := range []string{"dex", "xdg-launch", "fyi"} {
		if e.Which(t) != "" {
			return true
		}
	}
	return false
}

// WriteXDGAutostart is write_xdg_autostart.
func (e *Env) WriteXDGAutostart() error {
	asmGUI := e.Which("asm-gui")
	if asmGUI == "" {
		asmGUI = "/usr/bin/asm-gui"
	}
	if err := os.MkdirAll(filepath.Dir(e.xdgGUIAutostart()), 0o777); err != nil {
		return err
	}
	if err := os.WriteFile(e.xdgGUIAutostart(), []byte("[Desktop Entry]\n"+
		"Type=Application\n"+
		"Name=Arctis Sound Manager\n"+
		"Exec="+asmGUI+" --systray\n"+
		"Hidden=false\n"+
		"NoDisplay=false\n"+
		"X-GNOME-Autostart-enabled=true\n"), 0o666); err != nil {
		return err
	}
	if e.HasXDGAutostartConsumer() {
		e.RemoveXprofileFallback()
	}
	return nil
}

// RemoveXDGAutostart is remove_xdg_autostart.
func (e *Env) RemoveXDGAutostart() error {
	err := os.Remove(e.xdgGUIAutostart())
	if os.IsNotExist(err) {
		return nil
	}
	return err
}

// IsXDGAutostartEnabled is is_xdg_autostart_enabled.
func (e *Env) IsXDGAutostartEnabled() bool { return exists(e.xdgGUIAutostart()) }

// WriteXprofileFallback is write_xprofile_fallback.
func (e *Env) WriteXprofileFallback() bool {
	asmGUI := e.Which("asm-gui")
	if asmGUI == "" {
		asmGUI = "/usr/bin/asm-gui"
	}
	line := AutostartMarker + "\n[ -x \"" + asmGUI + "\" ] && \"" + asmGUI + "\" --systray &\n"
	p := e.xprofile()
	if exists(p) {
		text := readText(p)
		if strings.Contains(text, AutostartMarker) {
			return true
		}
		sep := "\n"
		if strings.HasSuffix(text, "\n") {
			sep = ""
		}
		if os.WriteFile(p, []byte(text+sep+line), 0o666) != nil {
			return false
		}
	} else if os.WriteFile(p, []byte("#!/bin/sh\n"+line), 0o666) != nil {
		return false
	}
	_ = os.Chmod(p, 0o755)
	return true
}

// removeMarkerBlock drops each marker line and the line after it.
func removeMarkerBlock(text string) string {
	var out strings.Builder
	skip := false
	for _, l := range strings.SplitAfter(text, "\n") {
		if l == "" {
			continue
		}
		if skip {
			skip = false
			continue
		}
		if strings.TrimRight(l, "\n") == AutostartMarker {
			skip = true
			continue
		}
		out.WriteString(l)
	}
	return out.String()
}

// RemoveXprofileFallback is remove_xprofile_fallback.
func (e *Env) RemoveXprofileFallback() bool {
	p := e.xprofile()
	if !exists(p) {
		return true
	}
	b, err := os.ReadFile(p)
	if err != nil {
		return false
	}
	return os.WriteFile(p, []byte(removeMarkerBlock(strings.ToValidUTF8(string(b), "�"))), 0o666) == nil
}

// ── backends ────────────────────────────────────────────────────────────────

// Backend is one way of starting ASM at login.
type Backend interface {
	Name() string
	IsAvailable() bool
	IsEnabled() bool
	Enable()
	Disable()
	DisplayName() string
}

type systemdBackend struct{ e *Env }

func (b systemdBackend) Name() string        { return "systemd" }
func (b systemdBackend) DisplayName() string { return "systemd user service" }
func (b systemdBackend) IsAvailable() bool   { return b.e.SystemdUserAvailable() }
func (b systemdBackend) IsEnabled() bool     { return b.e.SC.IsEnabled("arctis-manager") }
func (b systemdBackend) Enable() {
	b.e.SC.Enable("arctis-manager", false)
	if p := b.ensureGUIService(); p != "" && exists(p) {
		b.e.SC.Enable("arctis-gui", false)
	}
}
func (b systemdBackend) Disable() {
	b.e.SC.Disable("arctis-manager")
	if exists(filepath.Join(b.e.userUnits(), guiService)) {
		b.e.SC.Disable("arctis-gui")
	}
	b.retireLegacy()
}

func (b systemdBackend) retireLegacy() {
	legacy := filepath.Join(b.e.userUnits(), legacyGUIService)
	if !exists(legacy) {
		return
	}
	b.e.SC.Disable("arctis-gui.service")
	if err := os.Remove(legacy); err != nil {
		b.e.Log.Warn("autostart: could not remove " + legacyGUIService + ": " + err.Error())
		return
	}
	b.e.SC.DaemonReload()
}

func (b systemdBackend) ensureGUIService() string {
	p := filepath.Join(b.e.userUnits(), guiService)
	b.retireLegacy()
	if exists(p) {
		return p
	}
	asmGUI := b.e.Which("asm-gui")
	if asmGUI == "" {
		return ""
	}
	if err := os.MkdirAll(filepath.Dir(p), 0o777); err != nil {
		b.e.Log.Warn("autostart: could not write " + guiService + ": " + err.Error())
		return ""
	}
	if err := os.WriteFile(p, []byte(strings.ReplaceAll(GUIServiceTemplate, "{asm_gui}", asmGUI)), 0o666); err != nil {
		b.e.Log.Warn("autostart: could not write " + guiService + ": " + err.Error())
		return ""
	}
	b.e.SC.DaemonReload()
	return p
}

type dinitBackend struct{ e *Env }

func (b dinitBackend) Name() string        { return "dinit" }
func (b dinitBackend) DisplayName() string { return "dinit user service" }
func (b dinitBackend) IsAvailable() bool   { return b.e.Which("dinitctl") != "" }
func (b dinitBackend) IsEnabled() bool {
	return b.e.DinitEnabled("arctis-manager") && b.e.IsXDGAutostartEnabled()
}
func (b dinitBackend) Enable() {
	b.e.SC.Enable("arctis-manager", false)
	if err := b.e.WriteXDGAutostart(); err != nil {
		panic(err) // propagates like the Python OSError; set_autostart logs it
	}
	if !b.e.HasXDGAutostartConsumer() {
		b.e.WriteXprofileFallback()
	}
}
func (b dinitBackend) Disable() {
	b.e.SC.Disable("arctis-manager")
	if err := b.e.RemoveXDGAutostart(); err != nil {
		panic(err)
	}
	b.e.RemoveXprofileFallback()
}

type xdgBackend struct{ e *Env }

func (b xdgBackend) Name() string        { return "xdg" }
func (b xdgBackend) DisplayName() string { return "XDG autostart (.desktop)" }
func (b xdgBackend) path() string {
	return filepath.Join(b.e.Home, ".config", "autostart", "arctis-manager.desktop")
}
func (b xdgBackend) IsAvailable() bool { return true }
func (b xdgBackend) IsEnabled() bool {
	if !exists(b.path()) {
		return false
	}
	t := readText(b.path())
	return !strings.Contains(t, "Hidden=true") && !strings.Contains(t, "X-GNOME-Autostart-enabled=false")
}
func (b xdgBackend) Enable() {
	exe := b.e.Which("asm-gui")
	if exe == "" {
		exe = "asm-gui"
	}
	content := "[Desktop Entry]\n" +
		"Type=Application\n" +
		"Name=Arctis Sound Manager\n" +
		"Comment=Headset audio control (autostart)\n" +
		"Exec=" + exe + " --systray\n" +
		"Icon=arctis-manager\n" +
		"Terminal=false\n" +
		"Categories=AudioVideo;Audio;Utility;\n" +
		"X-GNOME-Autostart-enabled=true\n"
	err := os.MkdirAll(filepath.Dir(b.path()), 0o777)
	if err == nil {
		err = os.WriteFile(b.path(), []byte(content), 0o666)
	}
	if err != nil {
		b.e.Log.Warn("autostart: could not write XDG desktop file: " + err.Error())
		return
	}
	if !b.e.HasXDGAutostartConsumer() {
		b.e.WriteXprofileFallback()
	}
}
func (b xdgBackend) Disable() {
	if err := os.Remove(b.path()); err != nil && !os.IsNotExist(err) {
		b.e.Log.Warn("autostart: could not remove XDG desktop file: " + err.Error())
	}
	b.e.RemoveXprofileFallback()
}

type lineMarkerBackend struct {
	e         *Env
	name      string
	directive string
	rel       []string
}

func (b lineMarkerBackend) Name() string { return b.name }
func (b lineMarkerBackend) path() string {
	return filepath.Join(append([]string{b.e.Home, ".config"}, b.rel...)...)
}
func (b lineMarkerBackend) DisplayName() string { return b.name + " config (" + b.path() + ")" }
func (b lineMarkerBackend) IsAvailable() bool {
	return exists(filepath.Dir(b.path()))
}
func (b lineMarkerBackend) IsEnabled() bool {
	if !exists(b.path()) {
		return false
	}
	return strings.Contains(readText(b.path()), AutostartMarker)
}
func (b lineMarkerBackend) Enable() {
	exe := b.e.Which("asm-gui")
	if exe == "" {
		exe = "asm-gui"
	}
	block := AutostartMarker + "\n" + b.directive + " = " + exe + " --systray\n"
	p := b.path()
	var err error
	if !exists(p) {
		if err = os.MkdirAll(filepath.Dir(p), 0o777); err == nil {
			err = os.WriteFile(p, []byte(block), 0o666)
		}
	} else {
		text := readText(p)
		if strings.Contains(text, AutostartMarker) {
			return
		}
		sep := "\n"
		if strings.HasSuffix(text, "\n") {
			sep = ""
		}
		err = os.WriteFile(p, []byte(text+sep+block), 0o666)
	}
	if err != nil {
		b.e.Log.Warn("autostart: could not write " + p + ": " + err.Error())
	}
}
func (b lineMarkerBackend) Disable() {
	p := b.path()
	if !exists(p) {
		return
	}
	tmp := strings.TrimSuffix(p, filepath.Ext(p)) + ".tmp"
	err := os.WriteFile(tmp, []byte(removeMarkerBlock(readText(p))), 0o666)
	if err == nil {
		err = os.Rename(tmp, p)
	}
	if err != nil {
		b.e.Log.Warn("autostart: could not update " + p + ": " + err.Error())
	}
}

func (e *Env) hyprland() Backend {
	return lineMarkerBackend{e, "hyprland", "exec-once", []string{"hypr", "hyprland.conf"}}
}
func (e *Env) sway() Backend {
	return lineMarkerBackend{e, "sway", "exec", []string{"sway", "config"}}
}

// AllBackends is _all_backends.
func (e *Env) AllBackends() []Backend {
	return []Backend{systemdBackend{e}, dinitBackend{e}, xdgBackend{e}, e.hyprland(), e.sway()}
}

// PickBackend is pick_backend.
func (e *Env) PickBackend() Backend {
	env := e.DetectEnvironment()
	init := e.DetectInit()
	if h := e.hyprland(); env == "hyprland" && h.IsAvailable() {
		return h
	}
	if s := e.sway(); env == "sway" && s.IsAvailable() {
		return s
	}
	if d := (dinitBackend{e}); init == "dinit" && d.IsAvailable() {
		return d
	}
	if e.SystemdUserAvailable() {
		switch env {
		case "gnome", "kde", "xfce", "cinnamon", "mate", "lxqt", "lxde", "budgie", "unity", "pantheon":
			return systemdBackend{e}
		}
	}
	return xdgBackend{e}
}

// try runs f, turning a panic (Python exception) into ok=false.
func try(f func()) (err any) {
	defer func() { err = recover() }()
	f()
	return nil
}

// Enabled is autostart_enabled.
func (e *Env) Enabled() bool {
	for _, b := range e.AllBackends() {
		on := false
		if try(func() { on = b.IsAvailable() && b.IsEnabled() }) == nil && on {
			return true
		}
	}
	return false
}

// Set is set_autostart.
func (e *Env) Set(enabled bool) {
	if enabled {
		active := e.PickBackend()
		e.cleanupOthers(active.Name())
		if err := try(active.Enable); err != nil {
			e.Log.Warn("autostart: enable failed", "backend", active.Name(), "err", err)
		}
		return
	}
	for _, b := range e.AllBackends() {
		if err := try(func() {
			if b.IsAvailable() {
				b.Disable()
			}
		}); err != nil {
			e.Log.Warn("autostart: disable failed", "backend", b.Name(), "err", err)
		}
	}
}

func (e *Env) cleanupOthers(active string) {
	for _, b := range e.AllBackends() {
		if b.Name() == active {
			continue
		}
		if err := try(func() {
			if b.IsAvailable() && b.IsEnabled() {
				b.Disable()
			}
		}); err != nil {
			e.Log.Warn("autostart: cleanup failed", "backend", b.Name(), "err", err)
		}
	}
}

// ActiveBackendName is active_backend_name.
func (e *Env) ActiveBackendName() string { return e.PickBackend().Name() }
