package server

import (
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"syscall"
	"time"

	"gopkg.in/yaml.v3"

	"github.com/loteran/arctis-sound-manager/go/internal/autostart"
	"github.com/loteran/arctis-sound-manager/go/internal/svc"
	"github.com/loteran/arctis-sound-manager/go/internal/udevcheck"
	"github.com/loteran/arctis-sound-manager/go/internal/updatecheck"
	"github.com/loteran/arctis-sound-manager/go/internal/version"
)

// The Settings page (device_page.py) and the dialogs around it: telemetry
// consent (telemetry.py), launch at login (autostart.py), the update check
// and install (update_checker.py, install_dialogs.py), first-run setup
// (first_run_dialog.py), USB permissions (udev_dialog.py), and the startup
// sequence of scripts/gui.py that shows those dialogs.

func homeDir() string { h, _ := os.UserHomeDir(); return h }

// ── telemetry.py consent ─────────────────────────────────────────────────────

func telemetryFile() string {
	return filepath.Join(homeDir(), ".config", "arctis_manager", "telemetry.yaml")
}

func telemetryLoad() map[string]any {
	b, err := os.ReadFile(telemetryFile())
	if err != nil {
		return map[string]any{}
	}
	var m map[string]any
	if yaml.Unmarshal(b, &m) != nil || m == nil {
		return map[string]any{}
	}
	return m
}

var yamlPlainUnsafe = regexp.MustCompile(`^(?:\d{4}-\d\d?-\d\d?.*|[-+]?(?:\d[\d_]*)?(?:\.\d*)?(?:[eE][-+]?\d+)?|[-+]?\.(?:inf|Inf|INF)|\.(?:nan|NaN|NAN)|null|Null|NULL|~|true|True|TRUE|false|False|FALSE|0x[0-9a-fA-F]+|0o[0-7]+)$`)

// yamlScalar is a scalar as ruamel's safe dumper writes it.
func yamlScalar(v any) string {
	switch x := v.(type) {
	case nil:
		return "null"
	case bool:
		if x {
			return "true"
		}
		return "false"
	case int:
		return strconv.Itoa(x)
	case float64:
		return strconv.FormatFloat(x, 'g', -1, 64)
	case time.Time:
		return x.Format("2006-01-02")
	case string:
		if x == "" || yamlPlainUnsafe.MatchString(x) || strings.ContainsAny(x[:1], "!&*-?:,[]{}#|>@`\"'% ") ||
			strings.Contains(x, ": ") || strings.Contains(x, " #") || strings.HasSuffix(x, ":") ||
			strings.HasSuffix(x, " ") || strings.ContainsAny(x, "\n,[]{}") {
			return "'" + strings.ReplaceAll(x, "'", "''") + "'"
		}
		return x
	}
	return fmt.Sprint(v)
}

// telemetrySave is _save: YAML(typ="safe").dump, a flow mapping, keys sorted.
func telemetrySave(m map[string]any) {
	keys := make([]string, 0, len(m))
	for k := range m {
		keys = append(keys, k)
	}
	sort.Strings(keys)
	parts := make([]string, len(keys))
	for i, k := range keys {
		parts[i] = k + ": " + yamlScalar(m[k])
	}
	_ = os.MkdirAll(filepath.Dir(telemetryFile()), 0o777)
	_ = os.WriteFile(telemetryFile(), []byte("{"+strings.Join(parts, ", ")+"}\n"), 0o666)
}

// telemetryConsent is get_consent: true / false / nil (never asked).
func telemetryConsent() any {
	v, ok := telemetryLoad()["consent"]
	if !ok || v == nil {
		return nil
	}
	return pyTruth(v)
}

func pyTruth(v any) bool {
	switch x := v.(type) {
	case bool:
		return x
	case int:
		return x != 0
	case float64:
		return x != 0
	case string:
		return x != ""
	case nil:
		return false
	case []any:
		return len(x) > 0
	case map[string]any:
		return len(x) > 0
	}
	return true
}

// ── helpers ─────────────────────────────────────────────────────────────────

func which(name string) string {
	p, err := exec.LookPath(name)
	if err != nil {
		return ""
	}
	if a, err := filepath.Abs(p); err == nil {
		return a
	}
	return p
}

// spawnDetached is subprocess.Popen(argv) left to run on its own.
func spawnDetached(argv []string) error {
	if len(argv) == 0 {
		return errors.New("empty command")
	}
	cmd := exec.Command(argv[0], argv[1:]...)
	cmd.SysProcAttr = &syscall.SysProcAttr{Setsid: true}
	if err := cmd.Start(); err != nil {
		return err
	}
	go func() { _ = cmd.Wait() }()
	return nil
}

func setupDoneFlag() string {
	return filepath.Join(homeDir(), ".config", "arctis_manager", ".setup_done")
}

var methodLabels = map[updatecheck.Method]string{
	updatecheck.RPM:    "RPM (dnf / Fedora / Nobara / COPR)",
	updatecheck.PACMAN: "Pacman (Arch / CachyOS / AUR)",
	updatecheck.APT:    "APT (Debian / Ubuntu / Mint / PPA)",
	updatecheck.PIPX:   "pipx (~/.local/bin)",
	updatecheck.PIP:    "pip --user",
}

