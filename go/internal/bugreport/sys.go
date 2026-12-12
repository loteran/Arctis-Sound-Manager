// Package bugreport is bug_reporter.py (and the two diagnose.py sections it
// imports): the bug report's system information, the crash file, the GitHub
// URL and the gh CLI submission. Every system access goes through Sys, so
// the tests run on a fake system (fake commands, fake env, a temp directory
// standing in for "/").
package bugreport

import (
	"bytes"
	"context"
	"errors"
	"io"
	"io/fs"
	"log/slog"
	"os"
	"os/exec"
	"os/user"
	"path/filepath"
	"runtime"
	"runtime/debug"
	"sort"
	"strings"
	"syscall"
	"time"

	"github.com/godbus/dbus/v5"
	"golang.org/x/sys/unix"

	"github.com/loteran/arctis-sound-manager/go/internal/assets"
	"github.com/loteran/arctis-sound-manager/go/internal/general"
	"github.com/loteran/arctis-sound-manager/go/internal/hrir"
	"github.com/loteran/arctis-sound-manager/go/internal/profile"
	"github.com/loteran/arctis-sound-manager/go/internal/version"
	"gopkg.in/yaml.v3"
)

// Result is a finished subprocess.run.
type Result struct {
	Code   int
	Stdout string
	Stderr string
}

// ErrTimeout is subprocess.TimeoutExpired.
var ErrTimeout = errors.New("timed out")

// KV is one ordered (label, value) pair.
type KV struct {
	Key   string
	Value string
}

// Sys is everything bug_reporter touches on the machine. Nil func fields
// fall back to the real system (see the methods below).
type Sys struct {
	// Run is subprocess.run(argv, capture_output=True, timeout=...). A non-nil
	// error is an exception (binary missing, timeout): nothing was captured.
	Run func(argv []string, timeout time.Duration) (Result, error)
	// Which is shutil.which: the full path, ok=false when absent.
	Which func(name string) (string, bool)
	// LookupEnv is os.environ.get.
	LookupEnv func(key string) (string, bool)
	// Now is datetime.now().
	Now func() time.Time
	// Loc is the local time zone (time.localtime); nil = time.Local.
	Loc *time.Location
	// Root prefixes every absolute filesystem path ("" = the real "/"); paths
	// shown in the report stay the logical ones.
	Root string
	// Home is Path.home() (logical).
	Home string
	// Uid is os.getuid(); Euid is os.geteuid().
	Uid, Euid int
	// LookupUserHome is pwd.getpwuid(uid).pw_dir.
	LookupUserHome func(uid int) (string, bool)
	// Kernel is platform.release().
	Kernel func() string
	// RuntimeVersion fills the "Python" line. Go port: the Go runtime
	// version (runtime.Version()) instead of sys.version_info.
	RuntimeVersion string
	// LibVersions fills "Python library versions". Go port: the Go modules
	// this binary was built with (debug.ReadBuildInfo) instead of the Python
	// distributions.
	LibVersions func() []KV
	// Version is project_version() / RUNNING_VERSION.
	Version string
	// ModulePath is "the running module path" _owning_package asks the
	// package managers about. Go port: the resolved executable.
	ModulePath string
	// UsbMonitorBackend is usb_devices_monitor's backend. Go port: the Go
	// daemon has no pyudev; it polls.
	UsbMonitorBackend string
	// General is GeneralSettings.read_from_file() as a dict (nil map = the
	// file could not be read).
	General func() map[string]any
	// ScreenCastPortal is clip_capture.screencast_portal_available().
	ScreenCastPortal func() bool
	// ExpectedPIDs is udev_checker._expected_pids() (product ids of every
	// device profile, charging cases included).
	ExpectedPIDs func() []int
}

// Default is the real system.
func Default() *Sys {
	home, _ := os.UserHomeDir()
	exe, _ := os.Executable()
	if r, err := filepath.EvalSymlinks(exe); err == nil {
		exe = r
	}
	return &Sys{
		Home:              home,
		Uid:               os.Getuid(),
		Euid:              os.Geteuid(),
		RuntimeVersion:    runtime.Version(),
		Version:           version.Version,
		ModulePath:        exe,
		UsbMonitorBackend: "polling",
		ScreenCastPortal:  screenCastPortal,
	}
}

