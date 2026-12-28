package sonarrt

import (
	"io"
	"log/slog"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"sort"
	"strings"
	"time"
	"unicode/utf8"

	"github.com/loteran/arctis-sound-manager/go/internal/pw"
	"github.com/loteran/arctis-sound-manager/go/internal/pyfmt"
)

// DefaultLadspaDirs is system_deps_checker._LADSPA_DIRS.
var DefaultLadspaDirs = []string{
	"/usr/lib64/ladspa",
	"/usr/lib/ladspa",
	"/usr/lib/x86_64-linux-gnu/ladspa",
}

// DeepFilterGlob is _DEEPFILTER_GLOB.
const DeepFilterGlob = "libdeep_filter_ladspa*.so"

var deepFilterVerRE = regexp.MustCompile(`libdeep_filter_ladspa-([0-9]+)\.([0-9]+)\.([0-9]+)`)

// Plugins resolves LADSPA plugins the way the filter-chain confs reference
// them: system_deps_checker._find_ladspa_plugin /
// _find_best_deepfilter_ladspa (host dirs first inside a container) and
// sonar_to_pipewire._ladspa_plugin_ref / _deepfilter_plugin_ref (container
// staging into ~/.ladspa, #100/#181). Its LadspaRef / DeepFilterRef are
// pwconf.Env's hooks.
type Plugins struct {
	// Home is Path.home().
	Home string
	// LookupEnv is os.environ.get (nil = os.LookupEnv).
	LookupEnv func(string) (string, bool)
	// DockerEnv is the /.dockerenv probe path ("" = "/.dockerenv").
	DockerEnv string
	// SystemDirs is _LADSPA_DIRS (nil = DefaultLadspaDirs).
	SystemDirs []string
	// Run runs the host listing (distrobox-host-exec sh -c …, 5 s).
	Run pw.Runner
	// Which is shutil.which ("" = absent; nil = exec.LookPath).
	Which func(string) string
	Log   *slog.Logger

	hostCache  []string
	hostCached bool
}

func (p *Plugins) log() *slog.Logger {
	if p.Log != nil {
		return p.Log
	}
	return slog.New(slog.NewTextHandler(io.Discard, nil))
}

func (p *Plugins) env(k string) (string, bool) {
	if p.LookupEnv != nil {
		return p.LookupEnv(k)
	}
	return os.LookupEnv(k)
}

func (p *Plugins) systemDirs() []string {
	if p.SystemDirs != nil {
		return p.SystemDirs
	}
	return DefaultLadspaDirs
}

// ContainerEnv is bug_reporter._detect_container_env: "native", "docker",
// "flatpak (…)", "snap (…)", "distrobox (…)" or "container (…)".
func (p *Plugins) ContainerEnv() string {
	if v, _ := p.env("FLATPAK_ID"); v != "" {
		return "flatpak (FLATPAK_ID=" + v + ")"
	}
	if v, _ := p.env("SNAP"); v != "" {
		return "snap (SNAP=" + v + ")"
	}
	c, _ := p.env("container")
	dep, _ := p.env("DISTROBOX_ENTER_PATH")
	cid, _ := p.env("CONTAINER_ID")
	if c == "distrobox" || dep != "" || cid != "" {
		name, ok := p.env("CONTAINER_ID")
		if !ok {
			name = "?"
		}
		cc := c
		if cc == "" {
			cc = "?"
		}
		return "distrobox (container=" + cc + ", CONTAINER_ID=" + name + ")"
	}
	if c != "" {
		return "container (" + c + ")"
	}
	de := p.DockerEnv
	if de == "" {
		de = "/.dockerenv"
	}
	if exists(de) {
		return "docker"
	}
	return "native"
}

func (p *Plugins) inContainer() bool { return p.ContainerEnv() != "native" }

// hostExec is container.host_exec(): nil + ok=false when in a container
// with no way out.
func (p *Plugins) hostExec() ([]string, bool) {
	if !p.inContainer() {
		return nil, true
	}
	which := p.Which
	if which == nil {
		which = func(n string) string {
			s, err := exec.LookPath(n)
			if err != nil {
				return ""
			}
			return s
		}
	}
	if f := which("distrobox-host-exec"); f != "" {
		return []string{f}, true
	}
	return nil, false
}

// ResetHostCache is _reset_host_ladspa_cache.
func (p *Plugins) ResetHostCache() { p.hostCache, p.hostCached = nil, false }

