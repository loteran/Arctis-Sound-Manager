// Package updatecheck is update_checker.py: which way ASM was installed, the
// command that upgrades it, what version its repository (or GitHub) offers,
// the terminal that runs the upgrade, and the in-app wheel install.
//
// System and network access go through Checker's fields, so tests fake both.
package updatecheck

import (
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"syscall"
	"time"
)

// Method is InstallMethod.
type Method string

// InstallMethod members (their Python names).
const (
	RPM     Method = "RPM"
	PACMAN  Method = "PACMAN"
	APT     Method = "APT"
	PIPX    Method = "PIPX"
	PIP     Method = "PIP"
	UNKNOWN Method = "UNKNOWN"
)

// ErrNotFound / ErrTimeout: what Run reports for a missing binary and a
// command over its timeout (FileNotFoundError / SubprocessError).
var (
	ErrNotFound = errors.New("command not found")
	ErrTimeout  = errors.New("command timed out")
)

// Result is a CompletedProcess.
type Result struct {
	RC     int
	Stdout string
}

// Checker holds the injectable system.
type Checker struct {
	// Run is subprocess.run(argv, capture_output=True, text=True, timeout).
	Run func(argv []string, timeout time.Duration) (Result, error)
	// Which is shutil.which ("" when absent).
	Which func(string) string
	// ModulePath is the file whose owning package names ASM's package
	// (Path(__file__).resolve() in Python; the running executable here).
	ModulePath string
	// PipUserInstall is detection signal 1 (the running code lives under the
	// pip user site). A Go binary never does; kept as a hook.
	PipUserInstall func() bool
	// Resolve is Path(p).resolve().
	Resolve func(string) string
	// Get fetches a URL (urllib.request.urlopen(...).read()).
	Get func(url string, headers map[string]string, timeout time.Duration) ([]byte, error)
	// Now is datetime.now(timezone.utc).
	Now func() time.Time
	// CacheFile is _CACHE_FILE.
	CacheFile string
	Log       *slog.Logger
}

// New is a Checker on the real system.
func New(log *slog.Logger) *Checker {
	if log == nil {
		log = slog.Default()
	}
	home, _ := os.UserHomeDir()
	exe, _ := os.Executable()
	if r, err := filepath.EvalSymlinks(exe); err == nil {
		exe = r
	}
	return &Checker{
		Run: ExecRun, ModulePath: exe, Log: log,
		Which: func(n string) string {
			p, err := exec.LookPath(n)
			if err != nil {
				return ""
			}
			if a, err := filepath.Abs(p); err == nil {
				return a
			}
			return p
		},
		PipUserInstall: func() bool { return false },
		Resolve: func(p string) string {
			if r, err := filepath.EvalSymlinks(p); err == nil {
				if a, err := filepath.Abs(r); err == nil {
					return a
				}
				return r
			}
			a, _ := filepath.Abs(p)
			return a
		},
		Get:       HTTPGet,
		Now:       time.Now,
		CacheFile: filepath.Join(home, ".config", "arctis_manager", ".update_check_cache"),
	}
}

// ExecRun is the real Run.
func ExecRun(argv []string, timeout time.Duration) (Result, error) {
	path, err := exec.LookPath(argv[0])
	if err != nil {
		return Result{}, ErrNotFound
	}
	cmd := exec.Command(path, argv[1:]...)
	var out strings.Builder
	cmd.Stdout = &out
	cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
	if err := cmd.Start(); err != nil {
		return Result{}, err
	}
	done := make(chan error, 1)
	go func() { done <- cmd.Wait() }()
	select {
	case err := <-done:
		rc := 0
		if err != nil {
			var ee *exec.ExitError
			if errors.As(err, &ee) {
				rc = ee.ExitCode()
			} else {
				return Result{}, err
			}
		}
		return Result{RC: rc, Stdout: out.String()}, nil
	case <-time.After(timeout):
		_ = syscall.Kill(-cmd.Process.Pid, syscall.SIGKILL)
		<-done
		return Result{}, ErrTimeout
	}
}

