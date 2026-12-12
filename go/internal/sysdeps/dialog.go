package sysdeps

import (
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strconv"
	"strings"

	"github.com/loteran/arctis-sound-manager/go/internal/pyfmt"
)

// The non-widget logic of gui/system_deps_dialog.py.

// ImmutableHostScripts is _IMMUTABLE_HOST_SCRIPTS.
var ImmutableHostScripts = map[string]string{
	"bazzite": "bazzite.sh",
	"fedora":  "silverblue.sh",
	"steamos": "steamos.sh",
}

// ImmutableFallbackScript is _IMMUTABLE_FALLBACK_SCRIPT.
const ImmutableFallbackScript = "silverblue.sh"

// ImmutableScriptFor is _immutable_host_script with the host's
// immutability already answered: "" = None (the host takes normal installs).
func ImmutableScriptFor(immutable bool, hostDistroID string) string {
	if !immutable {
		return ""
	}
	if hostDistroID == "" {
		return ImmutableFallbackScript
	}
	if v, ok := ImmutableHostScripts[strings.ToLower(hostDistroID)]; ok {
		return v
	}
	return ImmutableFallbackScript
}

// ImmutableHostScript is _immutable_host_script (asks the host).
func (s *System) ImmutableHostScript(hostDistroID string) string {
	return ImmutableScriptFor(s.HostIsImmutable(), hostDistroID)
}

// ScriptLine is the README's host-side line for a distrobox script.
func ScriptLine(script string) string {
	return "bash <(curl -fsSL https://raw.githubusercontent.com/" +
		"loteran/Arctis-Sound-Manager/main/scripts/distrobox/" + script + ")"
}

// IsUserRun is _is_user_run: commands that must run as the invoking user,
// never through pkexec/sudo.
func IsUserRun(argv []string) bool {
	if len(argv) == 0 {
		return false
	}
	switch argv[0] {
	case "asm-setup", "asm-cli", "paru", "systemctl":
		return true
	}
	has := func(x string) bool {
		for _, a := range argv {
			if a == x {
				return true
			}
		}
		return false
	}
	if (argv[0] == "pip" || argv[0] == "pip3") && has("--user") {
		return true
	}
	if argv[0] == "python3" && has("pip") && has("--user") {
		return true
	}
	return false
}

// BatchByPkgmgr is _batch_by_pkgmgr: one install per package manager (so
// one elevation prompt), multi-step bash commands passed through.
func BatchByPkgmgr(commands [][]string) [][]string {
	var order []string
	groups := map[string][]string{}
	var batches [][]string
	for _, argv := range commands {
		head := argv[0]
		if head == "bash" {
			batches = append(batches, argv)
			continue
		}
		if _, ok := groups[head]; !ok {
			order = append(order, head)
		}
		groups[head] = append(groups[head], argv[len(argv)-1])
	}
	for _, mgr := range order {
		pkgs := groups[mgr]
		switch mgr {
		case "dnf":
			batches = append(batches, append([]string{"dnf", "install", "-y"}, pkgs...))
		case "apt-get":
			batches = append(batches, append([]string{"apt-get", "install", "-y"}, pkgs...))
		case "pacman":
			batches = append(batches, append([]string{"pacman", "-S", "--noconfirm"}, pkgs...))
		default:
			batches = append(batches, append([]string{mgr, "install", "-y"}, pkgs...))
		}
	}
	return batches
}

// SkipMarkerPath is _SKIP_MARKER under home.
func SkipMarkerPath(home string) string {
	return filepath.Join(home, ".config", "arctis_manager", ".skip_deps_check")
}

// SkipMarkerMatches is _skip_marker_matches_version.
func SkipMarkerMatches(path, version string) bool {
	b, err := os.ReadFile(path)
	if err != nil {
		return false
	}
	return pyfmt.Strip(string(b)) == version
}

// WriteSkipMarker is _write_skip_marker.
func WriteSkipMarker(path, version string) error {
	if err := os.MkdirAll(filepath.Dir(path), 0o777); err != nil {
		return err
	}
	return os.WriteFile(path, []byte(version), 0o666)
}

// PacmanMirrorErrorRE is _PACMAN_MIRROR_ERROR_RE.
var PacmanMirrorErrorRE = regexp.MustCompile(`(?i)returned error: 404` +
	`|failed to retrieve` +
	`|echec de recuperation` +
	`|erreur.*recuperation` +
	`|transaction.*failed.*retrieve`)

