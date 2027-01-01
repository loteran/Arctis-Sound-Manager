// Package svc is service_control.py: the one place ASM starts, stops,
// restarts, enables or queries a service, under systemd --user or dinit.
//
// Everything that touches the system is a field of Controller (init
// detection, PATH lookup, command execution, detached spawn, clocks, the
// reconfig window and filter-chain quiesce hooks), so the decisions and the
// exact argv can be tested with fakes. New() wires the real implementations.
package svc

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"io/fs"
	"log/slog"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync"
	"syscall"
	"time"

	"github.com/loteran/arctis-sound-manager/go/internal/pyfmt"
	"golang.org/x/sys/unix"
)

// Init systems detect_init can answer.
const (
	Systemd = "systemd"
	Dinit   = "dinit"
	Unknown = "unknown"
)

// serviceMap is _SERVICE_MAP: logical name -> real name per init ("" = none).
var serviceMap = map[string]map[string]string{
	"pipewire":            {Systemd: "pipewire", Dinit: "pipewire"},
	"wireplumber":         {Systemd: "wireplumber", Dinit: "wireplumber"},
	"pipewire-pulse":      {Systemd: "pipewire-pulse", Dinit: "pipewire-pulse"},
	"filter-chain":        {Systemd: "filter-chain", Dinit: "pipewire-filter-chain"},
	"arctis-manager":      {Systemd: "arctis-manager", Dinit: "arctis-manager"},
	"arctis-video-router": {Systemd: "arctis-video-router", Dinit: "arctis-video-router"},
	"arctis-stream-guard": {Systemd: "arctis-stream-guard", Dinit: "arctis-stream-guard"},
	"arctis-gui":          {Systemd: "app-ArctisManager", Dinit: ""},
}

// Resolve is _resolve: the real service name for init, logical names not in
// the map passing through, "" meaning "not applicable on this init".
func Resolve(logical, init string) string {
	entry, ok := serviceMap[logical]
	if !ok {
		return logical
	}
	return entry[init]
}

// graphRebuilding: restarting any of these opens the reconfig window.
var graphRebuilding = map[string]bool{
	"filter-chain": true, "pipewire": true, "pipewire-pulse": true,
	"wireplumber": true, "arctis-manager": true,
}

// Filter-chain restart coalescing (#233).
const (
	FCLockName         = "asm-filter-chain-restart.lock"
	FCStampName        = "asm-filter-chain-restart.stamp"
	FCCoalesceWindow   = 300 * time.Millisecond
	FCMinIntervalS     = 2.0
	IsActiveTimeout    = 5 * time.Second
	RunRawTimeout      = 10 * time.Second
	DefaultDetachDelay = 1.0
)

// Errors a Runner reports, mirroring the exceptions service_control catches.
var (
	ErrNotFound = errors.New("executable not found") // FileNotFoundError
	ErrTimeout  = errors.New("timed out")            // subprocess.TimeoutExpired
)

// Cmd is one subprocess.run call. Argv[0] is already resolved to an absolute
// path (see Controller.absExe). Timeout 0 means none.
type Cmd struct {
	Argv    []string
	Timeout time.Duration
	Capture bool
}

// Result is a CompletedProcess.
type Result struct {
	RC     int
	Stdout string
	Stderr string
}

// Controller holds the injectable system access. Zero-valued function fields
// are filled by New().
type Controller struct {
	// DetectInit is init_system.detect_init (cached by the caller if wanted).
	DetectInit func() string
	// LookPath is shutil.which: "" when absent.
	LookPath func(name string) string
	// Run executes a command. A missing binary must return ErrNotFound, a
	// timeout ErrTimeout, any other OS failure another error. A non-zero
	// exit is a Result with RC != 0 and a nil error.
	Run func(Cmd) (Result, error)
	// Spawn starts a fire-and-forget child in a new session, stdio to
	// /dev/null (subprocess.Popen(..., start_new_session=True)).
	Spawn func(argv []string) error
	// Wall is time.time(); Sleep is time.sleep.
	Wall  func() float64
	Sleep func(time.Duration)
	// RuntimeDir is where the coalescing lock/stamp live ($XDG_RUNTIME_DIR
	// or /tmp).
	RuntimeDir string
	// CoalesceWindow is _FC_COALESCE_WINDOW_S.
	CoalesceWindow time.Duration
	// BeginReconfig is audio_reconfig.begin (optional; nil = skip). Supplied
	// by the orchestrator.
	BeginReconfig func() error
	// QuiesceFilterChain is pw_utils.quiesce_filter_chain (optional; nil =
	// skip). Supplied by the orchestrator from go/internal/pw.
	QuiesceFilterChain func() error
	// DinitEnabled is init_system.is_dinit_service_enabled. New() supplies a
	// port of it.
	DinitEnabled func(svc string) bool
	Log          *slog.Logger

	// shouldRestartFC overrides _should_restart_filter_chain_now (tests).
	shouldRestartFC func() (bool, error)

	mu       sync.Mutex
	absCache map[string]string
}