// HTTPGet is the real Get.
func HTTPGet(url string, headers map[string]string, timeout time.Duration) ([]byte, error) {
	req, err := http.NewRequest(http.MethodGet, url, nil)
	if err != nil {
		return nil, err
	}
	for k, v := range headers {
		req.Header.Set(k, v)
	}
	resp, err := (&http.Client{Timeout: timeout}).Do(req)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	if resp.StatusCode >= 400 {
		return nil, fmt.Errorf("HTTP Error %d: %s", resp.StatusCode, http.StatusText(resp.StatusCode))
	}
	return io.ReadAll(resp.Body)
}

func (c *Checker) log() *slog.Logger {
	if c.Log == nil {
		return slog.Default()
	}
	return c.Log
}

var ownerQueries = map[Method][]string{
	RPM:    {"rpm", "-qf", "--qf", "%{NAME}"},
	PACMAN: {"pacman", "-Qoq"},
	APT:    {"dpkg", "-S"},
}

func firstLine(s string) string {
	s = strings.TrimSpace(s)
	if i := strings.IndexAny(s, "\r\n"); i >= 0 {
		return s[:i]
	}
	return s
}

// InstalledPackageName is installed_package_name ("" for None).
func (c *Checker) InstalledPackageName(m Method) string {
	q, ok := ownerQueries[m]
	if !ok {
		return ""
	}
	r, err := c.Run(append(append([]string{}, q...), c.ModulePath), 5*time.Second)
	if err != nil || r.RC != 0 || strings.TrimSpace(r.Stdout) == "" {
		return ""
	}
	out := firstLine(r.Stdout)
	if m == APT {
		out = strings.SplitN(out, ":", 2)[0]
	}
	return strings.TrimSpace(out)
}

// DetectAllInstallMethods is detect_all_install_methods.
func (c *Checker) DetectAllInstallMethods() []Method {
	var found []Method
	for _, q := range []struct {
		argv []string
		m    Method
	}{
		{[]string{"rpm", "-q", "arctis-sound-manager"}, RPM},
		{[]string{"pacman", "-Q", "arctis-sound-manager"}, PACMAN},
		{[]string{"dpkg", "-s", "arctis-sound-manager"}, APT},
	} {
		r, err := c.Run(q.argv, 5*time.Second)
		if err != nil {
			continue
		}
		if r.RC == 0 {
			found = append(found, q.m)
			continue
		}
		if c.InstalledPackageName(q.m) != "" {
			found = append(found, q.m)
		}
	}
	if c.Which("pipx") != "" {
		if r, err := c.Run([]string{"pipx", "list", "--short"}, 5*time.Second); err == nil &&
			strings.Contains(r.Stdout, "arctis-sound-manager") {
			found = append(found, PIPX)
		}
	}
	pipUser := c.PipUserInstall != nil && c.PipUserInstall()
	if !pipUser {
		if r, err := c.Run([]string{"bash", "-c", "command -v -a asm-daemon 2>/dev/null"}, 5*time.Second); err == nil {
			bins := map[string]bool{}
			for _, ln := range strings.Split(r.Stdout, "\n") {
				if ln = strings.TrimSpace(ln); ln != "" {
					bins[c.Resolve(ln)] = true
				}
			}
			pipUser = len(bins) > 1
		}
	}
	if pipUser {
		has := false
		for _, m := range found {
			has = has || m == PIP
		}
		if !has {
			found = append(found, PIP)
		}
	}
	return found
}

// DetectInstallMethod is detect_install_method.
func (c *Checker) DetectInstallMethod() Method {
	if m := c.DetectAllInstallMethods(); len(m) > 0 {
		return m[0]
	}
	return PIP
}

var pmTemplates = map[Method]string{
	RPM:    "sudo dnf upgrade --refresh {pkg} && asm-setup",
	PACMAN: "paru -S {pkg} && asm-setup",
	APT:    "sudo apt update && sudo apt upgrade {pkg} && asm-setup",
}