// CleanReinstallCmd is install_dialogs._CLEAN_REINSTALL_CMD.
const CleanReinstallCmd = "curl -fsSL https://raw.githubusercontent.com/loteran/Arctis-Sound-Manager/main/" +
	"scripts/clean-reinstall.sh | bash"

func decode(raw json.RawMessage, v any) error {
	if len(raw) == 0 || string(raw) == "null" {
		return nil
	}
	return json.Unmarshal(raw, v)
}

func init() {
	// settings.telemetry.get → consent (true / false / null).
	Handle("settings.telemetry.get", func(s *Server, _ json.RawMessage) (any, error) {
		return telemetryConsent(), nil
	})
	// settings.telemetry.set {value} (set_consent).
	Handle("settings.telemetry.set", func(s *Server, raw json.RawMessage) (any, error) {
		var a struct {
			Value bool `json:"value"`
		}
		if err := decode(raw, &a); err != nil {
			return nil, err
		}
		m := telemetryLoad()
		m["consent"] = a.Value
		telemetrySave(m)
		return true, nil
	})

	// settings.autostart.get → autostart_enabled() (unknown reads as off).
	Handle("settings.autostart.get", func(s *Server, _ json.RawMessage) (any, error) {
		return autostart.New(s.Log).Enabled(), nil
	})
	// settings.autostart.set {enabled} (set_autostart).
	Handle("settings.autostart.set", func(s *Server, raw json.RawMessage) (any, error) {
		var a struct {
			Enabled bool `json:"enabled"`
		}
		if err := decode(raw, &a); err != nil {
			return nil, err
		}
		autostart.New(s.Log).Choose(a.Enabled)
		return true, nil
	})

	// settings.update.check {force} → {version, url, wheel_url} (all "" when
	// up to date); also published as "update" for the Home banner
	// (sig_update_result → on_update_available).
	Handle("settings.update.check", func(s *Server, raw json.RawMessage) (any, error) {
		var a struct {
			Force bool `json:"force"`
		}
		if err := decode(raw, &a); err != nil {
			return nil, err
		}
		o := updatecheck.New(s.Log).Check(version.Version, a.Force)
		s.Publish("update", o)
		return o, nil
	})
	// settings.update.plan → what _do_install_update does: {multi, methods
	// (labels), clean_cmd} when several installs exist, else {method, cmd,
	// terminal} (cmd "" = in-app wheel install).
	Handle("settings.update.plan", func(s *Server, _ json.RawMessage) (any, error) {
		c := updatecheck.New(s.Log)
		all := c.DetectAllInstallMethods()
		if len(all) > 1 {
			labels := make([]string, len(all))
			for i, m := range all {
				if l, ok := methodLabels[m]; ok {
					labels[i] = l
				} else {
					labels[i] = string(m)
				}
			}
			return map[string]any{"multi": true, "methods": labels, "clean_cmd": CleanReinstallCmd}, nil
		}
		method := updatecheck.PIP
		if len(all) == 1 {
			method = all[0]
		}
		cmd := c.PackageManagerCommand(method)
		terminal := false
		if cmd != "" {
			terminal = updatecheck.BuildTerminalCmd(which, cmd) != nil
		}
		return map[string]any{"multi": false, "method": string(method), "cmd": cmd, "terminal": terminal}, nil
	})
	// settings.update.open_terminal {cmd}: the terminal running the upgrade.
	Handle("settings.update.open_terminal", func(s *Server, raw json.RawMessage) (any, error) {
		var a struct {
			Cmd string `json:"cmd"`
		}
		if err := decode(raw, &a); err != nil {
			return nil, err
		}
		argv := updatecheck.BuildTerminalCmd(which, a.Cmd)
		if argv == nil {
			return false, nil
		}
		return true, spawnDetached(argv)
	})
	// settings.update.install_wheel {url} → {ok, error} (UpdateInstallWorker).
	Handle("settings.update.install_wheel", func(s *Server, raw json.RawMessage) (any, error) {
		var a struct {
			URL string `json:"url"`
		}
		if err := decode(raw, &a); err != nil {
			return nil, err
		}
		ok, msg := updatecheck.New(s.Log).InstallWheel(a.URL)
		if ok {
			// _on_install_finished: setup runs again after an update.
			_ = os.Remove(setupDoneFlag())
		}
		return map[string]any{"ok": ok, "error": msg}, nil
	})
	// settings.update.restart: after a successful update and the first-run
	// dialog, restart the daemon and the GUI itself (os.execv).
	Handle("settings.update.restart", func(s *Server, _ json.RawMessage) (any, error) {
		svc.New(s.Log).Restart(svc.Opts{}, "arctis-manager")
		exe, err := os.Executable()
		if err != nil {
			return nil, err
		}
		go func() {
			time.Sleep(300 * time.Millisecond)
			_ = syscall.Exec(exe, os.Args, os.Environ())
		}()
		return true, nil
	})

	// settings.firstrun.start → {job} running asm-setup, or {missing: true}.
	Handle("settings.firstrun.start", func(s *Server, _ json.RawMessage) (any, error) {
		cli := which("asm-setup")
		if cli == "" {
			return map[string]any{"missing": true}, nil
		}
		return map[string]any{"job": StartJob([]string{cli}, nil).ID}, nil
	})

	// settings.udev.status → "ok" / "outdated" / "missing".
	Handle("settings.udev.status", func(s *Server, _ json.RawMessage) (any, error) {
		return udevcheck.Status(), nil
	})
	// settings.udev.run {mode} → {missing} | {ok, code}: asm-cli with the
	// dialog's arguments, waited for (subprocess.run(check=True)).
	Handle("settings.udev.run", func(s *Server, raw json.RawMessage) (any, error) {
		var a struct {
			Mode string `json:"mode"`
		}
		if err := decode(raw, &a); err != nil {
			return nil, err
		}
		args, ok := udevcheck.ModeArgs[a.Mode]
		if !ok {
			return nil, fmt.Errorf("unknown mode %q", a.Mode)
		}
		cli := which("asm-cli")
		if cli == "" {
			return map[string]any{"missing": true, "args": strings.Join(args, " ")}, nil
		}
		cmd := exec.Command(cli, args...)
		cmd.Stdout, cmd.Stderr = os.Stdout, os.Stderr
		err := cmd.Run()
		code := 0
		if err != nil {
			var ee *exec.ExitError
			if errors.As(err, &ee) {
				code = ee.ExitCode()
			} else {
				return nil, err
			}
		}
		return map[string]any{"ok": code == 0, "code": code, "args": strings.Join(args, " ")}, nil
	})
	// settings.udev.rewrite → true when asm-cli ran (the silent "outdated"
	// path of scripts/gui.py), false when it is not installed.
	Handle("settings.udev.rewrite", func(s *Server, _ json.RawMessage) (any, error) {
		cli := which("asm-cli")
		if cli == "" {
			return false, nil
		}
		cmd := exec.Command(cli, "udev", "write-rules", "--force", "--reload")
		cmd.Stdout, cmd.Stderr = os.Stdout, os.Stderr
		_ = cmd.Run()
		return true, nil
	})

	// settings.startup → what scripts/gui.py checks before its startup
	// dialogs: {setup_missing, crash, telemetry_unset}.
	Handle("settings.startup", func(s *Server, _ json.RawMessage) (any, error) {
		_, err := os.Stat(setupDoneFlag())
		return map[string]any{
			"setup_missing":   err != nil,
			"telemetry_unset": telemetryConsent() == nil,
		}, nil
	})

	// settings.pick_file {mode: save|open, title, path, filter} → {path} from
	// the desktop's chooser (kdialog / zenity), or {fallback: true}.
	Handle("settings.pick_file", func(s *Server, raw json.RawMessage) (any, error) {
		var a struct {
			Mode, Title, Path, Filter string
		}
		if err := decode(raw, &a); err != nil {
			return nil, err
		}
		if strings.HasPrefix(a.Path, "~/") {
			a.Path = filepath.Join(homeDir(), a.Path[2:])
		}
		if a.Path == "" {
			a.Path = homeDir()
		}
		var argv []string
		if k := which("kdialog"); k != "" {
			op := "--getsavefilename"
			if a.Mode == "open" {
				op = "--getopenfilename"
			}
			argv = []string{k, "--title", a.Title, op, a.Path}
			if a.Filter != "" {
				argv = append(argv, a.Filter)
			}
		} else if z := which("zenity"); z != "" {
			argv = []string{z, "--file-selection", "--title", a.Title, "--filename", a.Path}
			if a.Mode == "save" {
				argv = append(argv, "--save", "--confirm-overwrite")
			}
			for _, f := range zenityFilters(a.Filter) {
				argv = append(argv, "--file-filter", f)
			}
		} else {
			return map[string]any{"fallback": true}, nil
		}
		out, err := exec.Command(argv[0], argv[1:]...).Output()
		if err != nil {
			var ee *exec.ExitError
			if errors.As(err, &ee) {
				return map[string]any{"path": ""}, nil
			}
			return map[string]any{"fallback": true}, nil
		}
		return map[string]any{"path": strings.TrimRight(string(out), "\r\n")}, nil
	})
}

// zenityFilters turns a Qt name filter ("Theme Files (*.ini);;All (*)")
// into zenity's "--file-filter" form ("Theme Files | *.ini").
func zenityFilters(filter string) []string {
	var out []string
	for _, f := range strings.Split(filter, ";;") {
		f = strings.TrimSpace(f)
		if f == "" {
			continue
		}
		if i := strings.LastIndex(f, "("); i >= 0 && strings.HasSuffix(f, ")") {
			name := strings.TrimSpace(f[:i])
			pats := strings.TrimSpace(f[i+1 : len(f)-1])
			if name == "" {
				name = pats
			}
			f = name + " | " + pats
		}
		out = append(out, f)
	}
	return out
}
