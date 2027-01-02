// Package diagdinit is scripts/diag_dinit.py (asm-diag-dinit): a read-only
// diagnostic of a dinit-based ASM installation, printed as text plus a JSON
// summary for GitHub issue #25.
//
// Every system access goes through Env (commands, PATH lookup, environment,
// the filesystem via a Root prefix), so the tests replay Python's output on a
// fake system. Default() wires the real one.
package diagdinit

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strings"
	"syscall"
	"time"
	"unicode/utf8"

	"github.com/loteran/arctis-sound-manager/go/internal/pwconf"
	"github.com/loteran/arctis-sound-manager/go/internal/pyfmt"
	"github.com/loteran/arctis-sound-manager/go/internal/version"
)

// Errors an Exec reports, mirroring the exceptions run() distinguishes.
var (
	ErrNotFound = errors.New("not found") // FileNotFoundError
	ErrTimeout  = errors.New("timeout")   // subprocess.TimeoutExpired
)

// Output is a finished subprocess (raw bytes, before decoding).
type Output struct {
	RC             int
	Stdout, Stderr []byte
}

// Env is the system as diag_dinit.py sees it.
type Env struct {
	// Home is Path.home().
	Home string
	// Root prefixes every absolute path outside Home ("" = the real "/");
	// printed paths stay the logical ones.
	Root string
	// Exec runs argv with a timeout, capturing output. A missing binary is
	// ErrNotFound, a timeout ErrTimeout; a non-zero exit is not an error.
	Exec func(argv []string, timeout time.Duration) (Output, error)
	// Which is shutil.which ("" when absent).
	Which func(name string) string
	// Getenv is os.environ.get(k, "").
	Getenv func(k string) string
	// PackageVersion is importlib.metadata.version("arctis-sound-manager")
	// ("" = not found). Go port: the version stamped into the binary.
	PackageVersion func() string
	// PyprojectCandidates are the pyproject.toml files _asm_version reads
	// last (logical paths).
	PyprojectCandidates []string
	Out                 io.Writer
}

// Default is the real system.
func Default() *Env {
	home, _ := os.UserHomeDir()
	var cands []string
	if exe, err := os.Executable(); err == nil {
		// Python: Path(__file__).parent^4 / pyproject.toml, the source tree
		// root. Go: the repository root seen from go/bin/<binary>.
		cands = append(cands, filepath.Join(filepath.Dir(exe), "..", "..", "pyproject.toml"))
	}
	if wd, err := os.Getwd(); err == nil {
		cands = append(cands, filepath.Join(wd, "pyproject.toml"))
	}
	return &Env{
		Home: home,
		Exec: RealExec,
		Which: func(n string) string {
			p, err := exec.LookPath(n)
			if err != nil {
				return ""
			}
			return p
		},
		Getenv: os.Getenv,
		PackageVersion: func() string {
			if version.Version == "dev" {
				return ""
			}
			return version.Version
		},
		PyprojectCandidates: cands,
		Out:                 os.Stdout,
	}
}

// RealExec is subprocess.run(cmd, capture_output=True, timeout=...).
func RealExec(argv []string, timeout time.Duration) (Output, error) {
	ctx, cancel := context.WithTimeout(context.Background(), timeout)
	defer cancel()
	cmd := exec.CommandContext(ctx, argv[0], argv[1:]...)
	var out, errb bytes.Buffer
	cmd.Stdout, cmd.Stderr = &out, &errb
	err := cmd.Run()
	if ctx.Err() == context.DeadlineExceeded {
		return Output{}, ErrTimeout
	}
	res := Output{Stdout: out.Bytes(), Stderr: errb.Bytes()}
	var ee *exec.ExitError
	switch {
	case err == nil:
		return res, nil
	case errors.As(err, &ee):
		res.RC = ee.ExitCode()
		if ws, ok := ee.Sys().(syscall.WaitStatus); ok && ws.Signaled() {
			res.RC = -int(ws.Signal()) // Popen.returncode for a signal
		}
		return res, nil
	case errors.Is(err, exec.ErrNotFound), errors.Is(err, fs.ErrNotExist):
		return res, ErrNotFound
	}
	return res, err
}

