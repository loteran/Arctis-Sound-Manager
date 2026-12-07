// Package setup is scripts/setup.py (asm-setup): the per-user post-install
// step. It deploys the PipeWire filter-chain confs, tidies the device
// profile overrides, installs the default HRIR, writes the desktop entry and
// udev rules through asm-cli, and enables the services (systemd --user or
// dinit) plus the GUI autostart.
//
// Everything that touches the machine is a field of Env — commands, PATH,
// init system, environment, sleeps, the udev check and the filesystem
// outside $HOME (through a Root prefix) — so tests replay the real Python
// against a temporary home with fake commands. Default() wires the real
// system.
package setup

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"log/slog"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"syscall"
	"time"
	"unicode/utf8"

	"gopkg.in/yaml.v3"

	"github.com/loteran/arctis-sound-manager/go/internal/assets"
	"github.com/loteran/arctis-sound-manager/go/internal/autostart"
	"github.com/loteran/arctis-sound-manager/go/internal/devoverride"
	"github.com/loteran/arctis-sound-manager/go/internal/profile"
	"github.com/loteran/arctis-sound-manager/go/internal/pyfmt"
	"github.com/loteran/arctis-sound-manager/go/internal/svc"
	"github.com/loteran/arctis-sound-manager/go/internal/udevcheck"
)

// HRIRURL is _HRIR_URL.
const HRIRURL = "https://raw.githubusercontent.com/loteran/Arctis-Sound-Manager/main/hrir/EAC_Default.wav"

// ShareDir is _SHARE_DIR.
const ShareDir = "/usr/share/arctis-sound-manager"

const dinitFilterChainTemplate = `type = process
command = /usr/bin/pipewire -c {fc_conf}
restart = true
# Adjust depends-on if PipeWire has a different service name on your distro.
depends-on = pipewire
logfile = /tmp/pipewire-filter-chain.log
`

const dinitArctisManager = `type = process
command = {asm_daemon}
restart = true
# Adjust depends-on if PipeWire has a different service name on your distro.
depends-on = pipewire
logfile = /tmp/arctis-manager.log
`

const dinitArctisVideoRouter = `type = process
command = {asm_router}
restart = true
depends-on = arctis-manager
logfile = /tmp/arctis-video-router.log
`

const dinitArctisStreamGuard = `type = process
command = {asm_stream_guard}
restart = true
depends-on = arctis-manager
logfile = /tmp/arctis-stream-guard.log
`

const dinitUserBootTemplate = `type = internal
waits-for.d = boot.d
`

// FilterChainService is _FILTER_CHAIN_SERVICE.
const FilterChainService = `[Unit]
Description=PipeWire filter-chain
Documentation=https://gitlab.freedesktop.org/pipewire/pipewire/-/wikis/Filter-Chain
After=pipewire.service
Requires=pipewire.service

[Service]
Type=simple
# A systemd user unit inherits none of the shell's environment, so PipeWire
# searches only its built-in LADSPA directories. ASM stages plugins the host
# may not have into ~/.ladspa (issue #100) and writes their absolute path into
# the generated conf. PipeWire 1.6.8 loads an absolute path directly, but a
# reporter on PipeWire 1.6.4 (issue #203) had it resolved as a *name* against
# the built-in directories instead — the plugin was never found, the
# filter-chain module carries ` + "`nofail`" + `, and HeSuVi silently never appeared:
# the channels then pointed node.target at a node that did not exist, which is
# audio that stops half a second in. Naming the directory here makes both
# lookups succeed, on every version.
Environment=LADSPA_PATH=%h/.ladspa:/usr/lib64/ladspa:/usr/lib/ladspa:/usr/lib
ExecStart=/usr/bin/pipewire -c filter-chain.conf
Restart=on-failure

[Install]
WantedBy=pipewire-session-manager.service
`

// UnitVersion is _UNIT_VERSION.
const UnitVersion = 2

var (
	unitVersionMarker = fmt.Sprintf("# ASM-UNIT-VERSION: %d", UnitVersion)
	unitVersionRE     = regexp.MustCompile(`(?m)^\s*#\s*ASM-UNIT-VERSION:\s*(\d+)\s*$`)
)

const guiServiceName = "arctis-gui.service"