// New returns a Controller wired to the real system.
func New(log *slog.Logger) *Controller {
	c := &Controller{Log: log}
	c.fill()
	return c
}

func (c *Controller) fill() {
	if c.Log == nil {
		c.Log = slog.Default()
	}
	if c.LookPath == nil {
		c.LookPath = func(name string) string {
			p, err := exec.LookPath(name)
			if err != nil {
				return ""
			}
			if abs, err := filepath.Abs(p); err == nil {
				return abs
			}
			return p
		}
	}
	if c.DetectInit == nil {
		var once sync.Once
		var init string
		c.DetectInit = func() string {
			once.Do(func() { init = DetectInit(c.LookPath) })
			return init
		}
	}
	if c.Run == nil {
		c.Run = ExecRun
	}
	if c.Spawn == nil {
		c.Spawn = ExecSpawn
	}
	if c.Wall == nil {
		c.Wall = func() float64 { return float64(time.Now().UnixNano()) / 1e9 }
	}
	if c.Sleep == nil {
		c.Sleep = time.Sleep
	}
	if c.RuntimeDir == "" {
		c.RuntimeDir = os.Getenv("XDG_RUNTIME_DIR")
		if c.RuntimeDir == "" {
			c.RuntimeDir = "/tmp"
		}
	}
	if c.CoalesceWindow == 0 {
		c.CoalesceWindow = FCCoalesceWindow
	}
	if c.DinitEnabled == nil {
		c.DinitEnabled = func(s string) bool { return DinitServiceEnabled(defaultDinitDirs(), s) }
	}
}

// DetectInit is init_system.detect_init (uncached).
func DetectInit(lookPath func(string) string) string {
	if b, err := os.ReadFile("/proc/1/comm"); err == nil {
		switch strings.TrimSpace(string(b)) {
		case "dinit":
			return Dinit
		case "systemd":
			return Systemd
		}
	}
	if lookPath("dinitctl") != "" && lookPath("systemctl") == "" {
		return Dinit
	}
	if lookPath("systemctl") != "" {
		return Systemd
	}
	return Unknown
}

func defaultDinitDirs() []string {
	home, _ := os.UserHomeDir()
	return []string{filepath.Join(home, ".config", "dinit.d"), "/etc/dinit.d", "/usr/lib/dinit.d"}
}

// DinitServiceEnabled is init_system.is_dinit_service_enabled over dirs.
func DinitServiceEnabled(dirs []string, svc string) bool {
	for _, base := range dirs {
		if st, err := os.Stat(base); err != nil || !st.IsDir() {
			continue
		}
		matches, _ := filepath.Glob(filepath.Join(base, "*.waits-for.d"))
		for _, wfd := range matches {
			if _, err := os.Stat(filepath.Join(wfd, svc)); err == nil {
				return true
			}
		}
		if _, err := os.Stat(filepath.Join(base, "boot.d", svc)); err == nil {
			return true
		}
	}
	return false
}

// ExecRun is the real Runner (subprocess.run with close_fds=False).
func ExecRun(cmd Cmd) (Result, error) {
	ctx := context.Background()
	if cmd.Timeout > 0 {
		var cancel context.CancelFunc
		ctx, cancel = context.WithTimeout(ctx, cmd.Timeout)
		defer cancel()
	}
	x := exec.CommandContext(ctx, cmd.Argv[0], cmd.Argv[1:]...)
	var out, errb bytes.Buffer
	if cmd.Capture {
		x.Stdout, x.Stderr = &out, &errb
	} else {
		x.Stdout, x.Stderr = os.Stdout, os.Stderr
	}
	err := x.Run()
	res := Result{Stdout: out.String(), Stderr: errb.String()}
	if ctx.Err() == context.DeadlineExceeded {
		return res, ErrTimeout
	}
	var ee *exec.ExitError
	switch {
	case err == nil:
		return res, nil
	case errors.As(err, &ee):
		res.RC = ee.ExitCode()
		return res, nil
	case errors.Is(err, exec.ErrNotFound), errors.Is(err, fs.ErrNotExist):
		return res, fmt.Errorf("%w: %v", ErrNotFound, err)
	}
	return res, err
}