// crash is an exception diag_dinit.py does not catch (it ends the script
// with a traceback and exit status 1).
type crash struct{ msg string }

// ── helpers ───────────────────────────────────────────────────────────────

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

// decode is bytes.decode() in text mode: strict UTF-8, universal newlines.
func decode(b []byte) (string, bool) {
	if !utf8.Valid(b) {
		return "", false
	}
	s := strings.ReplaceAll(string(b), "\r\n", "\n")
	return strings.ReplaceAll(s, "\r", "\n"), true
}

// readText is Path.read_text(): an OSError is returned, a decoding error
// raises (crash), like Python.
func (e *Env) readText(path string) (string, error) {
	b, err := os.ReadFile(e.p(path))
	if err != nil {
		return "", err
	}
	s, ok := decode(b)
	if !ok {
		panic(crash{"UnicodeDecodeError: 'utf-8' codec can't decode " + path})
	}
	return s, nil
}

// run is run(): (rc, stdout.strip(), stderr.strip()).
func (e *Env) run(argv []string, timeout time.Duration) (int, string, string) {
	res, err := e.Exec(argv, timeout)
	switch {
	case errors.Is(err, ErrNotFound):
		return -1, "", "not found"
	case errors.Is(err, ErrTimeout):
		return -2, "", "timeout"
	case err != nil:
		return -3, "", err.Error()
	}
	out, ok1 := decode(res.Stdout)
	errs, ok2 := decode(res.Stderr)
	if !ok1 || !ok2 {
		return -3, "", "'utf-8' codec can't decode byte"
	}
	return res.RC, pyfmt.Strip(out), pyfmt.Strip(errs)
}

func (e *Env) found(binary string) bool { return e.Which(binary) != "" }

func (e *Env) printf(format string, a ...any) { fmt.Fprintf(e.Out, format, a...) }
func (e *Env) println(s string)               { fmt.Fprintln(e.Out, s) }

func (e *Env) dinitServiceDirs() []string {
	return []string{filepath.Join(e.Home, ".config", "dinit.d"), "/etc/dinit.d", "/usr/lib/dinit.d"}
}

func (e *Env) isDinitServiceEnabled(svc string) bool {
	for _, base := range e.dinitServiceDirs() {
		if !e.isDir(base) {
			continue
		}
		matches, _ := filepath.Glob(filepath.Join(globEscape(e.p(base)), "*.waits-for.d"))
		for _, wfd := range matches {
			if _, err := os.Stat(filepath.Join(wfd, svc)); err == nil {
				return true
			}
		}
		if e.exists(filepath.Join(base, "boot.d", svc)) {
			return true
		}
	}
	return false
}