// ShouldShowDialog is should_show_dialog (skip marker at skipPath, ASM
// version).
func (s *System) ShouldShowDialog(skipPath, version string) bool {
	if SkipMarkerMatches(skipPath, version) {
		return false
	}
	return len(Failing(s.RunAllChecks(), Degraded)) > 0
}

var shUnsafe = regexp.MustCompile(`[^\w@%+=:,./-]`)

// ShlexQuote is shlex.quote.
func ShlexQuote(s string) string {
	if s == "" {
		return "''"
	}
	if !shUnsafe.MatchString(s) {
		return s
	}
	return "'" + strings.ReplaceAll(s, "'", `'"'"'`) + "'"
}

// ShlexJoin is shlex.join.
func ShlexJoin(argv []string) string {
	q := make([]string, len(argv))
	for i, a := range argv {
		q[i] = ShlexQuote(a)
	}
	return strings.Join(q, " ")
}

// CopyLine is _DepRow._copy_command's clipboard line ("" when argv is nil).
func CopyLine(argv []string, isHostScope, inContainer bool) string {
	if len(argv) == 0 {
		return ""
	}
	cmd := ShlexJoin(argv)
	if IsUserRun(argv) {
		return cmd
	}
	line := "sudo " + cmd
	if inContainer && isHostScope {
		line = "distrobox-host-exec " + line
	}
	return line
}

// Msg is one status / label text: an i18n key of section "ui" with its
// format arguments (Count set → translate_plural), or a literal Text (the
// Python dialog's untranslated f-strings).
type Msg struct {
	Key   string            `json:"key,omitempty"`
	Args  map[string]string `json:"args,omitempty"`
	Count *int              `json:"count,omitempty"`
	Text  string            `json:"text,omitempty"`
}

func keyMsg(key string, kv ...string) Msg {
	m := Msg{Key: key}
	if len(kv) > 0 {
		m.Args = map[string]string{}
		for i := 0; i+1 < len(kv); i += 2 {
			m.Args[kv[i]] = kv[i+1]
		}
	}
	return m
}

func textMsg(t string) Msg { return Msg{Text: t} }

// pyNone renders an optional string the way str.format renders None.
func pyNone(s string) string {
	if s == "" {
		return "None"
	}
	return s
}

// Row is everything one _DepRow shows.
type Row struct {
	Name       string   `json:"name"`
	Severity   Severity `json:"severity"`
	Feature    string   `json:"feature"`
	UserAction string   `json:"user_action,omitempty"`
	Scope      Scope    `json:"scope"`
	// Argv is the install command (nil when there is no button).
	Argv []string `json:"argv"`
	// Action is the button label key: "run" / "install" ("" = no button).
	Action string `json:"action,omitempty"`
	// NoPath is the label shown instead of a button.
	NoPath *Msg `json:"no_path,omitempty"`
	// ImmutableScript is set when the row points at a distrobox script.
	ImmutableScript string `json:"immutable_script,omitempty"`
	// CopyLine is what "Copy cmd" copies; CopyEnabled whether it can.
	CopyLine    string `json:"copy_line"`
	CopyEnabled bool   `json:"copy_enabled"`
}

// RowView is _DepRow.__init__.
func (s *System) RowView(r CheckResult, hostDistroID string) Row {
	c := r.Check
	row := Row{Name: c.Name, Severity: c.Severity, Feature: c.Feature, UserAction: c.UserAction, Scope: c.Scope}
	argv := s.InstallCommandFor(c)
	isHost := c.Scope == ScopeHost
	inContainer := s.RunningInContainer()
	script := ""
	if argv != nil && isHost && !IsUserRun(argv) && inContainer {
		script = s.ImmutableHostScript(hostDistroID)
		if script != "" {
			argv = nil
		}
	}
	if argv != nil {
		row.Argv = argv
		row.Action = "install"
		switch argv[0] {
		case "asm-setup", "asm-cli", "systemctl":
			row.Action = "run"
		}
	} else if script != "" {
		m := keyMsg("sysdeps_immutable_host", "host", pyNone(hostDistroID), "script", script)
		row.NoPath = &m
		row.ImmutableScript = script
		row.CopyLine, row.CopyEnabled = ScriptLine(script), true
	} else {
		m := keyMsg("no_install_path")
		row.NoPath = &m
	}
	if script == "" {
		row.CopyEnabled = argv != nil
		row.CopyLine = CopyLine(argv, isHost, inContainer)
	}
	return row
}