// ExecSpawn is the real detached spawn.
func ExecSpawn(argv []string) error {
	x := exec.Command(argv[0], argv[1:]...)
	x.SysProcAttr = &syscall.SysProcAttr{Setsid: true}
	if err := x.Start(); err != nil {
		return err
	}
	go x.Wait() //nolint:errcheck // reap
	return nil
}

func (c *Controller) absExe(name string) string {
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.absCache == nil {
		c.absCache = map[string]string{}
	}
	if p, ok := c.absCache[name]; ok {
		return p
	}
	p := c.LookPath(name)
	if p == "" {
		p = name
	}
	c.absCache[name] = p
	return p
}

func (c *Controller) withAbs(argv []string) []string {
	out := append([]string{c.absExe(argv[0])}, argv[1:]...)
	return out
}

// ManagerAvailable is manager_available.
func (c *Controller) ManagerAvailable() bool {
	switch c.DetectInit() {
	case Dinit:
		return c.LookPath("dinitctl") != ""
	case Systemd:
		return c.LookPath("systemctl") != ""
	}
	return false
}

// run is _run.
func (c *Controller) run(argv []string, timeout time.Duration, capture bool) bool {
	res, err := c.Run(Cmd{Argv: c.withAbs(argv), Timeout: timeout, Capture: capture})
	joined := strings.Join(argv, " ")
	switch {
	case errors.Is(err, ErrNotFound):
		c.Log.Warn(fmt.Sprintf("service_control: %s not found — skipping %s", argv[0], joined))
		return false
	case errors.Is(err, ErrTimeout):
		c.Log.Warn(fmt.Sprintf("service_control: %s timed out", joined))
		return false
	case err != nil:
		c.Log.Warn(fmt.Sprintf("service_control: %s errored: %v", joined, err))
		return false
	}
	if res.RC != 0 {
		c.Log.Warn(fmt.Sprintf("service_control: %s failed (rc=%d) %s", joined, res.RC, strings.TrimSpace(res.Stderr)))
		return false
	}
	return true
}

// RunRaw is run_raw: a literal command, captured; nil on missing binary,
// timeout or OS error. timeout 0 = none (Python's default is 10s:
// RunRawTimeout).
func (c *Controller) RunRaw(argv []string, timeout time.Duration) *Result {
	res, err := c.Run(Cmd{Argv: c.withAbs(argv), Timeout: timeout, Capture: true})
	if err != nil {
		c.Log.Warn(fmt.Sprintf("service_control: run_raw(%s) failed: %v", strings.Join(argv, " "), err))
		return nil
	}
	return &res
}

func (c *Controller) action(verb string, services []string, timeout time.Duration, capture bool) bool {
	init := c.DetectInit()
	if init == Unknown || !c.ManagerAvailable() {
		c.Log.Warn(fmt.Sprintf("service_control: no usable init manager — skipping %s %s", verb, strings.Join(services, " ")))
		return false
	}
	var real []string
	for _, s := range services {
		if r := Resolve(s, init); r != "" {
			real = append(real, r)
		}
	}
	if len(real) == 0 {
		return true
	}
	if init == Systemd {
		return c.run(append([]string{"systemctl", "--user", verb}, real...), timeout, capture)
	}
	ok := true
	for _, s := range real {
		ok = c.run([]string{"dinitctl", verb, s}, timeout, capture) && ok
	}
	return ok
}

// Opts are restart/start/stop's keyword arguments.
type Opts struct {
	Timeout time.Duration // 0 = None
	Capture bool
	Force   bool // restart only
}