func globEscape(s string) string {
	r := strings.NewReplacer("*", `\*`, "?", `\?`, "[", `\[`, `\`, `\\`)
	return r.Replace(s)
}

func (e *Env) section(title string) {
	e.printf("\n%s\n", strings.Repeat("─", 60))
	e.printf("  %s\n", title)
	e.println(strings.Repeat("─", 60))
}

func suffix(v []string) string {
	if len(v) > 0 && v[0] != "" {
		return "  →  " + v[0]
	}
	return ""
}

func (e *Env) ok(label string, value ...string)   { e.printf("  [ok]  %s%s\n", label, suffix(value)) }
func (e *Env) err(label string, value ...string)  { e.printf("  [!!]  %s%s\n", label, suffix(value)) }
func (e *Env) miss(label string, value ...string) { e.printf("  [--]  %s%s\n", label, suffix(value)) }
func (e *Env) infoLine(label string, value ...string) {
	e.printf("  [ii]  %s%s\n", label, suffix(value))
}

func (e *Env) okOrMiss(cond bool) func(string, ...string) {
	if cond {
		return e.ok
	}
	return e.miss
}

func firstLine(s string) string {
	if l := pyfmt.Splitlines(s); len(l) > 0 {
		return l[0]
	}
	return ""
}

func boolOrNil(b *bool) any {
	if b == nil {
		return nil
	}
	return *b
}

func strOrNil(s *string) any {
	if s == nil {
		return nil
	}
	return *s
}

// ── A. Init system ────────────────────────────────────────────────────────

type initResult struct {
	comm            string
	dinitctlVersion *string
}

func (e *Env) checkInit() initResult {
	e.section("A. Init system")
	var r initResult
	comm := "unknown"
	if b, err := os.ReadFile(e.p("/proc/1/comm")); err == nil {
		s, ok := decode(b)
		if !ok {
			panic(crash{"UnicodeDecodeError: 'utf-8' codec can't decode /proc/1/comm"})
		}
		comm = pyfmt.Strip(s)
	}
	r.comm = comm
	if comm == "dinit" {
		e.ok("PID 1 is dinit", comm)
	} else {
		e.err("PID 1 is NOT dinit — wrong diagnostic script?", "found: "+comm)
	}

	rc, out, _ := e.run([]string{"dinitctl", "--version"}, 4*time.Second)
	if rc == 0 {
		v := ""
		if out != "" {
			v = pyfmt.Splitlines(out)[0]
		}
		r.dinitctlVersion = &v
		e.ok("dinitctl accessible", v)
	} else {
		e.err("dinitctl not found or not accessible")
	}

	for _, d := range e.dinitServiceDirs() {
		ex := e.exists(d)
		v := "absent"
		if ex {
			v = "exists"
		}
		e.okOrMiss(ex)("dinit service dir: "+d, v)
	}
	return r
}

// ── B. ASM dinit service files ────────────────────────────────────────────

var services = []string{"arctis-manager", "arctis-video-router", "arctis-stream-guard", "pipewire-filter-chain"}

type svcResult struct {
	present, running, enabled *pwconf.Object
	fcAbs, fcExists           *bool
	dependsOn                 map[string][]string
	xdgAutostart              bool
}

func (e *Env) userDinitD() string { return filepath.Join(e.Home, ".config", "dinit.d") }

// checkServiceFile is _check_service_file: (exists, content or nil).
func (e *Env) checkServiceFile(svc string) (bool, *string) {
	p := filepath.Join(e.userDinitD(), svc)
	if e.exists(p) {
		if t, err := e.readText(p); err == nil {
			return true, &t
		}
		return true, nil
	}
	return false, nil
}

func extractDependsOn(content string) []string {
	var deps []string
	for _, line := range pyfmt.Splitlines(content) {
		s := pyfmt.Strip(line)
		if strings.HasPrefix(s, "depends-on") {
			_, val, _ := strings.Cut(s, "=")
			deps = append(deps, pyfmt.Strip(val))
		}
	}
	return deps
}

func extractCommand(content string) (string, bool) {
	for _, line := range pyfmt.Splitlines(content) {
		s := pyfmt.Strip(line)
		if strings.HasPrefix(s, "command") {
			_, val, _ := strings.Cut(s, "=")
			return pyfmt.Strip(val), true
		}
	}
	return "", false
}

// pySplit is str.split() (no separator).
func pySplit(s string) []string { return strings.FieldsFunc(s, pyfmt.IsSpace) }

func (e *Env) checkServices() svcResult {
	e.section("B. ASM dinit service files")
	r := svcResult{present: pwconf.NewObject(), running: pwconf.NewObject(), enabled: pwconf.NewObject(),
		dependsOn: map[string][]string{}}

	for _, svc := range services {
		e.printf("\n  ── %s\n", svc)
		ex, content := e.checkServiceFile(svc)
		r.present.Set(svc, ex)
		path := filepath.Join(e.userDinitD(), svc)
		if ex {
			e.ok("service file present", path)
		} else {
			e.miss("service file absent", path)
		}

		rc, out, _ := e.run([]string{"dinitctl", "status", svc}, 4*time.Second)
		running := rc == 0 && strings.Contains(strings.ToLower(out), "started")
		r.running.Set(svc, running)
		v := "not running"
		if out != "" {
			v = firstLine(out)
		}
		e.okOrMiss(running)("dinitctl status "+svc, v)

		enabled := e.isDinitServiceEnabled(svc)
		r.enabled.Set(svc, enabled)
		v = "absent — service won't autostart after next login"
		if enabled {
			v = "found"
		}
		e.okOrMiss(enabled)("autostart (waits-for.d symlink) for "+svc, v)

		if content != nil && *content != "" {
			deps := extractDependsOn(*content)
			r.dependsOn[svc] = deps
			if len(deps) > 0 {
				e.infoLine("depends-on", strings.Join(deps, ", "))
			} else {
				e.miss("no depends-on found in service file")
			}
		}

		if svc == "pipewire-filter-chain" && content != nil {
			if cmd, ok := extractCommand(*content); ok && cmd != "" {
				e.infoLine("command", cmd)
				parts := pySplit(cmd)
				var confPath *string
				for i, part := range parts {
					if part == "-c" && i+1 < len(parts) {
						confPath = &parts[i+1]
						break
					}
				}
				if confPath != nil {
					isAbs := strings.HasPrefix(*confPath, "/")
					r.fcAbs = &isAbs
					if isAbs {
						e.ok("filter-chain.conf path is absolute", *confPath)
					} else {
						e.err("filter-chain.conf path is RELATIVE — must be absolute", *confPath)
					}
					confExists := isAbs && e.exists(*confPath)
					r.fcExists = &confExists
					switch {
					case confExists:
						e.ok("filter-chain.conf file exists", *confPath)
					case isAbs:
						e.err("filter-chain.conf file does NOT exist", *confPath)
					default:
						e.miss("filter-chain.conf file does NOT exist", *confPath)
					}
				} else {
					e.miss("could not extract -c <conf> from command line")
				}
			}
		}
	}

	e.printf("\n  ── arctis-gui (XDG autostart)\n")
	xdg := filepath.Join(e.Home, ".config", "autostart", "arctis-gui-autostart.desktop")
	r.xdgAutostart = e.exists(xdg)
	v := "absent — GUI won't start on login"
	if r.xdgAutostart {
		v = xdg
	}
	e.okOrMiss(r.xdgAutostart)("XDG autostart entry for arctis-gui", v)
	return r
}

// ── C. PipeWire ───────────────────────────────────────────────────────────

type pwResult struct {
	version             *string
	viaDinit            bool
	filterChainRunning  bool
	virtualSinksVisible bool
}

func pwVersionFromPactl(out string) *string {
	for _, line := range pyfmt.Splitlines(out) {
		if strings.Contains(line, "Server Version") {
			_, v, _ := strings.Cut(line, ":")
			v = pyfmt.Strip(v)
			return &v
		}
	}
	return nil
}

func isDigits(s string) bool {
	if s == "" {
		return false
	}
	for _, r := range s {
		if r < '0' || r > '9' {
			return false
		}
	}
	return true
}

func (e *Env) filterChainRunningViaProc() bool {
	ents, err := os.ReadDir(e.p("/proc"))
	if err != nil {
		return false
	}
	for _, ent := range ents {
		if !isDigits(ent.Name()) {
			continue
		}
		t, err := e.readText(filepath.Join("/proc", ent.Name(), "cmdline"))
		if err != nil {
			continue
		}
		cmdline := pyfmt.Strip(strings.ReplaceAll(t, "\x00", " "))
		if strings.Contains(cmdline, "pipewire") && strings.Contains(cmdline, "filter-chain") {
			return true
		}
	}
	return false
}

func (e *Env) checkPipewire() pwResult {
	e.section("C. PipeWire")
	var r pwResult

	rc, out, _ := e.run([]string{"pactl", "info"}, 4*time.Second)
	if rc == 0 {
		r.version = pwVersionFromPactl(out)
		v := ""
		if r.version != nil {
			v = *r.version
		}
		e.ok("PipeWire running (pactl info)", v)
		for _, line := range pyfmt.Splitlines(out) {
			if strings.Contains(line, "Server Name") || strings.Contains(line, "Server Version") {
				e.printf("      %s\n", pyfmt.Strip(line))
			}
		}
	} else {
		e.miss("PipeWire NOT running (pactl info failed)")
	}

	rc2, out2, _ := e.run([]string{"dinitctl", "status", "pipewire"}, 4*time.Second)
	r.viaDinit = rc2 == 0 && strings.Contains(strings.ToLower(out2), "started")
	v := "not running via dinit"
	switch {
	case out2 != "":
		v = firstLine(out2)
	case r.viaDinit:
		v = "running"
	}
	e.okOrMiss(r.viaDinit)("dinitctl status pipewire", v)

	r.filterChainRunning = e.filterChainRunningViaProc()
	e.okOrMiss(r.filterChainRunning)("filter-chain process running (checked via /proc)")

	rc3, out3, _ := e.run([]string{"wpctl", "status"}, 5*time.Second)
	if rc3 == 0 {
		var sinks []string
		for _, needle := range []string{"Arctis_Game", "Arctis_Chat", "Arctis_Media"} {
			for _, l := range pyfmt.Splitlines(out3) {
				if strings.Contains(l, needle) {
					r.virtualSinksVisible = true
					sinks = append(sinks, pyfmt.Strip(l))
				}
			}
		}
		if r.virtualSinksVisible {
			e.ok("ASM virtual sinks visible in wpctl")
			if len(sinks) > 6 {
				sinks = sinks[:6]
			}
			for _, l := range sinks {
				e.printf("      %s\n", l)
			}
		} else {
			e.miss("ASM virtual sinks not found in wpctl output")
		}
	} else {
		e.miss("wpctl status failed — PipeWire not reachable?")
	}

	fc := filepath.Join(e.Home, ".config", "pipewire", "filter-chain.conf.d")
	for _, c := range []struct{ path, label string }{
		{filepath.Join(e.Home, ".config", "pipewire", "pipewire.conf.d", "10-arctis-virtual-sinks.conf"), "virtual-sinks conf"},
		{filepath.Join(fc, "sink-virtual-surround-7.1-hesuvi.conf"), "filter-chain HeSuVi conf"},
		{filepath.Join(fc, "sink-virtual-surround-7.1-hesuvi-media.conf"), "filter-chain HeSuVi media conf"},
	} {
		e.okOrMiss(e.exists(c.path))(c.label, c.path)
	}
	return r
}

// ── D. ASM install state ──────────────────────────────────────────────────

var versionRE = regexp.MustCompile(`^\s*version\s*=\s*"([^"]+)"`)