// hostLadspaFiles is _host_ladspa_files, sorted (the callers sort).
func (p *Plugins) hostLadspaFiles() []string {
	if !p.inContainer() {
		return nil
	}
	if p.hostCached {
		return p.hostCache
	}
	p.hostCached, p.hostCache = true, nil
	prefix, _ := p.hostExec()
	if len(prefix) == 0 || p.Run == nil {
		return nil
	}
	var q []string
	for _, d := range p.systemDirs() {
		q = append(q, pyfmt.ReprString(d))
	}
	script := "for d in " + strings.Join(q, " ") + "; do " +
		"if [ -d \"$d\" ]; then " +
		"find \"$d\" -maxdepth 1 -type f -name '*.so' -printf '%p\\n' 2>/dev/null; " +
		"fi; " +
		"done"
	argv := append(append([]string{}, prefix...), "sh", "-c", script)
	res, err := p.Run.Run(pw.Cmd{Argv: argv, Timeout: 5 * time.Second})
	if err != nil || res.Code != 0 || !utf8.Valid(res.Stdout) {
		return nil
	}
	set := map[string]bool{}
	for _, line := range pyfmt.Splitlines(string(res.Stdout)) {
		if s := pyfmt.Strip(line); s != "" {
			set[s] = true
		}
	}
	for s := range set {
		p.hostCache = append(p.hostCache, s)
	}
	sort.Strings(p.hostCache)
	return p.hostCache
}

// SearchDirs is _ladspa_search_dirs: LADSPA_PATH, ~/.ladspa, system dirs.
func (p *Plugins) SearchDirs() []string {
	var dirs []string
	lp, _ := p.env("LADSPA_PATH")
	for _, d := range strings.Split(lp, ":") {
		if d != "" {
			dirs = append(dirs, d)
		}
	}
	dirs = append(dirs, filepath.Join(p.Home, ".ladspa"))
	dirs = append(dirs, p.systemDirs()...)
	seen := map[string]bool{}
	var out []string
	for _, d := range dirs {
		if !seen[d] {
			seen[d] = true
			out = append(out, d)
		}
	}
	return out
}

// listDir is Path.iterdir(): entries in directory order.
func listDir(d string) ([]string, bool) {
	st, err := os.Stat(d)
	if err != nil || !st.IsDir() {
		return nil, false
	}
	f, err := os.Open(d)
	if err != nil {
		return nil, true
	}
	defer f.Close()
	names, err := f.Readdirnames(-1)
	if err != nil {
		return nil, true
	}
	return names, true
}

func isFile(path string) bool {
	st, err := os.Stat(path)
	return err == nil && st.Mode().IsRegular()
}

// FindLadspaPlugin is _find_ladspa_plugin: the first .so matching pattern
// (host system dirs first inside a container), "" when none.
func (p *Plugins) FindLadspaPlugin(pattern string) string {
	if p.inContainer() {
		for _, path := range p.hostLadspaFiles() {
			if fnmatch(path[strings.LastIndex(path, "/")+1:], pattern) {
				return path
			}
		}
	}
	for _, d := range p.SearchDirs() {
		names, ok := listDir(d)
		if !ok {
			continue
		}
		base := pathlibStr(d)
		for _, n := range names {
			full := joinPath(base, n)
			if isFile(full) && fnmatch(n, pattern) {
				return full
			}
		}
	}
	return ""
}

// cmpDigits compares two ASCII digit strings numerically.
func cmpDigits(a, b string) int {
	a, b = strings.TrimLeft(a, "0"), strings.TrimLeft(b, "0")
	if len(a) != len(b) {
		if len(a) < len(b) {
			return -1
		}
		return 1
	}
	return strings.Compare(a, b)
}

// FindBestDeepFilter is _find_best_deepfilter_ladspa: an unversioned build
// wins outright, then the highest X.Y.Z; "" when none.
func (p *Plugins) FindBestDeepFilter() string {
	type rank struct {
		unversioned bool
		v           [3]string
	}
	less := func(a, b rank) bool { // a < b
		if a.unversioned != b.unversioned {
			return b.unversioned
		}
		for i := 0; i < 3; i++ {
			if c := cmpDigits(a.v[i], b.v[i]); c != 0 {
				return c < 0
			}
		}
		return false
	}
	var best *rank
	bestPath := ""
	for _, d := range p.SearchDirs() {
		names, ok := listDir(d)
		if !ok {
			continue
		}
		base := pathlibStr(d)
		for _, n := range names {
			full := joinPath(base, n)
			if !(isFile(full) && fnmatch(n, DeepFilterGlob)) {
				continue
			}
			rk := rank{unversioned: true, v: [3]string{"0", "0", "0"}}
			if m := deepFilterVerRE.FindStringSubmatch(n); m != nil {
				rk = rank{v: [3]string{m[1], m[2], m[3]}}
			}
			if best == nil || less(*best, rk) {
				r := rk
				best, bestPath = &r, full
			}
		}
	}
	return bestPath
}

// LadspaRef is _ladspa_plugin_ref(pattern): pwconf.Env.LadspaRef.
func (p *Plugins) LadspaRef(pattern string) string { return p.LadspaRefResolved(pattern, "") }

// DeepFilterRef is _deepfilter_plugin_ref: pwconf.Env.DeepFilterRef.
func (p *Plugins) DeepFilterRef() string {
	return p.LadspaRefResolved(DeepFilterGlob, p.FindBestDeepFilter())
}