func (c *Checker) pacmanUpgradeCommand(pkg string) string {
	if r, err := c.Run([]string{"pacman", "-Si", pkg}, 5*time.Second); err == nil && r.RC == 0 {
		return "sudo pacman -Syu " + pkg + " && asm-setup"
	}
	for _, h := range []string{"paru", "yay"} {
		if c.Which(h) != "" {
			return h + " -S " + pkg + " && asm-setup"
		}
	}
	return "paru -S " + pkg + " && asm-setup"
}

// PackageManagerCommand is package_manager_command ("" for None).
func (c *Checker) PackageManagerCommand(m Method) string {
	tpl, ok := pmTemplates[m]
	if !ok {
		return ""
	}
	pkg := c.InstalledPackageName(m)
	if pkg == "" {
		pkg = "arctis-sound-manager"
	}
	if m == PACMAN {
		return c.pacmanUpgradeCommand(pkg)
	}
	return strings.ReplaceAll(tpl, "{pkg}", pkg)
}

var repoSetupCommands = map[Method]string{
	APT: "sudo add-apt-repository ppa:loteran/arctis-sound-manager && " +
		"sudo apt update && sudo apt install arctis-sound-manager",
	RPM: "sudo dnf copr enable loteran/arctis-sound-manager && " +
		"sudo dnf install arctis-sound-manager",
	PACMAN: "curl -fsSL https://github.com/loteran/Arctis-Sound-Manager/releases/" +
		"download/pacman-repo/arctis-sound-manager.key -o /tmp/asm.key && " +
		"sudo pacman-key --add /tmp/asm.key && " +
		"sudo pacman-key --lsign-key 76AA4ED4A738B4FF07E170A249F4994D14531BD4 && " +
		`(grep -q '^\[arctis-sound-manager\]' /etc/pacman.conf || ` +
		`printf '\n[arctis-sound-manager]\nServer = https://github.com/` +
		`loteran/Arctis-Sound-Manager/releases/download/pacman-repo\n' | ` +
		"sudo tee -a /etc/pacman.conf >/dev/null) && " +
		"sudo pacman -Sy arctis-sound-manager",
}

// RepoSetupCommand is repo_setup_command ("" for None).
func RepoSetupCommand(m Method) string { return repoSetupCommands[m] }

var dnfHandOrigins = map[string]bool{"@commandline": true, "@@commandline": true, "@system": true,
	"@local": true, "commandline": true, "": true}

// UpgradeSourceAvailable is upgrade_source_available (pkg "" = None).
func (c *Checker) UpgradeSourceAvailable(m Method, pkg string) bool {
	if pkg == "" {
		pkg = c.InstalledPackageName(m)
	}
	if pkg == "" {
		pkg = "arctis-sound-manager"
	}
	switch m {
	case APT:
		r, err := c.Run([]string{"apt-cache", "policy", pkg}, 8*time.Second)
		if err != nil || r.RC != 0 {
			return true
		}
		return strings.Contains(r.Stdout, "://")
	case RPM:
		r, err := c.Run([]string{"dnf", "repoquery", "--installed", "--queryformat", "%{from_repo}", pkg}, 8*time.Second)
		if err != nil || r.RC != 0 {
			return true
		}
		any, none := false, true
		for _, ln := range splitLines(r.Stdout) {
			if o := strings.TrimSpace(ln); o != "" {
				none = false
				if !dnfHandOrigins[strings.ToLower(o)] {
					any = true
				}
			}
		}
		return none || any
	case PACMAN:
		if r, err := c.Run([]string{"pacman", "-Si", pkg}, 5*time.Second); err == nil && r.RC == 0 {
			return true
		}
		return c.Which("paru") != "" || c.Which("yay") != ""
	}
	return true
}

// splitLines is str.splitlines.
func splitLines(s string) []string {
	s = strings.ReplaceAll(s, "\r\n", "\n")
	s = strings.ReplaceAll(s, "\r", "\n")
	lines := strings.Split(s, "\n")
	if len(lines) > 0 && lines[len(lines)-1] == "" {
		lines = lines[:len(lines)-1]
	}
	return lines
}