func (e *Env) asmVersion() *string {
	rc, out, _ := e.run([]string{"asm-daemon", "--version"}, 4*time.Second)
	if rc == 0 && out != "" {
		v := pyfmt.Strip(out)
		return &v
	}
	if e.PackageVersion != nil {
		if v := e.PackageVersion(); v != "" {
			return &v
		}
	}
	for _, p := range e.PyprojectCandidates {
		if !e.exists(p) {
			continue
		}
		t, err := e.readText(p)
		if err != nil {
			continue
		}
		for _, line := range pyfmt.Splitlines(t) {
			if m := versionRE.FindStringSubmatch(line); m != nil {
				return &m[1]
			}
		}
	}
	return nil
}

type asmResult struct {
	version *string
	hrir    bool
}

func (e *Env) checkASM() asmResult {
	e.section("D. ASM install state")
	var r asmResult
	for _, b := range []string{"asm-daemon", "asm-gui", "asm-router", "asm-stream-guard", "asm-clipd", "asm-cli", "asm-diag-dinit"} {
		path := e.Which(b)
		v := path
		if v == "" {
			v = "not in PATH"
		}
		e.okOrMiss(path != "")(b, v)
	}
	r.version = e.asmVersion()
	v := "could not determine"
	if r.version != nil && *r.version != "" {
		v = *r.version
	}
	e.okOrMiss(r.version != nil && *r.version != "")("ASM version", v)

	hrir := filepath.Join(e.Home, ".local", "share", "pipewire", "hrir_hesuvi", "hrir.wav")
	hrirExists := e.exists(hrir)
	if hrirExists {
		if st, err := os.Stat(e.p(hrir)); err == nil {
			r.hrir = st.Size() > 0
		}
	}
	v = "absent"
	if hrirExists {
		v = hrir
	}
	e.okOrMiss(r.hrir)("HRIR file", v)
	return r
}

