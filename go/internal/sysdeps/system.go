// Package sysdeps is system_deps_checker.py (the runtime dependency check:
// registry, distro detection, install/remove commands, run_all_checks,
// failing, clip_dep_checks, LADSPA / DeepFilterNet lookup), the parts of
// container.py it uses, and the pure logic of gui/system_deps_dialog.py
// (row view, batching by package manager, pkexec/user-command plans,
// pacman mirror retry, skip marker).
//
// Every piece of system access goes through the func fields of System, so
// the tests (and the Python parity replay) never touch the real machine.
//
// Python-only questions. The daemon is still Python, so the checks that ask
// "can the daemon's interpreter import X" (babel, pyudev, pulsectl, …) and
// "can it dlopen libusb through ctypes" are kept and answered by the same
// interpreter: System.CanImport / System.LibusbLoadable default to running
// `python3 -c …` (System.Python) with importlib.util.find_spec /
// ctypes.cdll.LoadLibrary — exactly what the in-process Python check asked,
// minus the in-process part. A machine with no python3 on PATH therefore
// reports those modules missing, which is the truth for the daemon too.
package sysdeps

import (
	"context"
	"errors"
	"github.com/loteran/arctis-sound-manager/go/internal/udevcheck"
	"io"
	"io/fs"
	"log/slog"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync"
	"time"

	"golang.org/x/sys/unix"

	"github.com/loteran/arctis-sound-manager/go/internal/general"
	"github.com/loteran/arctis-sound-manager/go/internal/hrir"
	"github.com/loteran/arctis-sound-manager/go/internal/pw"
	"github.com/loteran/arctis-sound-manager/go/internal/pyfmt"
	"github.com/loteran/arctis-sound-manager/go/internal/sonarrt"
	"github.com/loteran/arctis-sound-manager/go/internal/svc"
)

// RunResult is a finished subprocess.run (capture_output=True, text=True).
type RunResult struct {
	Code   int
	Stdout string
}

// ErrNotFound / ErrTimeout are what Run returns where Python raises
// FileNotFoundError / subprocess.TimeoutExpired.
var (
	ErrNotFound = errors.New("command not found")
	ErrTimeout  = errors.New("command timed out")
)

// System is every piece of the machine the checker looks at. Zero fields
// are filled with the real implementation by New (or lazily).
type System struct {
	// Run is subprocess.run(argv, capture_output=True, timeout=…). An error
	// is a Python exception (could not start, timed out); a non-zero exit
	// is not an error.
	Run func(argv []string, timeout time.Duration) (RunResult, error)
	// Which is shutil.which ("" = not found).
	Which func(name string) string
	// ReadFile / Stat / Glob are the filesystem (os.ReadFile, os.Stat
	// following symlinks, filepath.Glob).
	ReadFile func(path string) ([]byte, error)
	Stat     func(path string) (fs.FileInfo, error)
	Glob     func(pattern string) ([]string, error)
	// LookupEnv is os.environ.get.
	LookupEnv func(key string) (string, bool)
	// Getuid is os.getuid.
	Getuid func() int
	// Home is Path.home().
	Home string
	// OSRelease is the /etc/os-release path.
	OSRelease string
	// LadspaDirs is _LADSPA_DIRS (nil = sonarrt.DefaultLadspaDirs).
	LadspaDirs []string
	// DockerEnv is the /.dockerenv probe of _detect_container_env.
	DockerEnv string
	// DetectInit is init_system.detect_init ("systemd"/"dinit"/"unknown").
	DetectInit func() string
	// ClipsEnabled is clips_enabled() (GeneralSettings.clips_enabled).
	ClipsEnabled func() bool
	// UdevRulesValid is udev_checker.is_udev_rules_valid. Inject the Go
	// udevcheck port here; nil falls back to asking the Python package.
	UdevRulesValid func() bool
	// CanImport is _can_import(module) for the daemon's interpreter.
	CanImport func(module string) bool
	// LibusbLoadable is _libusb_loadable (ctypes LoadLibrary).
	LibusbLoadable func() bool
	// Python is the interpreter the Python-only checks ask ("python3").
	Python string
	// Machine is platform.machine().
	Machine string
	// Download fetches the pinned DeepFilterNet build (HTTPS GET).
	Download func(url string) ([]byte, error)
	Log      *slog.Logger

	once    sync.Once
	plug    *sonarrt.Plugins
	initMu  sync.Mutex
	initVal string
}

// New is a System wired to the real machine.
func New(log *slog.Logger) *System {
	s := &System{Log: log}
	s.fill()
	return s
}

