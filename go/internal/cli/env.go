// Package cli is scripts/cli.py — the asm-cli command — with the parts of
// cli_tools.py, diagnose.py, channel_control.py, status_report.py,
// udev_rules.py and usb_reenumerate.py it runs. Every system access goes
// through Env so the parity tests replay the Python's cases on fakes.
package cli

import (
	"context"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"syscall"
	"time"

	"github.com/godbus/dbus/v5"
	"golang.org/x/sys/unix"

	"github.com/loteran/arctis-sound-manager/go/internal/assets"
	"github.com/loteran/arctis-sound-manager/go/internal/bugreport"
	"github.com/loteran/arctis-sound-manager/go/internal/dbussvc"
	"github.com/loteran/arctis-sound-manager/go/internal/hidraw"
	"github.com/loteran/arctis-sound-manager/go/internal/pw"
	"github.com/loteran/arctis-sound-manager/go/internal/pyfmt"
	"github.com/loteran/arctis-sound-manager/go/internal/svc"
	"github.com/loteran/arctis-sound-manager/go/internal/version"
)

// ErrTimeout is subprocess.TimeoutExpired (and asyncio.TimeoutError for D-Bus).
var ErrTimeout = errors.New("timed out")

// CmdResult is a finished subprocess.run(capture_output=True, text=True).
type CmdResult struct {
	Code           int
	Stdout, Stderr string
}

// DBusError is an ERROR reply: Body is the reply body (dbus_next's
// reply.body).
type DBusError struct {
	Name string
	Body []any
}

func (e *DBusError) Error() string { return e.Name }

// Env is the system as asm-cli sees it.
type Env struct {
	Args    []string // sys.argv[1:]
	Prog    string   // os.path.basename(sys.argv[0])
	Version string   // project_version()
	Stdout  io.Writer
	Stderr  io.Writer

	LookupEnv func(string) (string, bool)
	Home      string // Path.home()
	Euid      int
	Uid       int

	StdinIsTTY  func() bool
	StdoutIsTTY func() bool
	// TermColumns is os.get_terminal_size(sys.__stdout__.fileno()).columns;
	// ok=false when stdout is not a terminal.
	TermColumns func() (int, bool)

	// Which is shutil.which ("" when absent).
	Which func(string) string
	// RunInherit is subprocess.run(argv) with the caller's stdio. The error
	// is ErrTimeout, an *exec.Error / fs.PathError (FileNotFoundError) or
	// another OSError. A negative code is a signal.
	RunInherit func(argv []string, timeout time.Duration) (int, error)
	// RunCapture is subprocess.run(argv, capture_output=True, text=True).
	RunCapture func(argv []string, timeout time.Duration) (CmdResult, error)

	// DBus calls the daemon (path, interface, member) and returns body[0].
	// Errors: ErrTimeout, *DBusError, anything else (connection failure).
	DBus func(path, iface, member string, timeout time.Duration) (string, error)
	// Pactl runs pactl (pulsectl's replacement).
	Pactl pw.Runner

	TempDir     string // tempfile.gettempdir()
	SysUSB      string // /sys/bus/usb/devices
	DevUSB      string // /dev/bus/usb
	DevicesDirs func() []string
	// UdevRulesPaths / UdevUaccessRulesPaths are constants.UDEV_RULES_PATHS
	// and UDEV_UACCESS_RULES_PATHS.
	UdevRulesPaths        []string
	UdevUaccessRulesPaths []string
	// UdevRulesValid is udev_checker.is_udev_rules_valid.
	UdevRulesValid func() bool
	DetectInit     func() string
	Sleep          func(time.Duration)
	Now            func() time.Time
	// PackageFile is Path(arctis_sound_manager.__file__).parent / rel.
	PackageFile func(rel string) string
	// ResetUSB is Device.reset() on the device at SysUSB/<name>.
	ResetUSB func(sysName string) error
	// Hostname / Kernel / Machine / LibC feed _section_versions.
	Hostname     func() string
	Kernel       func() string
	PlatformDesc func() string
	RuntimeVer   string
	ModulePath   string
	// BugReport is the bug_reporter port for diagnose's shared sections.
	BugReport func() *bugreport.Sys
	// ProcAsound is /proc/asound.
	ProcAsound string
}