// Env is the system as setup.py sees it.
type Env struct {
	// Home is Path.home().
	Home string
	// XDGConfig is constants._XDG_CONFIG ($XDG_CONFIG_HOME or ~/.config);
	// HOME_CONFIG_FOLDER lives under it.
	XDGConfig string
	// Root prefixes every absolute path outside Home ("" = the real "/");
	// printed and written paths stay the logical ones.
	Root string
	// PackagedDevices is SRC_CONFIG_FOLDER (a real path, not under Root).
	PackagedDevices string
	// HRIRAssets is the bundled hrir_assets folder (real path; "" = none).
	HRIRAssets string
	// Euid is os.geteuid().
	Euid int
	// Which is shutil.which ("" when absent).
	Which func(string) string
	// Lookup is os.environ.get (the autostart backends read it).
	Lookup func(string) (string, bool)
	// DetectInit is init_system.detect_init.
	DetectInit func() string
	// Run is subprocess.run. A missing binary is svc.ErrNotFound, a timeout
	// svc.ErrTimeout; any other error is an OSError. Capture=false inherits
	// stdout/stderr.
	Run func(svc.Cmd) (svc.Result, error)
	// Sleep is time.sleep.
	Sleep func(time.Duration)
	// UdevValid is udev_checker.is_udev_rules_valid.
	UdevValid func() bool
	// ExpectedPIDs is udev_checker._expected_pids (product ids only).
	ExpectedPIDs func() []int
	// PythonExe stands for sys.executable in the asm-cli fallback.
	PythonExe string
	Out, Err  io.Writer

	sc *svc.Controller
	as *autostart.Env
}

// Default is the real system.
func Default() *Env {
	home, _ := os.UserHomeDir()
	xdg := os.Getenv("XDG_CONFIG_HOME")
	if xdg == "" {
		xdg = filepath.Join(home, ".config")
	}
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
	py := which("python3")
	if py == "" {
		py = "python3"
	}
	e := &Env{
		Home: home, XDGConfig: xdg,
		PackagedDevices: assets.Devices(),
		HRIRAssets:      assets.Dir("ASM_HRIR_DIR", "hrir_assets"),
		Euid:            os.Geteuid(),
		Which:           which,
		Lookup:          os.LookupEnv,
		Run:             svc.ExecRun,
		Sleep:           time.Sleep,
		UdevValid:       udevcheck.Valid,
		ExpectedPIDs:    defaultExpectedPIDs,
		PythonExe:       py,
		Out:             os.Stdout,
		Err:             os.Stderr,
	}
	var once bool
	var init string
	e.DetectInit = func() string {
		if !once {
			once, init = true, svc.DetectInit(which)
		}
		return init
	}
	return e
}

