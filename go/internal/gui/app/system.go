package app

import (
	"context"
	"log/slog"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"syscall"
	"time"

	"github.com/loteran/arctis-sound-manager/go/internal/autostart"
	"github.com/loteran/arctis-sound-manager/go/internal/svc"
	"github.com/loteran/arctis-sound-manager/go/internal/version"
)

// ── runtime_staleness ───────────────────────────────────────────────────────

// Staleness is runtime_staleness for the Go binary: the version this
// process runs and its executable's on-disk stamp at startup.
type Staleness struct {
	Exe     string
	Running string
	stamp   time.Time
	// InstalledVersion re-reads the version on disk (`<exe> --version`).
	InstalledVersion func() string
}

// NewStaleness captures the running version and the executable's mtime.
func NewStaleness() *Staleness {
	exe, _ := os.Executable()
	if r, err := filepath.EvalSymlinks(exe); err == nil {
		exe = r
	}
	s := &Staleness{Exe: exe, Running: version.Version}
	if st, err := os.Stat(exe); err == nil {
		s.stamp = st.ModTime()
	}
	s.InstalledVersion = func() string {
		ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		out, err := exec.CommandContext(ctx, s.Exe, "--version").Output()
		if err != nil {
			return ""
		}
		return strings.TrimSpace(string(out))
	}
	return s
}

func unknownVersion(v string) bool { return v == "" || v == "dev" }

// UpgradedUnderUs is upgraded_under_us(): the new version when the
// installed binary changed under this process, else "".
func (s *Staleness) UpgradedUnderUs() string {
	if unknownVersion(s.Running) {
		return ""
	}
	onDisk := s.InstalledVersion()
	if unknownVersion(onDisk) {
		return ""
	}
	if onDisk != s.Running {
		return onDisk
	}
	if st, err := os.Stat(s.Exe); err == nil && !s.stamp.IsZero() && !st.ModTime().Equal(s.stamp) {
		return onDisk
	}
	return ""
}

// RestartGUI is restart_gui(): exec the binary now on disk, same pid, same argv.
func (s *Staleness) RestartGUI() error {
	return syscall.Exec(s.Exe, os.Args, os.Environ())
}

// ── systemd.ensure_systemd_unit ─────────────────────────────────────────────

var packagedUnitDirs = []string{"/usr/lib/systemd/user", "/usr/local/lib/systemd/user", "/etc/systemd/user"}

const systemdServiceName = "arctis-manager.service"

// RunningInContainer is container.running_in_container().
func RunningInContainer() bool {
	for _, k := range []string{"FLATPAK_ID", "SNAP", "container", "DISTROBOX_ENTER_PATH", "CONTAINER_ID"} {
		if os.Getenv(k) != "" {
			return true
		}
	}
	_, err := os.Stat("/.dockerenv")
	return err == nil
}

func homeSystemdDir() string {
	cfg := os.Getenv("XDG_CONFIG_HOME")
	if cfg == "" {
		h, _ := os.UserHomeDir()
		cfg = filepath.Join(h, ".config")
	}
	return filepath.Join(cfg, "systemd", "user")
}

func looksLikeOurTemplate(content string) bool {
	return strings.Contains(content, "Description=Arctis Sound Manager") &&
		strings.Contains(content, "ExecStart=") && strings.Contains(content, "asm-daemon") &&
		!strings.Contains(content, "distrobox")
}

// UnitTemplate is write_systemd_service's unit for daemonPath.
func UnitTemplate(daemonPath string) string {
	return `[Unit]
Description=Arctis Sound Manager
After=pipewire.service pipewire-pulse.service filter-chain.service
Wants=pipewire.service filter-chain.service
StartLimitInterval=1min
StartLimitBurst=5

[Service]
Type=simple
ExecStart=` + daemonPath + `
Restart=on-failure
RestartSec=5

[Install]
WantedBy=graphical-session.target
`
}

// enableDaemon gets the daemon running, now and at login — only now when the
// user switched "start at login" off.
func enableDaemon(c *svc.Controller, log *slog.Logger) {
	if autostart.New(log).Declined() {
		c.Start(svc.Opts{}, "arctis-manager")
		return
	}
	c.Enable("arctis-manager", true)
}

// EnsureSystemdUnit is ensure_systemd_unit(enable).
func EnsureSystemdUnit(c *svc.Controller, log *slog.Logger, enable bool) {
	if c.DetectInit() != "systemd" && c.LookPath("systemctl") == "" {
		return
	}
	path := filepath.Join(homeSystemdDir(), systemdServiceName)
	if RunningInContainer() {
		if _, err := os.Stat(path); enable && err == nil {
			enableDaemon(c, log)
		}
		return
	}
	for _, d := range packagedUnitDirs {
		packaged := filepath.Join(d, systemdServiceName)
		if st, err := os.Stat(packaged); err != nil || st.IsDir() {
			continue
		}
		clearShadowingCopy(c, log, path, packaged)
		if enable {
			enableDaemon(c, log)
		}
		return
	}
	_ = os.MkdirAll(filepath.Dir(path), 0o755)
	daemon := c.LookPath("asm-daemon")
	if daemon == "" {
		exe, _ := os.Executable()
		daemon = filepath.Join(filepath.Dir(exe), "asm-daemon")
	}
	tmpl := UnitTemplate(daemon)
	if b, err := os.ReadFile(path); err != nil || string(b) != tmpl {
		if err := os.WriteFile(path, []byte(tmpl), 0o644); err != nil {
			log.Warn("could not write " + path + ": " + err.Error())
		}
	}
	if enable {
		enableDaemon(c, log)
	}
}

func clearShadowingCopy(c *svc.Controller, log *slog.Logger, path, packaged string) {
	cur, err := os.ReadFile(path)
	if err != nil {
		return
	}
	pk, _ := os.ReadFile(packaged)
	if string(cur) != string(pk) && !looksLikeOurTemplate(string(cur)) {
		log.Warn(path + " differs from the packaged unit and does not look like one ASM wrote — leaving it alone. It REPLACES " +
			packaged + ", so if the daemon starts before the filter-chain, that is why.")
		return
	}
	if err := os.Remove(path); err != nil {
		log.Warn("could not remove the shadowing unit " + path + ": " + err.Error())
		return
	}
	log.Info("Removed " + path + " so the packaged unit at " + packaged + " applies again (it was shadowing it, and had drifted from it).")
	c.DaemonReload()
}

func lookPath(n string) (string, error) { return exec.LookPath(n) }

// cmdRun runs a command, killed after timeout; output discarded.
func cmdRun(timeout time.Duration, name string, args ...string) {
	cmd := exec.Command(name, args...)
	if cmd.Start() != nil {
		return
	}
	done := make(chan struct{})
	go func() { _ = cmd.Wait(); close(done) }()
	select {
	case <-done:
	case <-time.After(timeout):
		_ = cmd.Process.Kill()
	}
}