// ── system access with real fallbacks ──────────────────────────────────────

func (s *Sys) run(argv []string, timeout time.Duration) (Result, error) {
	if s.Run != nil {
		return s.Run(argv, timeout)
	}
	return realRun(argv, timeout)
}

func realRun(argv []string, timeout time.Duration) (Result, error) {
	ctx, cancel := context.WithTimeout(context.Background(), timeout)
	defer cancel()
	cmd := exec.CommandContext(ctx, argv[0], argv[1:]...)
	var out, errb bytes.Buffer
	cmd.Stdout, cmd.Stderr = &out, &errb
	err := cmd.Run()
	if ctx.Err() == context.DeadlineExceeded {
		return Result{}, ErrTimeout
	}
	var ee *exec.ExitError
	if err != nil && !errors.As(err, &ee) {
		if errors.Is(err, exec.ErrNotFound) {
			return Result{}, &fs.PathError{Op: "exec", Path: argv[0], Err: syscall.ENOENT}
		}
		return Result{}, err
	}
	code := 0
	if ee != nil {
		code = ee.ExitCode()
	}
	return Result{Code: code, Stdout: strings.ToValidUTF8(out.String(), "�"), Stderr: strings.ToValidUTF8(errb.String(), "�")}, nil
}

func (s *Sys) which(name string) (string, bool) {
	if s.Which != nil {
		return s.Which(name)
	}
	p, err := exec.LookPath(name)
	return p, err == nil
}

func (s *Sys) env(k string) (string, bool) {
	if s.LookupEnv != nil {
		return s.LookupEnv(k)
	}
	return os.LookupEnv(k)
}

// getenv is os.environ.get(k, def).
func (s *Sys) getenv(k, def string) string {
	if v, ok := s.env(k); ok {
		return v
	}
	return def
}

func (s *Sys) now() time.Time {
	if s.Now != nil {
		return s.Now()
	}
	return time.Now()
}

func (s *Sys) loc() *time.Location {
	if s.Loc != nil {
		return s.Loc
	}
	return time.Local
}

func (s *Sys) kernel() string {
	if s.Kernel != nil {
		return s.Kernel()
	}
	var u unix.Utsname
	if err := unix.Uname(&u); err != nil {
		return ""
	}
	return unix.ByteSliceToString(u.Release[:])
}

func (s *Sys) libVersions() []KV {
	if s.LibVersions != nil {
		return s.LibVersions()
	}
	bi, ok := debug.ReadBuildInfo()
	if !ok {
		return nil
	}
	var out []KV
	for _, d := range bi.Deps {
		v := d.Version
		if d.Replace != nil {
			v = d.Replace.Version
		}
		out = append(out, KV{d.Path, v})
	}
	return out
}

func (s *Sys) general() map[string]any {
	if s.General != nil {
		return s.General()
	}
	g := general.Load(slog.New(slog.NewTextHandler(io.Discard, nil)), hrir.Valid)
	out := map[string]any{}
	for _, k := range []string{"usb_transport", "streamer_mode", "clips_enabled"} {
		out[k] = g.Get(k)
	}
	return out
}

func (s *Sys) userHome(uid int) (string, bool) {
	if s.LookupUserHome != nil {
		return s.LookupUserHome(uid)
	}
	u, err := user.LookupId(itoa(uid))
	if err != nil {
		return "", false
	}
	return u.HomeDir, true
}

func (s *Sys) expectedPIDs() []int {
	if s.ExpectedPIDs != nil {
		return s.ExpectedPIDs()
	}
	profiles, _ := profile.LoadAll(profile.DefaultDirs(assets.Devices()))
	var out []int
	for _, p := range profiles {
		out = append(out, p.ProductIDs...)
		// ChargingCaseConfig.product_ids: not parsed by package profile.
		b, err := os.ReadFile(p.File)
		if err != nil {
			continue
		}
		var doc struct {
			Device struct {
				ChargingCase struct {
					ProductIDs []int `yaml:"product_ids"`
				} `yaml:"charging_case"`
			} `yaml:"device"`
		}
		if yaml.Unmarshal(b, &doc) == nil {
			out = append(out, doc.Device.ChargingCase.ProductIDs...)
		}
	}
	return out
}