// defaultExpectedPIDs is _expected_pids over the packaged + user profiles
// (product ids and charging-case product ids).
func defaultExpectedPIDs() []int {
	profiles, _ := profile.LoadAll(profile.DefaultDirs(assets.Devices()))
	var out []int
	for _, p := range profiles {
		out = append(out, p.ProductIDs...)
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

// ── plumbing ──────────────────────────────────────────────────────────────

// crash is an exception setup.py does not catch: Python prints a traceback
// and exits 1.
type crash struct{ err error }

func raise(err error) { panic(crash{err}) }

func must(err error) {
	if err != nil {
		raise(err)
	}
}

// msgHandler is logging's lastResort handler: WARNING and up, message only,
// on stderr.
type msgHandler struct{ w io.Writer }

func (h msgHandler) Enabled(_ context.Context, l slog.Level) bool { return l >= slog.LevelWarn }
func (h msgHandler) Handle(_ context.Context, r slog.Record) error {
	_, err := fmt.Fprintln(h.w, r.Message)
	return err
}
func (h msgHandler) WithAttrs([]slog.Attr) slog.Handler { return h }
func (h msgHandler) WithGroup(string) slog.Handler      { return h }

func (e *Env) wire() {
	if e.Out == nil {
		e.Out = io.Discard
	}
	if e.Err == nil {
		e.Err = io.Discard
	}
	log := slog.New(msgHandler{e.Err})
	dinitDirs := []string{e.dinitFolder(), e.p("/etc/dinit.d"), e.p("/usr/lib/dinit.d")}
	dinitEnabled := func(s string) bool { return svc.DinitServiceEnabled(dinitDirs, s) }
	e.sc = &svc.Controller{
		DetectInit:   e.DetectInit,
		LookPath:     e.Which,
		Run:          e.Run,
		Sleep:        e.Sleep,
		Spawn:        func([]string) error { return errors.New("spawn not used by asm-setup") },
		DinitEnabled: dinitEnabled,
		RuntimeDir:   os.TempDir(),
		Log:          log,
	}
	e.as = &autostart.Env{
		Home: e.Home, Which: e.Which, Lookup: e.Lookup, DetectInit: e.DetectInit,
		DinitEnabled: dinitEnabled, SC: e.sc, Log: log,
		SystemdUserAvailable: func() bool {
			if e.Which("systemctl") == "" {
				return false
			}
			_, err := e.Run(svc.Cmd{Argv: []string{"systemctl", "--user", "is-system-running"},
				Timeout: 2 * time.Second, Capture: true})
			return err == nil
		},
	}
}

func (e *Env) printf(format string, a ...any) { fmt.Fprintf(e.Out, format, a...) }
func (e *Env) println(s string)               { fmt.Fprintln(e.Out, s) }

// p maps a logical path to the filesystem (Root for paths outside Home).
func (e *Env) p(path string) string {
	if e.Root == "" || !filepath.IsAbs(path) || path == e.Home || strings.HasPrefix(path, e.Home+"/") {
		return path
	}
	return e.Root + path
}

func (e *Env) exists(path string) bool { _, err := os.Stat(e.p(path)); return err == nil }

func (e *Env) isDir(path string) bool {
	st, err := os.Stat(e.p(path))
	return err == nil && st.IsDir()
}

// pyErr formats an OSError like str(exc): "[Errno 2] No such file or
// directory: 'path'".
func (e *Env) pyErr(err error) string {
	var pe *fs.PathError
	var no syscall.Errno
	if errors.As(err, &pe) && errors.As(pe.Err, &no) {
		msg := no.Error()
		if msg != "" {
			msg = strings.ToUpper(msg[:1]) + msg[1:]
		}
		path := pe.Path
		if e.Root != "" {
			path = strings.TrimPrefix(path, e.Root)
		}
		return fmt.Sprintf("[Errno %d] %s: %s", int(no), msg, pyfmt.ReprString(path))
	}
	return err.Error()
}

// readText is Path.read_text(): OSError returned; a decoding error raises.
func (e *Env) readText(path string) (string, error) {
	b, err := os.ReadFile(e.p(path))
	if err != nil {
		return "", err
	}
	if !utf8.Valid(b) {
		raise(fmt.Errorf("UnicodeDecodeError: 'utf-8' codec can't decode %s", path))
	}
	s := strings.ReplaceAll(string(b), "\r\n", "\n")
	return strings.ReplaceAll(s, "\r", "\n"), nil
}

func (e *Env) writeText(path, text string) error {
	return os.WriteFile(e.p(path), []byte(text), 0o666)
}

func (e *Env) mkdirAll(path string) error { return os.MkdirAll(e.p(path), 0o777) }

// unlinkMissingOK is Path.unlink(missing_ok=True).
func (e *Env) unlinkMissingOK(path string) error {
	err := os.Remove(e.p(path))
	if err != nil && errors.Is(err, fs.ErrNotExist) {
		return nil
	}
	return err
}

// copy2 is shutil.copy2: bytes, mode and timestamps.
func (e *Env) copy2(src, dst string) error {
	b, err := os.ReadFile(e.p(src))
	if err != nil {
		return err
	}
	st, err := os.Stat(e.p(src))
	if err != nil {
		return err
	}
	if err := os.WriteFile(e.p(dst), b, 0o666); err != nil {
		return err
	}
	_ = os.Chmod(e.p(dst), st.Mode().Perm())
	_ = os.Chtimes(e.p(dst), st.ModTime(), st.ModTime())
	return nil
}

// globUnsorted is Path.glob(pattern) for a single-level pattern, in
// directory order (os.scandir), like Python.
func globUnsorted(dir, pattern string) []string {
	f, err := os.Open(dir)
	if err != nil {
		return nil
	}
	defer f.Close()
	names, _ := f.Readdirnames(-1)
	var out []string
	for _, n := range names {
		if ok, _ := filepath.Match(pattern, n); ok {
			out = append(out, n)
		}
	}
	return out
}

// run is a plain subprocess.run (no exception handling in Python: an error
// raises).
func (e *Env) run(argv []string, capture bool, timeout time.Duration) svc.Result {
	res, err := e.Run(svc.Cmd{Argv: argv, Capture: capture, Timeout: timeout})
	must(err)
	return res
}

func (e *Env) dinitFolder() string { return filepath.Join(e.Home, ".config", "dinit.d") }

// FilterChainConfPath is init_system.filter_chain_conf_path.
func (e *Env) FilterChainConfPath() string {
	cands := []string{
		filepath.Join(e.Home, ".config", "pipewire", "filter-chain.conf"),
		"/usr/share/pipewire/filter-chain.conf",
		"/etc/pipewire/filter-chain.conf",
	}
	for _, c := range cands {
		if e.exists(c) {
			return c
		}
	}
	return cands[0]
}

// ── dinit ─────────────────────────────────────────────────────────────────

func (e *Env) ensureDinitBootTarget() {
	userBoot := filepath.Join(e.dinitFolder(), "boot")
	if !e.exists(userBoot) {
		must(e.writeText(userBoot, dinitUserBootTemplate))
		e.printf("  [dinit] created minimal user boot service at %s\n", userBoot)
	}
	must(e.mkdirAll(filepath.Join(e.dinitFolder(), "boot.d")))
}

func (e *Env) orDefault(name, def string) string {
	if p := e.Which(name); p != "" {
		return p
	}
	return def
}

func (e *Env) runRaw(argv ...string) *svc.Result { return e.sc.RunRaw(argv, svc.RunRawTimeout) }

func (e *Env) setupDinitServices() {
	dir := e.dinitFolder()
	must(e.mkdirAll(dir))
	asmDaemon := e.orDefault("asm-daemon", "/usr/bin/asm-daemon")
	asmRouter := e.orDefault("asm-router", "/usr/bin/asm-router")
	asmStreamGuard := e.orDefault("asm-stream-guard", "/usr/bin/asm-stream-guard")

	must(e.writeText(filepath.Join(dir, "arctis-manager"), strings.ReplaceAll(dinitArctisManager, "{asm_daemon}", asmDaemon)))
	must(e.writeText(filepath.Join(dir, "arctis-video-router"), strings.ReplaceAll(dinitArctisVideoRouter, "{asm_router}", asmRouter)))
	must(e.writeText(filepath.Join(dir, "arctis-stream-guard"), strings.ReplaceAll(dinitArctisStreamGuard, "{asm_stream_guard}", asmStreamGuard)))
	must(e.writeText(filepath.Join(dir, "pipewire-filter-chain"), strings.ReplaceAll(dinitFilterChainTemplate, "{fc_conf}", e.FilterChainConfPath())))
	e.printf("  [dinit] service files written to %s\n", dir)

	oldGUI := filepath.Join(dir, "arctis-gui")
	if e.exists(oldGUI) {
		if e.runRaw("dinitctl", "disable", "arctis-gui") == nil {
			e.println("  [!] dinitctl disable arctis-gui unavailable — continuing")
		}
		if e.runRaw("dinitctl", "stop", "arctis-gui") == nil {
			e.println("  [!] dinitctl stop arctis-gui unavailable — continuing")
		}
		must(os.Remove(e.p(oldGUI)))
		e.println("  [dinit] removed stale arctis-gui service (replaced by XDG autostart)")
	}

	e.ensureDinitBootTarget()

	for _, s := range []string{"arctis-video-router", "arctis-stream-guard", "pipewire-filter-chain"} {
		st := e.runRaw("dinitctl", "status", s)
		if st == nil {
			e.printf("  [!] dinitctl status %s unavailable — skipping reload\n", s)
			continue
		}
		if !strings.Contains(strings.ToLower(st.Stdout), "started") {
			if e.runRaw("dinitctl", "reload", s) == nil {
				e.printf("  [!] dinitctl reload %s unavailable — continuing\n", s)
			}
		}
	}

	pw := e.runRaw("dinitctl", "restart", "pipewire")
	if pw == nil {
		e.println("  [!] dinitctl restart pipewire unavailable — continuing")
	} else if pw.RC == 0 {
		e.Sleep(500 * time.Millisecond)
	}

	amRunning := false
	if pg := e.runRaw("pgrep", "-f", "asm-daemon"); pg == nil {
		e.println("  [!] pgrep asm-daemon unavailable — assuming not running")
	} else {
		amRunning = pg.RC == 0
	}

	for _, s := range []string{"arctis-manager", "arctis-video-router", "arctis-stream-guard", "pipewire-filter-chain"} {
		en := e.runRaw("dinitctl", "enable", s)
		if en == nil {
			e.printf("  [!] dinitctl enable %s unavailable — continuing\n", s)
		} else if en.RC != 0 {
			e.printf("  [dinit] %s: enable failed (%s)\n", s, orUnknown(en.Stderr))
		}
		if s == "arctis-manager" && amRunning {
			e.println("  [dinit] arctis-manager: already running — skipping start")
			continue
		}
		st := e.runRaw("dinitctl", "status", s)
		if st == nil {
			e.printf("  [!] dinitctl status %s unavailable — skipping start\n", s)
			continue
		}
		if st.RC == 0 && strings.Contains(strings.ToLower(st.Stdout), "started") {
			e.printf("  [dinit] %s: already running — skipping start\n", s)
			continue
		}
		r := e.runRaw("dinitctl", "start", s)
		if r == nil {
			e.printf("  [!] dinitctl start %s unavailable — continuing\n", s)
			continue
		}
		status := "ok"
		if r.RC != 0 {
			status = "start failed (" + orUnknown(r.Stderr) + ")"
		}
		e.printf("  [dinit] %s: %s\n", s, status)
	}

	must(e.as.WriteXDGAutostart())
	e.println("  [dinit] arctis-gui: XDG autostart entry written (will launch on next login)")

	if !e.as.HasXDGAutostartConsumer() {
		if e.as.WriteXprofileFallback() {
			e.println("  [dinit] no XDG autostart consumer detected — added asm-gui to ~/.xprofile")
			e.println("         (re-login or run `asm-gui --systray &` manually for this session)")
		} else {
			e.println("  [!] no XDG autostart consumer AND could not write ~/.xprofile —" +
				" run `asm-gui --systray &` manually after login")
		}
	}
}

func orUnknown(stderr string) string {
	if s := pyfmt.Strip(stderr); s != "" {
		return s
	}
	return "unknown error"
}

// ── systemd ───────────────────────────────────────────────────────────────

func (e *Env) runSystemctl(args ...string) {
	label := strings.Join(args, " ")
	if e.Which("systemctl") == "" {
		e.printf("  [skip] systemctl not found (non-systemd init) — skipping: %s\n", label)
		return
	}
	res := e.run(append([]string{"systemctl", "--user"}, args...), true, 0)
	if res.RC == 0 {
		e.printf("  [ok] systemctl --user %s\n", label)
	} else {
		e.printf("  [!] systemctl --user %s failed: %s\n", label, pyfmt.Strip(res.Stderr))
	}
}

func (e *Env) ensureFilterChainService() string {
	if e.DetectInit() == svc.Dinit {
		f := filepath.Join(e.dinitFolder(), "pipewire-filter-chain")
		if !e.exists(f) {
			must(e.mkdirAll(filepath.Dir(f)))
			must(e.writeText(f, strings.ReplaceAll(dinitFilterChainTemplate, "{fc_conf}", e.FilterChainConfPath())))
		}
		return "pipewire-filter-chain"
	}
	if e.Which("systemctl") == "" {
		e.println("  [skip] systemctl not found — skipping filter-chain service detection (non-systemd init)")
		return "filter-chain.service"
	}
	dest := filepath.Join(e.Home, ".config", "systemd", "user", "filter-chain.service")
	for _, name := range []string{"filter-chain.service", "pipewire-filter-chain.service"} {
		res := e.run([]string{"systemctl", "--user", "list-unit-files", name}, true, 0)
		if strings.Contains(res.Stdout, strings.SplitN(name, ".", 2)[0]) {
			if name == "filter-chain.service" {
				e.migrateHomeFilterChainUnit(dest)
			}
			return name
		}
	}
	e.writeFilterChainUnit(dest)
	e.printf("  [ok] filter-chain.service installed → %s\n", dest)
	e.runSystemctl("daemon-reload")
	return "filter-chain.service"
}

func (e *Env) packagedFilterChainUnit() string {
	bundled := filepath.Join(ShareDir, "filter-chain.service")
	if e.exists(bundled) {
		if t, err := e.readText(bundled); err == nil {
			return t
		}
	}
	return FilterChainService
}

func stamped(text string) string {
	if unitVersionRE.MatchString(text) {
		return text
	}
	return unitVersionMarker + "\n" + text
}

func (e *Env) writeFilterChainUnit(dest string) {
	must(e.mkdirAll(filepath.Dir(dest)))
	must(e.writeText(dest, stamped(e.packagedFilterChainUnit())))
}

func (e *Env) migrateHomeFilterChainUnit(dest string) {
	if !e.exists(dest) {
		return
	}
	current, err := e.readText(dest)
	if err != nil {
		e.printf("  [!] could not read %s: %s\n", dest, e.pyErr(err))
		return
	}
	wanted := stamped(e.packagedFilterChainUnit())
	if current == wanted {
		return
	}
	if m := unitVersionRE.FindStringSubmatch(current); m != nil {
		if n, err := strconv.Atoi(m[1]); err == nil && n == UnitVersion {
			return
		}
	}
	backup := dest + ".bak" // dest.with_suffix(".service.bak")
	if err := e.copy2(dest, backup); err != nil {
		e.printf("  [!] could not refresh %s: %s\n", dest, e.pyErr(err))
		return
	}
	if err := e.writeText(dest, wanted); err != nil {
		e.printf("  [!] could not refresh %s: %s\n", dest, e.pyErr(err))
		return
	}
	e.printf("  [ok] filter-chain.service refreshed → %s (old copy: %s)\n", dest, backup)
	e.runSystemctl("daemon-reload")
}

func (e *Env) cleanupStaleGUIService() {
	unit := filepath.Join(e.Home, ".config", "systemd", "user", guiServiceName)
	if !e.exists(unit) {
		return
	}
	content, err := e.readText(unit)
	if err != nil {
		return
	}
	for _, line := range pyfmt.Splitlines(content) {
		s := pyfmt.Strip(line)
		if !strings.HasPrefix(s, "ExecStart=") {
			continue
		}
		fields := strings.FieldsFunc(s[len("ExecStart="):], pyfmt.IsSpace)
		if len(fields) == 0 {
			raise(errors.New("IndexError: list index out of range"))
		}
		binary := fields[0]
		if !e.exists(binary) {
			if err := os.Remove(e.p(unit)); err != nil {
				e.printf("  [!] Could not remove stale %s: %s\n", guiServiceName, e.pyErr(err))
			} else {
				e.printf("  [ok] Removed stale %s (ExecStart=%s not found)\n", guiServiceName, binary)
			}
		}
		break
	}
}

func (e *Env) cliInvocation() []string {
	if p := e.Which("asm-cli"); p != "" {
		return []string{p}
	}
	return []string{e.PythonExe, "-m", "arctis_sound_manager.scripts.cli"}
}

// ── HRIR ──────────────────────────────────────────────────────────────────

// hrirValid is _hrir_valid on a filesystem path (already mapped).
func hrirValid(path string) bool {
	st, err := os.Stat(path)
	if err != nil || st.Size() <= 10_000 {
		return false
	}
	f, err := os.Open(path)
	if err != nil {
		return false
	}
	defer f.Close()
	head := make([]byte, 4)
	n, _ := io.ReadFull(f, head)
	return bytes.Equal(head[:n], []byte("RIFF"))
}

func (e *Env) hrirDir() string {
	return filepath.Join(e.Home, ".local", "share", "pipewire", "hrir_hesuvi")
}

func (e *Env) installHRIR() {
	hrirFile := filepath.Join(e.hrirDir(), "hrir.wav")
	if hrirValid(e.p(hrirFile)) {
		e.println("  [ok] HRIR file already present — skipping download")
		return
	}
	must(e.unlinkMissingOK(hrirFile))
	must(e.mkdirAll(e.hrirDir()))

	bundled := ""
	if e.HRIRAssets != "" {
		if m, _ := filepath.Glob(filepath.Join(e.HRIRAssets, "*.wav")); len(m) > 0 {
			sort.Strings(m)
			bundled = m[0]
		}
	}
	if bundled != "" && hrirValid(bundled) {
		b, err := os.ReadFile(bundled)
		must(err)
		must(os.WriteFile(e.p(hrirFile), b, 0o666))
		e.printf("  [ok] HRIR copied from package → %s\n", hrirFile)
		return
	}

	e.printf("  Downloading default HRIR file (EAC_Default) from %s...\n", HRIRURL)
	downloaded := false
	for _, cmd := range [][]string{
		{"curl", "-fsSL", "-o", hrirFile, HRIRURL},
		{"wget", "-q", "-O", hrirFile, HRIRURL},
	} {
		res, err := e.Run(svc.Cmd{Argv: cmd, Timeout: 60 * time.Second})
		switch {
		case errors.Is(err, svc.ErrNotFound) || (err == nil && res.RC != 0):
			// CalledProcessError / FileNotFoundError
			must(e.unlinkMissingOK(hrirFile))
			continue
		case err != nil:
			raise(err) // TimeoutExpired / other OSError: uncaught in Python
		}
		if hrirValid(e.p(hrirFile)) {
			e.printf("  [ok] HRIR downloaded → %s\n", hrirFile)
			downloaded = true
			break
		}
		must(e.unlinkMissingOK(hrirFile))
	}
	if !downloaded {
		e.println("  [!] Could not download HRIR. Install curl or wget, then re-run asm-setup")
		e.printf("      Or download manually: %s\n", HRIRURL)
		e.printf("      Save as: %s\n", hrirFile)
	}
}

// ── udev ──────────────────────────────────────────────────────────────────

var rulePidRE = regexp.MustCompile(`(?i)SUBSYSTEM=="usb".*?ATTRS\{idVendor\}=="1038".*?ATTRS\{idProduct\}=="([0-9a-fA-F|]+)"`)

// pidsInRules is udev_checker._pids_in_rules(content) (usb lines).
func pidsInRules(content string) map[int]bool {
	pids := map[int]bool{}
	for _, raw := range pyfmt.Splitlines(content) {
		line, _, _ := strings.Cut(raw, "#")
		if !strings.Contains(line, "uaccess") && !strings.Contains(line, `MODE="0666"`) {
			continue
		}
		m := rulePidRE.FindStringSubmatch(line)
		if m == nil {
			continue
		}
		for _, tok := range strings.Split(m[1], "|") {
			if n, err := strconv.ParseInt(tok, 16, 64); err == nil {
				pids[int(n)] = true
			}
		}
	}
	return pids
}

const etcRules = "/etc/udev/rules.d/91-steelseries-arctis.rules"

func (e *Env) udevRules(cli []string) {
	e.println("\n==> Installing udev rules...")
	flag := filepath.Join(e.Home, ".config", "arctis_manager", ".setup_done")
	must(e.mkdirAll(filepath.Dir(flag)))
	f, err := os.OpenFile(e.p(flag), os.O_CREATE|os.O_WRONLY, 0o666)
	must(err)
	f.Close()
	now := time.Now()
	must(os.Chtimes(e.p(flag), now, now))

	writeArgs := []string{"udev", "write-rules", "--force", "--reload"}
	if !e.UdevValid() {
		if e.run(append(append([]string{}, cli...), writeArgs...), false, 0).RC == 0 {
			e.println("  [ok] udev rules installed (reload+trigger included)")
		} else {
			e.println("  [!] udev rules failed — run manually: asm-cli udev write-rules --force --reload")
		}
		return
	}
	e.println("  [ok] udev rules already valid — skipping write (installed by package)")
	if !e.exists(etcRules) {
		return
	}
	expected := map[int]bool{}
	for _, p := range e.ExpectedPIDs() {
		expected[p] = true
	}
	content, err := e.readText(etcRules)
	if err != nil {
		return
	}
	covered := pidsInRules(content)
	var missing []int
	for p := range expected {
		if !covered[p] {
			missing = append(missing, p)
		}
	}
	if len(expected) == 0 || len(missing) == 0 {
		return
	}
	sort.Ints(missing)
	hex := make([]string, len(missing))
	for i, p := range missing {
		hex[i] = fmt.Sprintf("0x%04x", p)
	}
	e.println("  [!] Stale /etc udev rules found (missing " + strings.Join(hex, ", ") + ") — updating in-place...")
	if e.run(append(append([]string{}, cli...), writeArgs...), false, 0).RC == 0 {
		e.println("  [ok] /etc rules updated and reloaded")
	} else {
		e.println("  [!] could not update /etc rules — run manually: asm-cli udev write-rules --force --reload")
	}
}

// ── device YAML check ─────────────────────────────────────────────────────

// validDeviceYAML is ruamel's YAML(typ='safe').load(f) giving a dict with a
// "device" key.
func validDeviceYAML(path string) bool {
	b, err := os.ReadFile(path)
	if err != nil {
		return false
	}
	dec := yaml.NewDecoder(bytes.NewReader(b))
	var v any
	if err := dec.Decode(&v); err != nil {
		return false // includes an empty stream (None)
	}
	var extra any
	if err := dec.Decode(&extra); !errors.Is(err, io.EOF) {
		return false // a second document: ruamel's load raises
	}
	switch m := v.(type) {
	case map[string]any:
		_, ok := m["device"]
		return ok
	case map[any]any:
		_, ok := m["device"]
		return ok
	}
	return false
}

// ── main ──────────────────────────────────────────────────────────────────

func (e *Env) deployPipewireConfs() {
	pwSrc := filepath.Join(ShareDir, "pipewire")
	pwConfDir := filepath.Join(e.Home, ".config", "pipewire", "pipewire.conf.d")
	fcConfDir := filepath.Join(e.Home, ".config", "pipewire", "filter-chain.conf.d")
	if !e.isDir(pwSrc) {
		e.println("  [info] No PipeWire configs found in /usr/share — using install.sh layout")
		return
	}
	must(e.mkdirAll(pwConfDir))
	must(e.mkdirAll(fcConfDir))
	for _, name := range globUnsorted(e.p(pwSrc), "*.conf") {
		conf := filepath.Join(pwSrc, name)
		if name == "10-arctis-virtual-sinks.conf" {
			e.printf("  [skip] %s — loopbacks are now dynamic (managed by daemon)\n", name)
			stale := filepath.Join(pwConfDir, name)
			if e.exists(stale) {
				must(os.Remove(e.p(stale)))
				e.println("  [ok] Removed legacy static loopback config from pipewire.conf.d")
			}
			continue
		}
		dst := filepath.Join(pwConfDir, name)
		if strings.Contains(name, "hesuvi") || strings.Contains(name, "surround") {
			dst = filepath.Join(fcConfDir, name)
		}
		if e.exists(dst) {
			e.printf("  [skip] %s already exists\n", dst)
			continue
		}
		text, err := e.readText(conf)
		must(err)
		if strings.Contains(text, "${HRIR_DIR}") {
			must(e.writeText(dst, strings.ReplaceAll(text, "${HRIR_DIR}", e.hrirDir())))
		} else {
			must(e.copy2(conf, dst))
		}
		e.printf("  [ok] %s → %s\n", name, dst)
	}
	stale := filepath.Join(pwConfDir, "sink-virtual-surround-7.1-hesuvi.conf")
	if e.exists(stale) {
		must(os.Remove(e.p(stale)))
		e.println("  [ok] Removed stale surround config from pipewire.conf.d")
	}
}

func (e *Env) reconcileDevices() {
	homeCfg := filepath.Join(e.XDGConfig, "arctis_manager", "devices")
	log := slog.New(msgHandler{e.Err})
	r := devoverride.Reconcile(log, e.p(homeCfg), e.PackagedDevices, false)
	for _, n := range r.Removed {
		e.printf("  [ok] removed redundant profile copy %s (ASM uses its own)\n", n)
	}
	for _, n := range r.Disabled {
		e.printf("  [!] %s shadowed the packaged profile and was not receiving updates — moved to %s/\n",
			n, filepath.Join(filepath.Dir(homeCfg), devoverride.DisabledDirname))
	}
	for _, n := range r.Kept {
		e.printf("  [ok] keeping your own profile %s\n", n)
	}
	if len(r.Removed)+len(r.Disabled)+len(r.Kept) == 0 {
		e.println("  [ok] device profiles read from the package")
	}
}

// Main is main(); it returns the exit status: 0, 2 when run as root, 1 when
// device YAMLs are invalid or Python would have died with an uncaught
// exception (reported on stderr).
func (e *Env) Main() (code int) {
	e.wire()
	defer func() {
		if r := recover(); r != nil {
			c, ok := r.(crash)
			if !ok {
				panic(r)
			}
			fmt.Fprintf(e.Err, "Traceback (most recent call last):\n%v\n", c.err)
			code = 1
		}
	}()

	if e.Euid == 0 {
		fmt.Fprint(e.Err, "asm-setup: refusing to run as root — this script configures the\n"+
			"current user's PipeWire / systemd / $HOME, not the system as a\n"+
			"whole. Re-run as the regular user that will use the headset:\n"+
			"  asm-setup\n"+
			"(or, from the package post-install hook, su -l $REAL_USER -c 'asm-setup').\n")
		return 2
	}

	e.deployPipewireConfs()
	e.reconcileDevices()
	e.installHRIR()

	cli := e.cliInvocation()

	e.println("\n==> Writing desktop entry and service file...")
	if e.run(append(append([]string{}, cli...), "desktop", "write"), false, 0).RC == 0 {
		e.println("  [ok] desktop entry and service file written")
	} else {
		e.println("  [!] desktop write failed — run manually: asm-cli desktop write")
	}

	e.udevRules(cli)
	e.cleanupStaleGUIService()

	e.println("\n==> Enabling services...")
	if e.DetectInit() == svc.Dinit {
		e.setupDinitServices()
	} else {
		fc := e.ensureFilterChainService()
		e.runSystemctl("daemon-reload")
		e.runSystemctl("restart", "pipewire", "pipewire-pulse")
		e.runSystemctl("enable", "--now", "arctis-manager.service")
		e.runSystemctl("enable", "--now", "arctis-video-router.service")
		e.runSystemctl("enable", "--now", "arctis-stream-guard.service")
		e.runSystemctl("enable", "--now", fc)
		e.as.Set(true)
	}

	deviceDir := filepath.Join(e.Home, ".config", "arctis_manager", "devices")
	var bad []string
	if e.isDir(deviceDir) {
		for _, n := range globUnsorted(e.p(deviceDir), "*.yaml") {
			if !validDeviceYAML(filepath.Join(e.p(deviceDir), n)) {
				bad = append(bad, n)
			}
		}
	}
	if len(bad) > 0 {
		e.printf("  [!] Invalid device YAMLs in %s: %s — daemon will skip them.\n", deviceDir, pyfmt.Repr(bad))
		e.println("\n==> Setup complete with warnings (see above).")
		return 1
	}

	_ = os.Remove(e.p(filepath.Join(e.Home, ".config", "arctis_manager", "crash_report.json")))
	e.println("\n==> Setup complete!")
	return 0
}