// LadspaRefResolved is _ladspa_plugin_ref(pattern, resolved) ("" = None):
// the absolute path natively or under HOME, the host path when the file is
// not in this filesystem, else a copy staged into ~/.ladspa (bare stem if
// staging fails). "" when no plugin was found.
func (p *Plugins) LadspaRefResolved(pattern, resolved string) string {
	if resolved == "" {
		resolved = p.FindLadspaPlugin(pattern)
	}
	if resolved == "" {
		return ""
	}
	if !p.inContainer() {
		return resolved
	}
	rp := pathlibStr(resolved)
	if underDir(rp, pathlibStr(p.Home)) {
		return resolved
	}
	if !exists(resolved) {
		return resolved
	}
	name := rp[strings.LastIndex(rp, "/")+1:]
	destDir := joinPath(pathlibStr(p.Home), ".ladspa")
	dest := joinPath(destDir, name)
	err := os.MkdirAll(destDir, 0o777)
	if err == nil {
		need := true
		if dst, e := os.Stat(dest); e == nil {
			src, e2 := os.Stat(resolved)
			if e2 != nil {
				err = e2
			} else {
				need = dst.Size() != src.Size()
			}
		}
		if err == nil && need {
			err = copyWithMode(resolved, dest)
		}
	}
	if err != nil {
		p.log().Warn("Could not stage LADSPA plugin into ~/.ladspa; falling back to the bare name", "plugin", name, "err", err)
		return stem(name)
	}
	p.log().Info("Staged container LADSPA plugin so the host filter-chain can load it (issue #100)", "plugin", name, "dest", dest)
	return dest
}

// copyWithMode is shutil.copy: content and permission bits; a directory
// destination receives the file under its own name.
func copyWithMode(src, dst string) error {
	if st, err := os.Stat(dst); err == nil && st.IsDir() {
		dst = filepath.Join(dst, filepath.Base(src))
	}
	in, err := os.Open(src)
	if err != nil {
		return err
	}
	defer in.Close()
	st, err := in.Stat()
	if err != nil {
		return err
	}
	out, err := os.OpenFile(dst, os.O_WRONLY|os.O_CREATE|os.O_TRUNC, 0o666)
	if err != nil {
		return err
	}
	if _, err := io.Copy(out, in); err != nil {
		out.Close()
		return err
	}
	if err := out.Close(); err != nil {
		return err
	}
	return os.Chmod(dst, st.Mode().Perm())
}

// stem is PurePath.stem (posixpath.splitext of the name: a dot only splits
// when a non-dot character precedes it).
func stem(name string) string {
	i := strings.LastIndex(name, ".")
	if i <= 0 {
		return name
	}
	for j := 0; j < i; j++ {
		if name[j] != '.' {
			return name[:i]
		}
	}
	return name
}

// pathlibStr is str(Path(s)): collapse repeated slashes and "." parts,
// drop a trailing slash; ".." is kept (pathlib is lexical).
func pathlibStr(s string) string {
	if s == "" {
		return "."
	}
	lead := ""
	if strings.HasPrefix(s, "//") && !strings.HasPrefix(s, "///") {
		lead = "//"
	} else if strings.HasPrefix(s, "/") {
		lead = "/"
	}
	var parts []string
	for _, c := range strings.Split(s, "/") {
		if c != "" && c != "." {
			parts = append(parts, c)
		}
	}
	out := lead + strings.Join(parts, "/")
	if out == "" {
		return "."
	}
	return out
}

func joinPath(base, name string) string {
	if base == "." {
		return name
	}
	if strings.HasSuffix(base, "/") {
		return base + name
	}
	return base + "/" + name
}

// fnmatch is fnmatch.fnmatch on POSIX (case-sensitive): *, ?, [seq], [!seq].
func fnmatch(name, pat string) bool {
	var b strings.Builder
	b.WriteString(`(?s)\A`)
	rs := []rune(pat)
	for i := 0; i < len(rs); i++ {
		c := rs[i]
		switch c {
		case '*':
			b.WriteString(`.*`)
		case '?':
			b.WriteString(`.`)
		case '[':
			j := i + 1
			if j < len(rs) && rs[j] == '!' {
				j++
			}
			if j < len(rs) && rs[j] == ']' {
				j++
			}
			for j < len(rs) && rs[j] != ']' {
				j++
			}
			if j >= len(rs) {
				b.WriteString(`\[`)
				continue
			}
			body := rs[i+1 : j]
			i = j
			var cls strings.Builder
			if len(body) > 0 && body[0] == '!' {
				cls.WriteString("^")
				body = body[1:]
			}
			for _, r := range body {
				if r == '\\' || r == ']' || r == '[' || r == '^' {
					cls.WriteRune('\\')
				}
				cls.WriteRune(r)
			}
			b.WriteString("[" + cls.String() + "]")
		default:
			b.WriteString(regexp.QuoteMeta(string(c)))
		}
	}
	b.WriteString(`\z`)
	re, err := regexp.Compile(b.String())
	if err != nil {
		return false
	}
	return re.MatchString(name)
}

// LadspaAvailable is _ladspa_plugin_available.
func (p *Plugins) LadspaAvailable(pattern string) bool { return p.LadspaRef(pattern) != "" }