// ── filesystem (rooted) ────────────────────────────────────────────────────

func (s *Sys) p(path string) string { return s.Root + path }

func (s *Sys) readFile(path string) ([]byte, error) {
	b, err := os.ReadFile(s.p(path))
	return b, s.unroot(err)
}

// readText is Path.read_text(errors='replace').
func (s *Sys) readText(path string) (string, error) {
	b, err := s.readFile(path)
	return strings.ToValidUTF8(string(b), "�"), err
}

func (s *Sys) stat(path string) (*syscall.Stat_t, error) {
	var st syscall.Stat_t
	if err := syscall.Stat(s.p(path), &st); err != nil {
		return nil, &fs.PathError{Op: "stat", Path: path, Err: err}
	}
	return &st, nil
}

func (s *Sys) exists(path string) bool {
	_, err := os.Stat(s.p(path))
	return err == nil
}

func (s *Sys) isFile(path string) bool {
	st, err := os.Stat(s.p(path))
	return err == nil && st.Mode().IsRegular()
}

func (s *Sys) isDir(path string) bool {
	st, err := os.Stat(s.p(path))
	return err == nil && st.IsDir()
}

func (s *Sys) access(path string, mode uint32) bool {
	return unix.Access(s.p(path), mode) == nil
}

func (s *Sys) readlink(path string) (string, error) {
	t, err := os.Readlink(s.p(path))
	return t, s.unroot(err)
}

// listDir is sorted(Path.iterdir()) (full logical paths).
func (s *Sys) listDir(dir string) ([]string, error) {
	ents, err := os.ReadDir(s.p(dir))
	if err != nil {
		return nil, s.unroot(err)
	}
	out := make([]string, 0, len(ents))
	for _, e := range ents {
		out = append(out, filepath.Join(dir, e.Name()))
	}
	sort.Strings(out)
	return out, nil
}

// glob is sorted(Path(dir).glob(pattern)) (logical paths).
func (s *Sys) glob(dir, pattern string) []string {
	m, _ := filepath.Glob(filepath.Join(globEscape(s.p(dir)), pattern))
	out := make([]string, 0, len(m))
	for _, x := range m {
		out = append(out, strings.TrimPrefix(x, s.Root))
	}
	sort.Strings(out)
	return out
}

func globEscape(p string) string {
	var b strings.Builder
	for _, r := range p {
		if strings.ContainsRune(`*?[\`, r) {
			b.WriteByte('\\')
		}
		b.WriteRune(r)
	}
	return b.String()
}

// realpath is os.path.realpath (non-strict).
func (s *Sys) realpath(path string) string {
	if r, err := filepath.EvalSymlinks(s.p(path)); err == nil {
		if s.Root == "" {
			return r
		}
		if strings.HasPrefix(r, s.Root) {
			return strings.TrimPrefix(r, s.Root)
		}
	}
	return filepath.Clean(path)
}

func (s *Sys) writeFile(path string, data []byte) error {
	return s.unroot(os.WriteFile(s.p(path), data, 0o644))
}

func (s *Sys) mkdirAll(path string) error {
	return s.unroot(os.MkdirAll(s.p(path), 0o755))
}

func (s *Sys) remove(path string) error {
	return s.unroot(os.Remove(s.p(path)))
}

// unroot strips Root from a PathError, so messages name the logical path.
func (s *Sys) unroot(err error) error {
	var pe *fs.PathError
	if s.Root != "" && errors.As(err, &pe) {
		pe.Path = strings.TrimPrefix(pe.Path, s.Root)
	}
	return err
}

// screenCastPortal is clip_capture.screencast_portal_available(): the
// portal's ScreenCast "version" property answers.
func screenCastPortal() bool {
	conn, err := dbus.SessionBusPrivate()
	if err != nil {
		return false
	}
	defer conn.Close()
	if err := conn.Auth(nil); err != nil {
		return false
	}
	if err := conn.Hello(); err != nil {
		return false
	}
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	var v dbus.Variant
	err = conn.Object("org.freedesktop.portal.Desktop", "/org/freedesktop/portal/desktop").
		CallWithContext(ctx, "org.freedesktop.DBus.Properties.Get", 0, "org.freedesktop.portal.ScreenCast", "version").Store(&v)
	return err == nil
}