func (s *System) fill() {
	s.once.Do(func() {
		if s.Log == nil {
			s.Log = slog.New(slog.NewTextHandler(io.Discard, nil))
		}
		if s.Run == nil {
			s.Run = ExecRun
		}
		if s.Which == nil {
			s.Which = func(n string) string {
				p, err := exec.LookPath(n)
				if err != nil {
					return ""
				}
				return p
			}
		}
		if s.ReadFile == nil {
			s.ReadFile = os.ReadFile
		}
		if s.Stat == nil {
			s.Stat = os.Stat
		}
		if s.Glob == nil {
			s.Glob = filepath.Glob
		}
		if s.LookupEnv == nil {
			s.LookupEnv = os.LookupEnv
		}
		if s.Getuid == nil {
			s.Getuid = os.Getuid
		}
		if s.Home == "" {
			s.Home, _ = os.UserHomeDir()
		}
		if s.OSRelease == "" {
			s.OSRelease = "/etc/os-release"
		}
		if s.LadspaDirs == nil {
			s.LadspaDirs = append([]string(nil), sonarrt.DefaultLadspaDirs...)
		}
		if s.DockerEnv == "" {
			s.DockerEnv = "/.dockerenv"
		}
		if s.Python == "" {
			s.Python = "python3"
		}
		if s.DetectInit == nil {
			s.DetectInit = func() string { // lru_cache'd in Python
				s.initMu.Lock()
				defer s.initMu.Unlock()
				if s.initVal == "" {
					s.initVal = svc.DetectInit(s.Which)
				}
				return s.initVal
			}
		}
		if s.ClipsEnabled == nil {
			s.ClipsEnabled = func() bool {
				g := general.Load(s.Log, hrir.Valid)
				return pyfmt.Truthy(g.Get("clips_enabled"))
			}
		}
		if s.UdevRulesValid == nil {
			s.UdevRulesValid = udevcheck.Valid
		}
		if s.CanImport == nil {
			s.CanImport = func(module string) bool {
				r, err := s.Run([]string{s.Python, "-c", canImportScript, module}, 15*time.Second)
				return err == nil && r.Code == 0
			}
		}
		if s.LibusbLoadable == nil {
			s.LibusbLoadable = func() bool {
				r, err := s.Run([]string{s.Python, "-c",
					"import ctypes\nctypes.cdll.LoadLibrary('libusb-1.0.so.0')"}, 15*time.Second)
				return err == nil && r.Code == 0
			}
		}
		if s.Machine == "" {
			var u unix.Utsname
			if unix.Uname(&u) == nil {
				s.Machine = unix.ByteSliceToString(u.Machine[:])
			}
		}
		if s.Download == nil {
			s.Download = httpDownload
		}
		s.plug = &sonarrt.Plugins{
			Home:       s.Home,
			LookupEnv:  s.LookupEnv,
			DockerEnv:  s.DockerEnv,
			SystemDirs: s.LadspaDirs,
			Run:        plRunner{s},
			Which:      s.Which,
			Log:        s.Log,
		}
	})
}

// canImportScript is _can_import: importlib.util.find_spec, never a real
// import (PySide6 etc. allocate resources at import time).
const canImportScript = "import importlib.util, sys\n" +
	"try:\n    ok = importlib.util.find_spec(sys.argv[1]) is not None\n" +
	"except (ImportError, ValueError):\n    ok = False\n" +
	"sys.exit(0 if ok else 1)"

// plRunner hands System.Run to sonarrt.Plugins.
type plRunner struct{ s *System }

func (r plRunner) Run(c pw.Cmd) (pw.Result, error) {
	res, err := r.s.Run(c.Argv, c.Timeout)
	return pw.Result{Code: res.Code, Stdout: []byte(res.Stdout)}, err
}
func (r plRunner) LookPath(n string) bool { return r.s.Which(n) != "" }

// ExecRun is the real Run.
func ExecRun(argv []string, timeout time.Duration) (RunResult, error) {
	if len(argv) == 0 {
		return RunResult{}, ErrNotFound
	}
	ctx := context.Background()
	if timeout > 0 {
		var cancel context.CancelFunc
		ctx, cancel = context.WithTimeout(ctx, timeout)
		defer cancel()
	}
	cmd := exec.CommandContext(ctx, argv[0], argv[1:]...)
	var out strings.Builder
	cmd.Stdout = &out
	cmd.Stderr = io.Discard
	err := cmd.Run()
	if ctx.Err() == context.DeadlineExceeded {
		return RunResult{}, ErrTimeout
	}
	if err != nil {
		var ee *exec.ExitError
		if errors.As(err, &ee) {
			return RunResult{Code: ee.ExitCode(), Stdout: out.String()}, nil
		}
		return RunResult{}, ErrNotFound
	}
	return RunResult{Code: 0, Stdout: out.String()}, nil
}

func httpDownload(url string) ([]byte, error) {
	ctx, cancel := context.WithTimeout(context.Background(), 120*time.Second)
	defer cancel()
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, url, nil)
	if err != nil {
		return nil, err
	}
	req.Header.Set("User-Agent", "arctis-sound-manager")
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	if resp.StatusCode/100 != 2 {
		return nil, errors.New("HTTP " + resp.Status)
	}
	return io.ReadAll(resp.Body)
}

func (s *System) which(n string) bool { s.fill(); return s.Which(n) != "" }

func (s *System) env(k string) string {
	s.fill()
	v, _ := s.LookupEnv(k)
	return v
}

func (s *System) exists(p string) bool {
	_, err := s.Stat(p)
	return err == nil
}

func (s *System) plugins() *sonarrt.Plugins { s.fill(); return s.plug }