// ── E. udev rules ─────────────────────────────────────────────────────────

type udevResult struct{ rules, uaccess bool }

func (e *Env) checkUdev() udevResult {
	e.section("E. udev rules")
	var r udevResult
	rulesPath := "/etc/udev/rules.d/91-steelseries-arctis.rules"
	uaccessPath := "/etc/udev/rules.d/70-steelseries-arctis-uaccess.rules"
	r.rules = e.exists(rulesPath)
	r.uaccess = e.exists(uaccessPath)
	if r.rules {
		e.ok("udev rules file present", rulesPath)
		if content, err := e.readText(rulesPath); err == nil {
			if strings.Contains(content, "1038") {
				e.ok("SteelSeries vendor ID 0x1038 found in rules")
			} else {
				e.err("SteelSeries vendor ID 0x1038 NOT found in rules")
			}
		} else {
			e.miss("could not read udev rules file")
		}
	} else {
		e.miss("udev rules file absent", rulesPath)
	}
	if r.uaccess {
		e.ok("early uaccess ACL rules file present", uaccessPath)
	} else {
		e.miss("early uaccess ACL rules file absent", uaccessPath)
	}

	if e.found("lsusb") {
		rc, out, _ := e.run([]string{"lsusb"}, 4*time.Second)
		if rc == 0 {
			var devs []string
			for _, l := range pyfmt.Splitlines(out) {
				if strings.Contains(l, "1038") || strings.Contains(l, "SteelSeries") {
					devs = append(devs, l)
				}
			}
			if len(devs) > 0 {
				e.ok("SteelSeries devices found via lsusb")
				for _, l := range devs {
					e.printf("      %s\n", pyfmt.Strip(l))
				}
			} else {
				e.miss("no SteelSeries USB devices found via lsusb")
			}
		}
	} else {
		e.miss("lsusb not available")
	}
	return r
}