// NormalizePkgVersion is _normalize_pkg_version.
func NormalizePkgVersion(raw string) string {
	raw = strings.TrimSpace(raw)
	if i := strings.Index(raw, ":"); i >= 0 {
		raw = raw[i+1:]
	}
	return strings.TrimSpace(strings.SplitN(raw, "-", 2)[0])
}

func (c *Checker) runQuery(argv []string) (string, bool) {
	r, err := c.Run(argv, 10*time.Second)
	if err != nil {
		c.log().Debug(fmt.Sprintf("repo version query failed (%s): %v", argv[0], err))
		return "", false
	}
	if r.RC != 0 {
		return "", false
	}
	return r.Stdout, true
}

// RepoAvailableVersion is repo_available_version ("" for None).
func (c *Checker) RepoAvailableVersion(m Method, pkg string) string {
	if m != RPM && m != APT && m != PACMAN {
		return ""
	}
	if pkg == "" {
		pkg = c.InstalledPackageName(m)
	}
	if pkg == "" {
		pkg = "arctis-sound-manager"
	}
	switch m {
	case RPM:
		out, _ := c.runQuery([]string{"dnf", "repoquery", "--quiet", "--available", "--latest-limit", "1",
			"--queryformat", "%{version}", pkg})
		if out == "" {
			return ""
		}
		line := ""
		if strings.TrimSpace(out) != "" {
			ls := splitLines(strings.TrimSpace(out))
			line = ls[len(ls)-1]
		}
		return NormalizePkgVersion(line)
	case APT:
		out, _ := c.runQuery([]string{"apt-cache", "policy", pkg})
		if out == "" {
			return ""
		}
		for _, line := range splitLines(out) {
			key, value, ok := strings.Cut(strings.TrimSpace(line), ":")
			if ok && strings.ToLower(strings.TrimSpace(key)) == "candidate" {
				value = strings.TrimSpace(value)
				if value == "" || strings.HasPrefix(value, "(") {
					return ""
				}
				return NormalizePkgVersion(value)
			}
		}
		return ""
	}
	out, _ := c.runQuery([]string{"pacman", "-Si", pkg})
	if out == "" {
		return ""
	}
	for _, line := range splitLines(out) {
		key, value, ok := strings.Cut(line, ":")
		if ok && strings.ToLower(strings.TrimSpace(key)) == "version" {
			return NormalizePkgVersion(value)
		}
	}
	return ""
}

// ── versions ────────────────────────────────────────────────────────────────

const repo = "loteran/Arctis-Sound-Manager"

var verRE = regexp.MustCompile(`^(\d+)\.(\d+)\.(\d+)([a-z]*)$`)

type version struct {
	n      [3]int
	suffix string
}

// pyStrip is str.strip() (whitespace as Python sees it).
func pyStrip(s string) string { return strings.TrimSpace(s) }

func parseVersion(v string) (version, bool) {
	m := verRE.FindStringSubmatch(pyStrip(v))
	if m == nil {
		return version{}, false
	}
	var out version
	for i := 0; i < 3; i++ {
		n, err := strconv.Atoi(m[i+1])
		if err != nil {
			return version{}, false
		}
		out.n[i] = n
	}
	out.suffix = m[4]
	return out, true
}

// ParseVersion reports whether v is a version _parse_version understands.
func ParseVersion(v string) bool { _, ok := parseVersion(v); return ok }

// VersionGT is _version_gt.
func VersionGT(a, b string) bool {
	pa, ok1 := parseVersion(a)
	pb, ok2 := parseVersion(b)
	if !ok1 || !ok2 {
		return false
	}
	if pa.n != pb.n {
		for i := 0; i < 3; i++ {
			if pa.n[i] != pb.n[i] {
				return pa.n[i] > pb.n[i]
			}
		}
	}
	if pa.suffix == pb.suffix {
		return false
	}
	if pa.suffix == "" {
		return true
	}
	if pb.suffix == "" {
		return false
	}
	return pa.suffix > pb.suffix
}