// runCtx carries one invocation.
type runCtx struct{ env *Env }

func (r *runCtx) getenv(k string) (string, bool) { return r.env.LookupEnv(k) }

func (r *runCtx) env1(k string) string { v, _ := r.env.LookupEnv(k); return v }

func (r *runCtx) out(format string, a ...any) { fmt.Fprintf(r.env.Stdout, format, a...) }

// println is print(s).
func (r *runCtx) println(s string) { io.WriteString(r.env.Stdout, s+"\n") }

// termWidth is shutil.get_terminal_size().columns - 2.
func (r *runCtx) termWidth() int {
	cols := 0
	if v, ok := r.getenv("COLUMNS"); ok {
		if n, ok := pyfmt.Int(v); ok {
			cols = n
		}
	}
	if cols <= 0 {
		if c, ok := r.env.TermColumns(); ok && c > 0 {
			cols = c
		} else {
			cols = 80
		}
	}
	return cols - 2
}

// canColorize is _colorize.can_colorize() (for sys.stdout).
func (r *runCtx) canColorize() bool {
	if v, ok := r.getenv("PYTHON_COLORS"); ok {
		if v == "0" {
			return false
		}
		if v == "1" {
			return true
		}
	}
	if r.env1("NO_COLOR") != "" {
		return false
	}
	if r.env1("FORCE_COLOR") != "" {
		return true
	}
	if v, _ := r.getenv("TERM"); v == "dumb" {
		return false
	}
	return r.env.StdoutIsTTY()
}

// ── the real system ─────────────────────────────────────────────────────────

func isatty(fd int) bool {
	_, err := unix.IoctlGetTermios(fd, unix.TCGETS)
	return err == nil
}

func lookPath(n string) string {
	p, err := exec.LookPath(n)
	if err != nil {
		return ""
	}
	return p
}

func exitCode(err error) (int, bool) {
	var ee *exec.ExitError
	if errors.As(err, &ee) {
		if ws, ok := ee.Sys().(syscall.WaitStatus); ok && ws.Signaled() {
			return -int(ws.Signal()), true
		}
		return ee.ExitCode(), true
	}
	return 0, false
}

func notFound(argv0 string) error {
	return &fs.PathError{Op: "exec", Path: argv0, Err: syscall.ENOENT}
}

func realRunInherit(argv []string, timeout time.Duration) (int, error) {
	ctx := context.Background()
	if timeout > 0 {
		var cancel context.CancelFunc
		ctx, cancel = context.WithTimeout(ctx, timeout)
		defer cancel()
	}
	cmd := exec.CommandContext(ctx, argv[0], argv[1:]...)
	cmd.Stdin, cmd.Stdout, cmd.Stderr = os.Stdin, os.Stdout, os.Stderr
	err := cmd.Run()
	if ctx.Err() == context.DeadlineExceeded {
		return 0, ErrTimeout
	}
	if code, ok := exitCode(err); ok {
		return code, nil
	}
	if errors.Is(err, exec.ErrNotFound) || errors.Is(err, fs.ErrNotExist) {
		return 0, notFound(argv[0])
	}
	return 0, err
}

func realRunCapture(argv []string, timeout time.Duration) (CmdResult, error) {
	ctx := context.Background()
	if timeout > 0 {
		var cancel context.CancelFunc
		ctx, cancel = context.WithTimeout(ctx, timeout)
		defer cancel()
	}
	cmd := exec.CommandContext(ctx, argv[0], argv[1:]...)
	var out, errb strings.Builder
	cmd.Stdout, cmd.Stderr = &out, &errb
	err := cmd.Run()
	if ctx.Err() == context.DeadlineExceeded {
		return CmdResult{}, ErrTimeout
	}
	res := CmdResult{Stdout: strings.ToValidUTF8(out.String(), "�"), Stderr: strings.ToValidUTF8(errb.String(), "�")}
	if code, ok := exitCode(err); ok {
		res.Code = code
		return res, nil
	}
	if err != nil {
		if errors.Is(err, exec.ErrNotFound) || errors.Is(err, fs.ErrNotExist) {
			return CmdResult{}, notFound(argv[0])
		}
		return CmdResult{}, err
	}
	return res, nil
}