// ── F. D-Bus session ──────────────────────────────────────────────────────

func (e *Env) checkDBus() bool {
	e.section("F. D-Bus session")
	addr := e.Getenv("DBUS_SESSION_BUS_ADDRESS")
	if addr != "" {
		rs := []rune(addr)
		if len(rs) > 70 {
			rs = rs[:70]
		}
		e.ok("DBUS_SESSION_BUS_ADDRESS set", string(rs))
	} else {
		e.miss("DBUS_SESSION_BUS_ADDRESS not set")
	}
	ds := e.Which("dbus-send")
	v := ds
	if v == "" {
		v = "absent"
	}
	e.okOrMiss(ds != "")("dbus-send available", v)

	rc, _, _ := e.run([]string{"dbus-send", "--session", "--dest=org.freedesktop.DBus",
		"--type=method_call", "--print-reply", "/org/freedesktop/DBus",
		"org.freedesktop.DBus.Peer.Ping"}, 4*time.Second)
	ok := rc == 0
	e.okOrMiss(ok)("D-Bus session bus reachable (Peer.Ping)")
	return ok
}

// ── G. Correction validation ──────────────────────────────────────────────

func (e *Env) checkCorrections(s svcResult, pw pwResult) *pwconf.Object {
	e.section("G. Dinit implementation checks")
	r := pwconf.NewObject()

	switch {
	case s.fcAbs == nil:
		e.miss("filter-chain.conf path (service file absent or command not parsed)")
	case *s.fcAbs:
		e.ok("filter-chain.conf path is absolute")
	default:
		e.err("filter-chain.conf path is RELATIVE")
	}
	r.Set("correction_b_absolute", boolOrNil(s.fcAbs))

	switch {
	case s.fcExists == nil:
		e.miss("filter-chain.conf file check skipped")
	case *s.fcExists:
		e.ok("filter-chain.conf file exists at that path")
	default:
		e.err("filter-chain.conf file does NOT exist at that path")
	}
	r.Set("correction_b_exists", boolOrNil(s.fcExists))

	amPresent, _ := s.present.M["arctis-manager"].(bool)
	e.okOrMiss(amPresent)("arctis-manager service file present")
	r.Set("correction_c_am_present", amPresent)

	deps := s.dependsOn["arctis-manager"]
	hasPW := false
	for _, d := range deps {
		if d == "pipewire" {
			hasPW = true
		}
	}
	v := "no depends-on found"
	if len(deps) > 0 {
		v = "found: " + pyfmt.Repr(deps)
	}
	e.okOrMiss(hasPW)("depends-on = pipewire present in arctis-manager", v)
	r.Set("correction_c_depends_pipewire", hasPW)

	v = "not detected via dinitctl"
	if pw.viaDinit {
		v = "running"
	}
	e.okOrMiss(pw.viaDinit)("pipewire service exists in dinit (dinitctl status pipewire)", v)
	r.Set("pipewire_via_dinit", pw.viaDinit)

	e.okOrMiss(s.xdgAutostart)("XDG autostart for arctis-gui present",
		"~/.config/autostart/arctis-gui-autostart.desktop")
	r.Set("xdg_autostart", s.xdgAutostart)
	return r
}