// Offer is UpdateCheckWorker.result: (version, url, wheel_url); all empty
// when there is nothing newer.
type Offer struct {
	Version  string `json:"version"`
	URL      string `json:"url"`
	WheelURL string `json:"wheel_url"`
}

// Check is UpdateCheckWorker.run (any failure → no offer).
func (c *Checker) Check(current string, force bool) (o Offer) {
	defer func() {
		if r := recover(); r != nil {
			c.log().Debug(fmt.Sprintf("Update check failed: %v", r))
			o = Offer{}
		}
	}()
	if !ParseVersion(current) {
		return Offer{}
	}
	offered, url, wheel, ok := c.repoOffer()
	if !ok {
		var err error
		offered, url, wheel, err = c.githubOffer(current, force)
		if err != nil {
			c.log().Debug(fmt.Sprintf("Update check failed: %v", err))
			return Offer{}
		}
	} else {
		isPacman := false
		for _, m := range c.DetectAllInstallMethods() {
			isPacman = isPacman || m == PACMAN
		}
		if isPacman {
			if gv, gu, _, err := c.githubOffer(current, force); err != nil {
				c.log().Debug(fmt.Sprintf("GitHub fetch failed during pacman max: %v", err))
			} else if gv != "" && VersionGT(gv, offered) {
				offered, url = gv, gu
			}
		}
	}
	if offered == "" {
		return Offer{}
	}
	if VersionGT(offered, current) {
		return Offer{offered, url, wheel}
	}
	return Offer{}
}

func (c *Checker) repoOffer() (string, string, string, bool) {
	for _, m := range c.DetectAllInstallMethods() {
		if v := c.RepoAvailableVersion(m, ""); v != "" && ParseVersion(v) {
			return v, "https://github.com/" + repo + "/releases/tag/v" + v, "", true
		}
	}
	return "", "", "", false
}

func (c *Checker) githubOffer(current string, force bool) (string, string, string, error) {
	if !force {
		if v, u, w, ok := c.readCache(); ok {
			return v, u, w, nil
		}
	}
	v, u, w, err := c.fetch(current)
	if err != nil {
		return "", "", "", err
	}
	if v != "" {
		c.writeCache(v, u, w)
	}
	return v, u, w, nil
}

type cacheData struct {
	LastCheck     string `json:"last_check"`
	LatestVersion string `json:"latest_version"`
	ReleaseURL    string `json:"release_url"`
	WheelURL      string `json:"wheel_url"`
}

func (c *Checker) readCache() (string, string, string, bool) {
	b, err := os.ReadFile(c.CacheFile)
	if err != nil {
		return "", "", "", false
	}
	var raw map[string]any
	if json.Unmarshal(b, &raw) != nil {
		return "", "", "", false
	}
	lc, ok1 := raw["last_check"].(string)
	lv, ok2 := raw["latest_version"].(string)
	ru, ok3 := raw["release_url"].(string)
	if !ok1 || !ok2 || !ok3 {
		return "", "", "", false
	}
	last, err := parseISO(lc)
	if err != nil {
		return "", "", "", false
	}
	if c.Now().Sub(last).Hours() < 24 {
		wu, _ := raw["wheel_url"].(string)
		return lv, ru, wu, true
	}
	return "", "", "", false
}

// parseISO is datetime.fromisoformat for what _write_cache writes.
func parseISO(s string) (time.Time, error) {
	for _, l := range []string{"2006-01-02T15:04:05.999999-07:00", "2006-01-02T15:04:05-07:00",
		"2006-01-02T15:04:05.999999", "2006-01-02T15:04:05"} {
		if t, err := time.Parse(l, s); err == nil {
			return t, nil
		}
	}
	return time.Time{}, fmt.Errorf("Invalid isoformat string: %q", s)
}