// View is the whole dialog after a _refresh.
type View struct {
	Distro       string `json:"distro"`
	InContainer  bool   `json:"in_container"`
	HostDistro   string `json:"host_distro"`
	Sub          Msg    `json:"sub"`
	Rows         []Row  `json:"rows"`
	AllPass      bool   `json:"all_pass"`
	InstallAllOK bool   `json:"install_all_enabled"`
	Status       Msg    `json:"status"`
}

// SubText is SystemDepsDialog._sysdeps_sub_text.
func (s *System) SubText(hostDistroID string) Msg {
	d := s.DetectDistro()
	if !s.RunningInContainer() {
		return keyMsg("sysdeps_sub", "distro", d)
	}
	if hostDistroID != "" {
		return keyMsg("sysdeps_sub_container", "container_distro", d, "host_distro", hostDistroID)
	}
	return keyMsg("sysdeps_sub_container_unknown_host", "container_distro", d)
}

// DialogHostDistro is the dialog's _host_distro_id, looked up once per
// dialog: host_distro() in a container, "" (None) otherwise.
func (s *System) DialogHostDistro() string {
	if s.RunningInContainer() {
		return s.HostDistro()
	}
	return ""
}

// Refresh is SystemDepsDialog._refresh: re-probe (fresh host LADSPA
// cache), run every check and build the rows. It returns the results the
// install actions work from.
func (s *System) Refresh(hostDistroID string) (View, []CheckResult) {
	s.ResetHostLadspaCache()
	results := s.RunAllChecks()
	v := View{Distro: s.DetectDistro(), InContainer: s.RunningInContainer(), HostDistro: hostDistroID,
		Sub: s.SubText(hostDistroID), Rows: []Row{}}
	bad := Failing(results, Degraded)
	if len(bad) == 0 {
		v.AllPass = true
		v.Status = keyMsg("all_checks_pass")
		return v, results
	}
	sort.SliceStable(bad, func(i, j int) bool {
		return bad[i].Check.Severity == Blocking && bad[j].Check.Severity != Blocking
	})
	for _, r := range bad {
		v.Rows = append(v.Rows, s.RowView(r, hostDistroID))
	}
	for _, r := range bad {
		if r.Check.Scope != ScopeHost && s.InstallCommandFor(r.Check) != nil {
			v.InstallAllOK = true
			break
		}
	}
	n := len(bad)
	v.Status = Msg{Key: "issue_count", Count: &n}
	return v, results
}

// ── install actions (_install_one / _install_all / _run_with_pkexec) ─────

// Driver runs the dialog's install actions. The hooks are the dialog: a
// status line, the busy state, the elevated process (merged output and
// exit code, like the QProcess), the un-elevated worker and the refresh.
type Driver struct {
	S            *System
	HostDistroID string
	Status       func([]Msg)
	Busy         func(bool)
	Elevate      func(argv []string) (output string, code int)
	User         func(cmds [][]string)
	Refresh      func()
}

// PacmanResync is the forced DB refresh prepended on a mirror error.
var PacmanResync = []string{"pacman", "-Syy", "--noconfirm"}

// InstallOne is _install_one.
func (d *Driver) InstallOne(r CheckResult) {
	argv := d.S.InstallCommandFor(r.Check)
	if argv == nil {
		d.Status([]Msg{textMsg("No automatic install path for '" + r.Check.Name + "' on this distro.")})
		return
	}
	d.run([][]string{argv}, r.Check.Name, r.Check.Scope == ScopeHost, nil, false)
}