// dbusBase is DBUS_SETTINGS_OBJECT_PATH's parent.
var dbusBase = "/" + strings.ReplaceAll(dbussvc.BusName, ".", "/")

func realDBus(path, iface, member string, timeout time.Duration) (string, error) {
	type res struct {
		body string
		err  error
	}
	ch := make(chan res, 1)
	go func() {
		conn, err := dbus.ConnectSessionBus()
		if err != nil {
			ch <- res{err: err}
			return
		}
		defer conn.Close()
		call := conn.Object(dbussvc.BusName, dbus.ObjectPath(path)).Call(iface+"."+member, 0)
		if call.Err != nil {
			var de dbus.Error
			if errors.As(call.Err, &de) {
				ch <- res{err: &DBusError{Name: de.Name, Body: de.Body}}
				return
			}
			ch <- res{err: call.Err}
			return
		}
		var s string
		if len(call.Body) > 0 {
			s, _ = call.Body[0].(string)
		}
		ch <- res{body: s}
	}()
	select {
	case r := <-ch:
		return r.body, r.err
	case <-time.After(timeout):
		return "", ErrTimeout
	}
}

func packageFile(rel string) string {
	dir, name := filepath.Split(rel)
	return filepath.Join(assets.Dir("", filepath.Clean(dir)), name)
}

func uname() unix.Utsname {
	var u unix.Utsname
	_ = unix.Uname(&u)
	return u
}

// platformPlatform is platform.platform(): system-release-machine, plus the
// C library as libc_ver() finds it ("-with-glibc2.42").
func platformPlatform() string {
	u := uname()
	s := "Linux-" + unix.ByteSliceToString(u.Release[:]) + "-" + unix.ByteSliceToString(u.Machine[:])
	if out, err := exec.Command("getconf", "GNU_LIBC_VERSION").Output(); err == nil {
		if lib, ver, ok := strings.Cut(strings.TrimSpace(string(out)), " "); ok {
			s += "-with-" + lib + ver
		}
	}
	return s
}

// RealEnv is the running system.
func RealEnv() *Env {
	home, _ := os.UserHomeDir()
	exe, _ := os.Executable()
	if r, err := filepath.EvalSymlinks(exe); err == nil {
		exe = r
	}
	prog := filepath.Base(os.Args[0])
	tmp := os.TempDir()
	return &Env{
		Args: os.Args[1:], Prog: prog, Version: version.Version,
		Stdout: os.Stdout, Stderr: os.Stderr,
		LookupEnv: os.LookupEnv, Home: home, Euid: os.Geteuid(), Uid: os.Getuid(),
		StdinIsTTY:  func() bool { return isatty(0) },
		StdoutIsTTY: func() bool { return isatty(1) },
		TermColumns: func() (int, bool) {
			ws, err := unix.IoctlGetWinsize(1, unix.TIOCGWINSZ)
			if err != nil {
				return 0, false
			}
			return int(ws.Col), true
		},
		Which:      lookPath,
		RunInherit: realRunInherit,
		RunCapture: realRunCapture,
		DBus:       realDBus,
		Pactl:      pw.ExecRunner{},
		TempDir:    tmp,
		SysUSB:     "/sys/bus/usb/devices",
		DevUSB:     "/dev/bus/usb",
		DevicesDirs: func() []string {
			return defaultDevicesDirs(home, os.Geteuid(), os.LookupEnv)
		},
		UdevRulesPaths:        bugreport.UdevRulesPaths,
		UdevUaccessRulesPaths: bugreport.UdevUaccessRulesPaths,
		UdevRulesValid:        func() bool { return bugreport.Default().UdevRulesStatus() == "ok" },
		DetectInit:            func() string { return svc.DetectInit(lookPath) },
		Sleep:                 time.Sleep,
		Now:                   time.Now,
		PackageFile:           packageFile,
		ResetUSB:              hidraw.ResetUSB,
		Hostname:              func() string { h, _ := os.Hostname(); return h },
		Kernel:                func() string { u := uname(); return unix.ByteSliceToString(u.Release[:]) },
		PlatformDesc:          platformPlatform,
		RuntimeVer:            runtime.Version(),
		ModulePath:            exe,
		BugReport:             bugreport.Default,
		ProcAsound:            "/proc/asound",
	}
}