// pyISO is datetime.isoformat() of an aware UTC datetime.
func pyISO(t time.Time) string {
	t = t.UTC()
	if t.Nanosecond()/1000 == 0 {
		return t.Format("2006-01-02T15:04:05") + "+00:00"
	}
	return t.Format("2006-01-02T15:04:05.000000") + "+00:00"
}

func (c *Checker) writeCache(v, u, w string) {
	_ = os.MkdirAll(filepath.Dir(c.CacheFile), 0o777)
	// json.dumps with its default separators and key order.
	q := func(s string) string { b, _ := json.Marshal(s); return pyJSONString(string(b)) }
	_ = os.WriteFile(c.CacheFile, []byte(`{"last_check": `+q(pyISO(c.Now()))+`, "latest_version": `+q(v)+
		`, "release_url": `+q(u)+`, "wheel_url": `+q(w)+`}`), 0o666)
}

// pyJSONString re-escapes Go's JSON string the way json.dumps (ensure_ascii)
// writes it.
func pyJSONString(goJSON string) string {
	var s string
	_ = json.Unmarshal([]byte(goJSON), &s)
	var b strings.Builder
	b.WriteByte('"')
	for _, r := range s {
		switch {
		case r == '"':
			b.WriteString(`\"`)
		case r == '\\':
			b.WriteString(`\\`)
		case r == '\n':
			b.WriteString(`\n`)
		case r == '\r':
			b.WriteString(`\r`)
		case r == '\t':
			b.WriteString(`\t`)
		case r == '\b':
			b.WriteString(`\b`)
		case r == '\f':
			b.WriteString(`\f`)
		case r < 0x20 || (r >= 0x7f && r <= 0xffff):
			fmt.Fprintf(&b, `\u%04x`, r)
		case r > 0xffff:
			r -= 0x10000
			fmt.Fprintf(&b, `\u%04x\u%04x`, 0xd800+(r>>10), 0xdc00+(r&0x3ff))
		default:
			b.WriteRune(r)
		}
	}
	b.WriteByte('"')
	return b.String()
}

type release struct {
	TagName string `json:"tag_name"`
	HTMLURL string `json:"html_url"`
	Draft   bool   `json:"draft"`
	Assets  []struct {
		Name string `json:"name"`
		URL  string `json:"browser_download_url"`
	} `json:"assets"`
}

func findWheelURL(r release) string {
	for _, a := range r.Assets {
		if strings.HasSuffix(a.Name, ".whl") && strings.Contains(a.Name, "arctis_sound_manager") {
			return a.URL
		}
	}
	return ""
}

func (c *Checker) fetch(current string) (string, string, string, error) {
	beta := strings.Contains(current, "b") || strings.Contains(current, "dev")
	url := "https://api.github.com/repos/" + repo + "/releases/latest"
	if beta {
		url = "https://api.github.com/repos/" + repo + "/releases?per_page=5"
	}
	body, err := c.Get(url, map[string]string{"Accept": "application/vnd.github+json"}, 5*time.Second)
	if err != nil {
		return "", "", "", err
	}
	if beta {
		var rels []release
		if err := json.Unmarshal(body, &rels); err != nil {
			return "", "", "", err
		}
		for _, r := range rels {
			if !r.Draft {
				return strings.TrimLeft(r.TagName, "v"), r.HTMLURL, findWheelURL(r), nil
			}
		}
		return "", "", "", nil
	}
	var r release
	if err := json.Unmarshal(body, &r); err != nil {
		return "", "", "", err
	}
	if r.TagName == "" {
		return "", "", "", errors.New("'tag_name'")
	}
	return strings.TrimLeft(r.TagName, "v"), r.HTMLURL, findWheelURL(r), nil
}

// ── terminal / install ──────────────────────────────────────────────────────