// ── main ──────────────────────────────────────────────────────────────────

// Main is main(); it returns the process exit status (0, or 1 when Python
// would have died with an uncaught exception, reported on stderr).
func (e *Env) Main(stderr io.Writer) (code int) {
	defer func() {
		if r := recover(); r != nil {
			c, ok := r.(crash)
			if !ok {
				panic(r)
			}
			fmt.Fprintf(stderr, "Traceback (most recent call last):\n%s\n", c.msg)
			code = 1
		}
	}()
	eq := strings.Repeat("=", 60)
	e.println(eq)
	e.println("  ASM dinit diagnostic")
	e.println("  Read-only — no changes made to your system")
	e.println(eq)

	ri := e.checkInit()
	rs := e.checkServices()
	rp := e.checkPipewire()
	ra := e.checkASM()
	ru := e.checkUdev()
	dbusOK := e.checkDBus()
	rc := e.checkCorrections(rs, rp)

	s := pwconf.NewObject()
	s.Set("init", ri.comm)
	s.Set("dinitctl_version", strOrNil(ri.dinitctlVersion))
	s.Set("services_present", rs.present)
	s.Set("services_running", rs.running)
	s.Set("services_enabled", rs.enabled)
	s.Set("xdg_autostart", rs.xdgAutostart)
	s.Set("filter_chain_conf_absolute", boolOrNil(rs.fcAbs))
	s.Set("filter_chain_conf_exists", boolOrNil(rs.fcExists))
	s.Set("filter_chain_running", rp.filterChainRunning)
	s.Set("virtual_sinks_visible", rp.virtualSinksVisible)
	s.Set("udev_rules", ru.rules)
	s.Set("udev_uaccess_rules", ru.uaccess)
	s.Set("hrir", ra.hrir)
	s.Set("dbus_ok", dbusOK)
	s.Set("asm_version", strOrNil(ra.version))
	s.Set("pipewire_version", strOrNil(rp.version))
	s.Set("corrections", rc)

	e.println("\n" + eq)
	e.println("  JSON summary")
	e.println(eq)
	e.println(pwconf.JSONDumpsIndent2(s))
	e.println("")
	e.println(eq)
	e.println("  Paste the output above in GitHub issue #25:")
	e.println("  https://github.com/loteran/Arctis-Sound-Manager/issues/25")
	e.println(eq)
	return 0
}