// Restart is restart(): opens the reconfig window for graph-rebuilding
// services, coalesces a standalone filter-chain restart (unless Force),
// quiesces filter-chain first, then restarts.
func (c *Controller) Restart(o Opts, services ...string) bool {
	for _, s := range services {
		if graphRebuilding[s] {
			if c.BeginReconfig != nil {
				if err := c.BeginReconfig(); err != nil {
					c.Log.Warn(fmt.Sprintf("service_control: could not open the reconfig window: %v", err))
				}
			}
			break
		}
	}
	if len(services) == 1 && services[0] == "filter-chain" && c.ManagerAvailable() && !o.Force {
		should := c.shouldRestartFC
		if should == nil {
			should = c.ShouldRestartFilterChainNow
		}
		ok, err := should()
		if err != nil {
			c.Log.Warn(fmt.Sprintf("service_control: filter-chain coalescing check failed: %v", err))
		} else if !ok {
			c.Log.Info("service_control: filter-chain restart absorbed by a concurrent/recent one (#233)")
			return true
		}
	}
	hasFC := false
	for _, s := range services {
		if s == "filter-chain" {
			hasFC = true
		}
	}
	if hasFC && c.ManagerAvailable() && c.QuiesceFilterChain != nil {
		if err := c.QuiesceFilterChain(); err != nil {
			c.Log.Warn(fmt.Sprintf("service_control: could not quiesce filter-chain: %v", err))
		}
	}
	return c.action("restart", services, o.Timeout, o.Capture)
}

// Start is start().
func (c *Controller) Start(o Opts, services ...string) bool {
	return c.action("start", services, o.Timeout, o.Capture)
}

// Stop is stop().
func (c *Controller) Stop(o Opts, services ...string) bool {
	return c.action("stop", services, o.Timeout, o.Capture)
}

// Enable is enable().
func (c *Controller) Enable(service string, now bool) bool {
	init := c.DetectInit()
	if init == Unknown || !c.ManagerAvailable() {
		c.Log.Warn("service_control: no usable init manager — skipping enable " + service)
		return false
	}
	real := Resolve(service, init)
	if real == "" {
		return true
	}
	if init == Systemd {
		if now {
			return c.run([]string{"systemctl", "--user", "enable", "--now", real}, 0, true)
		}
		return c.run([]string{"systemctl", "--user", "enable", real}, 0, true)
	}
	ok := c.run([]string{"dinitctl", "enable", real}, 0, true)
	if now {
		ok = c.run([]string{"dinitctl", "start", real}, 0, true) && ok
	}
	return ok
}

// Disable is disable().
func (c *Controller) Disable(service string) bool {
	init := c.DetectInit()
	if init == Unknown || !c.ManagerAvailable() {
		return false
	}
	real := Resolve(service, init)
	if real == "" {
		return true
	}
	if init == Systemd {
		return c.run([]string{"systemctl", "--user", "disable", real}, 0, true)
	}
	return c.run([]string{"dinitctl", "disable", real}, 0, true)
}

// IsActive is is_active().
func (c *Controller) IsActive(service string) bool {
	init := c.DetectInit()
	if !c.ManagerAvailable() {
		return false
	}
	real := Resolve(service, init)
	if real == "" {
		return false
	}
	var argv []string
	if init == Systemd {
		argv = []string{c.absExe("systemctl"), "--user", "is-active", real}
	} else {
		argv = []string{c.absExe("dinitctl"), "status", real}
	}
	res, err := c.Run(Cmd{Argv: argv, Timeout: IsActiveTimeout, Capture: true})
	if err != nil {
		if errors.Is(err, ErrTimeout) {
			c.Log.Warn(fmt.Sprintf("service_control: is_active(%s) timed out", service))
		}
		return false
	}
	if init == Systemd {
		return pyfmt.Strip(res.Stdout) == "active"
	}
	return strings.Contains(res.Stdout, "STARTED")
}

// IsEnabled is is_enabled().
func (c *Controller) IsEnabled(service string) bool {
	init := c.DetectInit()
	if !c.ManagerAvailable() {
		return false
	}
	real := Resolve(service, init)
	if real == "" {
		return false
	}
	if init == Systemd {
		res, err := c.Run(Cmd{Argv: []string{c.absExe("systemctl"), "--user", "is-enabled", real},
			Timeout: IsActiveTimeout, Capture: true})
		if err != nil {
			if errors.Is(err, ErrTimeout) {
				c.Log.Warn(fmt.Sprintf("service_control: is_enabled(%s) timed out", service))
			}
			return false
		}
		return pyfmt.Strip(res.Stdout) == "enabled"
	}
	return c.DinitEnabled(real)
}

// DaemonReload is daemon_reload().
func (c *Controller) DaemonReload() bool {
	if c.DetectInit() != Systemd || c.LookPath("systemctl") == "" {
		return true
	}
	return c.run([]string{"systemctl", "--user", "daemon-reload"}, 0, true)
}