// InstallAll is _install_all over the last refresh's results.
func (d *Driver) InstallAll(results []CheckResult) {
	bad := Failing(results, Degraded)
	if len(bad) == 0 {
		return
	}
	var internals, hostSide, containerSide [][]string
	var skipped, blocked []string
	for _, r := range bad {
		argv := d.S.InstallCommandFor(r.Check)
		if argv == nil {
			skipped = append(skipped, r.Check.Name)
			continue
		}
		if !IsUserRun(argv) && r.Check.Scope == ScopeHost && d.S.RunningInContainer() {
			if d.S.ImmutableHostScript(d.HostDistroID) != "" {
				blocked = append(blocked, r.Check.Name)
				continue
			}
		}
		if IsUserRun(argv) {
			internals = append(internals, argv)
			continue
		}
		if r.Check.Scope == ScopeContainer && d.S.RunningInContainer() {
			containerSide = append(containerSide, argv)
		} else {
			hostSide = append(hostSide, argv)
		}
	}
	var notices []Msg
	if len(skipped) > 0 {
		notices = append(notices, keyMsg("sysdeps_no_path_for", "names", strings.Join(skipped, ", ")))
	}
	if len(blocked) > 0 {
		h := d.HostDistroID
		if h == "" {
			h = "?"
		}
		notices = append(notices, keyMsg("sysdeps_immutable_blocked", "host", h, "names", strings.Join(blocked, ", ")))
	}
	if len(notices) > 0 {
		d.Status(notices)
	}
	type run struct {
		cmds [][]string
		host bool
	}
	var runs []run
	if b := BatchByPkgmgr(containerSide); len(b) > 0 {
		runs = append(runs, run{b, false})
	}
	if b := BatchByPkgmgr(hostSide); len(b) > 0 {
		runs = append(runs, run{b, true})
	}
	if len(runs) == 0 {
		if len(internals) > 0 {
			d.run(internals, "all missing deps", true, nil, false)
		}
		return
	}
	last := &runs[len(runs)-1]
	last.cmds = append(append([][]string{}, last.cmds...), internals...)
	var start func(i int)
	start = func(i int) {
		var then func()
		if i+1 < len(runs) {
			then = func() { start(i + 1) }
		}
		d.run(runs[i].cmds, "all missing deps", runs[i].host, then, false)
	}
	start(0)
}

// ElevatedArgv is the process _run_with_pkexec starts: prefix + the one
// command as is, or prefix + sh -c "<shlex-joined> && …" for several.
func ElevatedArgv(prefix []string, elevated [][]string) []string {
	out := append([]string{}, prefix...)
	if len(elevated) == 1 {
		return append(out, elevated[0]...)
	}
	parts := make([]string, len(elevated))
	for i, a := range elevated {
		parts[i] = ShlexJoin(a)
	}
	return append(out, "sh", "-c", strings.Join(parts, " && "))
}

// run is _run_with_pkexec.
func (d *Driver) run(commands [][]string, context string, host bool, then func(), mirrorRetry bool) {
	var elevated, userLocal [][]string
	for _, argv := range commands {
		if IsUserRun(argv) {
			userLocal = append(userLocal, argv)
		} else {
			elevated = append(elevated, argv)
		}
	}
	installing := []Msg{textMsg("Installing: " + context + "…")}
	if len(elevated) == 0 {
		d.Busy(true)
		d.Status(installing)
		d.User(userLocal)
		d.Busy(false)
		d.Refresh()
		return
	}
	prefix := []string{"pkexec"}
	inContainer := d.S.RunningInContainer()
	switch {
	case inContainer && !host:
		prefix = []string{"sudo", "-n"}
	case inContainer:
		hp, ok := d.S.HostExec()
		if !ok || len(hp) == 0 {
			d.Status([]Msg{keyMsg("sysdeps_container_no_host")})
			return
		}
		prefix = append(append([]string{}, hp...), "pkexec")
	case !d.S.which("pkexec"):
		d.Status([]Msg{keyMsg("sysdeps_no_pkexec")})
		return
	}
	d.Busy(true)
	d.Status(installing)
	usesPacman := false
	for _, a := range elevated {
		if a[0] == "pacman" {
			usesPacman = true
		}
	}
	output, code := d.Elevate(ElevatedArgv(prefix, elevated))
	if code != 0 {
		if !mirrorRetry && usesPacman && PacmanMirrorErrorRE.MatchString(output) {
			d.S.Log.Warn("pacman 404 mirror error detected — forcing -Syy and retrying")
			d.Status([]Msg{textMsg("Mirror out of sync (404) — refreshing package databases…")})
			retry := append([][]string{PacmanResync}, elevated...)
			d.run(append(retry, userLocal...), context, host, then, true)
			return
		}
		d.Status([]Msg{textMsg("Install failed (pkexec exit " + strconv.Itoa(code) + "). " +
			"Try 'Copy cmd' on individual rows and run them in a terminal.")})
		d.Busy(false)
		d.Refresh()
		return
	}
	switch {
	case len(userLocal) > 0:
		d.User(userLocal)
		d.Busy(false)
		d.Refresh()
	case then != nil:
		then()
	default:
		d.Busy(false)
		d.Refresh()
	}
}