var terminalCandidates = []struct {
	bin  string
	args []string
}{
	{"konsole", []string{"-e", "bash", "-c"}},
	{"gnome-terminal", []string{"--", "bash", "-c"}},
	{"xfce4-terminal", []string{"--hold", "-x", "bash", "-c"}},
	{"mate-terminal", []string{"--", "bash", "-c"}},
	{"xterm", []string{"-e", "bash", "-c"}},
	{"kitty", []string{"bash", "-c"}},
	{"alacritty", []string{"-e", "bash", "-c"}},
	{"foot", []string{"bash", "-c"}},
}

var terminalsWithoutHold = map[string]bool{"konsole": true, "xterm": true, "kitty": true, "alacritty": true, "foot": true}

// BuildTerminalCmd is build_terminal_cmd (nil for None).
func BuildTerminalCmd(which func(string) string, inner string) []string {
	for _, t := range terminalCandidates {
		if which(t.bin) != "" {
			if terminalsWithoutHold[t.bin] {
				inner = inner + `; echo; read -rp "Press Enter to close…"`
			}
			return append(append([]string{t.bin}, t.args...), inner)
		}
	}
	return nil
}

// InstallWheel is UpdateInstallWorker.run: (success, message).
func (c *Checker) InstallWheel(wheelURL string) (ok bool, msg string) {
	defer func() {
		if r := recover(); r != nil {
			ok, msg = false, fmt.Sprint(r)
		}
	}()
	tmp, err := os.MkdirTemp("", "asm_update_")
	if err != nil {
		return false, err.Error()
	}
	name := wheelURL[strings.LastIndex(wheelURL, "/")+1:]
	wheel := filepath.Join(tmp, name)
	c.log().Info("Downloading " + wheelURL)
	data, err := c.Get(wheelURL, nil, 30*time.Second)
	if err == nil {
		err = os.WriteFile(wheel, data, 0o666)
	}
	if err != nil {
		os.RemoveAll(tmp)
		c.log().Error(fmt.Sprintf("Update install failed: %v", err))
		return false, err.Error()
	}
	var argv []string
	if pipx := c.Which("pipx"); pipx != "" {
		c.log().Info("Installing via pipx")
		argv = []string{pipx, "install", wheel, "--force"}
	} else {
		c.log().Info("Installing via pip")
		pip := c.Which("pip3")
		if pip == "" {
			pip = c.Which("pip")
		}
		if pip != "" {
			argv = []string{pip, "install", "--user", "--force-reinstall", wheel}
		} else {
			argv = []string{"python3", "-m", "pip", "install", "--user", "--force-reinstall", wheel}
		}
	}
	r, stderr, err := c.runStderr(argv, 120*time.Second)
	os.RemoveAll(tmp)
	if err != nil {
		c.log().Error(fmt.Sprintf("Update install failed: %v", err))
		return false, err.Error()
	}
	if r == 0 {
		_ = os.Remove(c.CacheFile)
		return true, ""
	}
	c.log().Error("Install failed: " + stderr)
	lines := strings.Split(strings.TrimSpace(stderr), "\n")
	return false, lines[len(lines)-1]
}

// runStderr runs argv capturing stderr (the wheel install reports through it).
func (c *Checker) runStderr(argv []string, timeout time.Duration) (int, string, error) {
	path, err := exec.LookPath(argv[0])
	if err != nil {
		return 0, "", fmt.Errorf("[Errno 2] No such file or directory: '%s'", argv[0])
	}
	cmd := exec.Command(path, argv[1:]...)
	var serr strings.Builder
	cmd.Stderr = &serr
	cmd.Stdout = io.Discard
	if err := cmd.Start(); err != nil {
		return 0, "", err
	}
	done := make(chan error, 1)
	go func() { done <- cmd.Wait() }()
	select {
	case err := <-done:
		var ee *exec.ExitError
		if errors.As(err, &ee) {
			return ee.ExitCode(), serr.String(), nil
		}
		if err != nil {
			return 0, "", err
		}
		return 0, serr.String(), nil
	case <-time.After(timeout):
		_ = cmd.Process.Kill()
		return 0, "", fmt.Errorf("Command '%v' timed out after %d seconds", argv, int(timeout.Seconds()))
	}
}