// NRestarts is nrestarts(): (n, true), or (0, false) for Python's None.
func (c *Controller) NRestarts(service string) (int, bool) {
	if c.DetectInit() != Systemd || c.LookPath("systemctl") == "" {
		return 0, false
	}
	real := Resolve(service, Systemd)
	if real == "" {
		return 0, false
	}
	res, err := c.Run(Cmd{Argv: []string{c.absExe("systemctl"), "--user", "show", real, "-p", "NRestarts"},
		Timeout: IsActiveTimeout, Capture: true})
	if err != nil {
		c.Log.Debug(fmt.Sprintf("service_control: NRestarts(%s) query failed: %v", service, err))
		return 0, false
	}
	for _, line := range pyfmt.Splitlines(res.Stdout) {
		if strings.HasPrefix(line, "NRestarts=") {
			n, ok := pyfmt.Int(strings.SplitN(line, "=", 2)[1])
			if !ok {
				c.Log.Debug(fmt.Sprintf("service_control: NRestarts(%s) query failed: invalid literal", service))
			}
			return n, ok
		}
	}
	return 0, false
}

// DetachedArgv is the argv restart_detached spawns, or nil when it would
// spawn nothing (no init manager, nothing applicable).
func (c *Controller) DetachedArgv(delay float64, services ...string) []string {
	init := c.DetectInit()
	if init == Unknown || !c.ManagerAvailable() {
		return nil
	}
	var real []string
	for _, s := range services {
		if r := Resolve(s, init); r != "" {
			real = append(real, r)
		}
	}
	if len(real) == 0 {
		return nil
	}
	var inner string
	if init == Systemd {
		inner = fmt.Sprintf("sleep %s && systemctl --user restart %s", pyfmt.Float(delay), strings.Join(real, " "))
	} else {
		parts := make([]string, len(real))
		for i, s := range real {
			parts[i] = "dinitctl restart " + s
		}
		inner = fmt.Sprintf("sleep %s && %s", pyfmt.Float(delay), strings.Join(parts, " && "))
	}
	return []string{"sh", "-c", inner}
}

// RestartDetached is restart_detached(): fire-and-forget restart from a
// child that outlives the caller. Python's default delay is 1.0.
func (c *Controller) RestartDetached(delay float64, services ...string) {
	argv := c.DetachedArgv(delay, services...)
	if argv == nil {
		if init := c.DetectInit(); init == Unknown || !c.ManagerAvailable() {
			c.Log.Warn("service_control: no usable init manager — skipping detached restart")
		}
		return
	}
	if err := c.Spawn(argv); err != nil {
		c.Log.Warn(fmt.Sprintf("service_control: detached restart failed: %v", err))
	}
}

// ShouldRestartFilterChainNow is _should_restart_filter_chain_now: the
// cross-process flock + stamp debounce. A non-nil error means the Python
// would have raised out of it (Restart then proceeds).
func (c *Controller) ShouldRestartFilterChainNow() (bool, error) {
	lockPath := filepath.Join(c.RuntimeDir, FCLockName)
	stampPath := filepath.Join(c.RuntimeDir, FCStampName)
	if err := os.MkdirAll(c.RuntimeDir, 0o777); err != nil {
		c.Log.Warn(fmt.Sprintf("service_control: could not open filter-chain coalescing lock: %v", err))
		return true, nil
	}
	fd, err := unix.Open(lockPath, unix.O_CREAT|unix.O_RDWR|unix.O_CLOEXEC, 0o600)
	if err != nil {
		c.Log.Warn(fmt.Sprintf("service_control: could not open filter-chain coalescing lock: %v", err))
		return true, nil
	}
	defer unix.Close(fd)
	if err := unix.Flock(fd, unix.LOCK_EX|unix.LOCK_NB); err != nil {
		return false, nil
	}
	defer unix.Flock(fd, unix.LOCK_UN) //nolint:errcheck
	last := 0.0
	if b, err := os.ReadFile(stampPath); err == nil {
		if f, ok := pyfmt.ParseFloat(string(b)); ok {
			last = f
		}
	}
	if c.Wall()-last < FCMinIntervalS {
		return false, nil
	}
	c.Sleep(c.CoalesceWindow)
	if err := os.WriteFile(stampPath, []byte(pyfmt.Float(c.Wall())), 0o666); err != nil {
		c.Log.Debug(fmt.Sprintf("service_control: could not update filter-chain restart stamp: %v", err))
	}
	return true, nil
}
