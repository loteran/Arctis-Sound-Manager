package clips

// clip_library.py — what the library holds, where exports go, how clips are
// removed, and the trim/mix sidecars.

import (
	"crypto/sha1"
	"encoding/hex"
	"encoding/json"
	"log/slog"
	"os"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
	"unicode"

	"github.com/loteran/arctis-sound-manager/go/internal/general"
	"github.com/loteran/arctis-sound-manager/go/internal/pyfmt"
)

const clipDirName = "ASM Clips"

// ShareDirName is where exports live, under the library.
const ShareDirName = "Shared"

// ClipSuffixes are the extensions the library treats as a recording.
var ClipSuffixes = []string{".mkv"}

const (
	TrimSuffix = ".trim.json"
	MixSuffix  = ".mix.json"
)

var sidecarSuffixes = []string{TrimSuffix, MixSuffix, ".tracks.json"}

// Home is Path.home() ($HOME, else the passwd entry).
func Home() string {
	if h := os.Getenv("HOME"); h != "" {
		return h
	}
	h, _ := os.UserHomeDir()
	return h
}

func legacyClipDir() string { return filepath.Join(Home(), "Videos", clipDirName) }

// expandVars is os.path.expandvars: $NAME and ${NAME}; unknown names stay.
func expandVars(s string) string {
	if !strings.Contains(s, "$") {
		return s
	}
	var b strings.Builder
	i := 0
	for i < len(s) {
		c := s[i]
		if c != '$' {
			b.WriteByte(c)
			i++
			continue
		}
		j := i + 1
		if j < len(s) && s[j] == '{' {
			end := strings.IndexByte(s[j+1:], '}')
			if end < 0 {
				b.WriteString(s[i:])
				break
			}
			name := s[j+1 : j+1+end]
			if v, ok := os.LookupEnv(name); ok && isVarName(name) {
				b.WriteString(v)
			} else {
				b.WriteString(s[i : j+2+end])
			}
			i = j + 2 + end
			continue
		}
		k := j
		for k < len(s) && (s[k] == '_' || s[k] < 0x80 && (unicode.IsLetter(rune(s[k])) || unicode.IsDigit(rune(s[k])))) {
			k++
		}
		name := s[j:k]
		if name == "" {
			b.WriteByte('$')
			i++
			continue
		}
		if v, ok := os.LookupEnv(name); ok {
			b.WriteString(v)
		} else {
			b.WriteString(s[i:k])
		}
		i = k
	}
	return b.String()
}

func isVarName(n string) bool { return n != "" }

// expandUser is Path.expanduser for "~" and "~/...".
func expandUser(p string) string {
	if p == "~" {
		return Home()
	}
	if strings.HasPrefix(p, "~/") {
		return filepath.Join(Home(), p[2:])
	}
	return p
}

// pathStr is str(Path(p)): collapses "//" and "/./", drops a trailing "/".
func pathStr(p string) string {
	if p == "" {
		return "."
	}
	abs := strings.HasPrefix(p, "/")
	var parts []string
	for _, part := range strings.Split(p, "/") {
		if part == "" || part == "." {
			continue
		}
		parts = append(parts, part)
	}
	s := strings.Join(parts, "/")
	if abs {
		if strings.HasPrefix(p, "//") && !strings.HasPrefix(p, "///") {
			return "//" + s
		}
		return "/" + s
	}
	if s == "" {
		return "."
	}
	return s
}

// VideosDir is the user's video folder, whatever their desktop calls it.
func VideosDir() string {
	if env := os.Getenv("XDG_VIDEOS_DIR"); env != "" {
		return pathStr(expandUser(expandVars(env)))
	}
	cfgHome := os.Getenv("XDG_CONFIG_HOME")
	if cfgHome == "" {
		cfgHome = filepath.Join(Home(), ".config")
	}
	if raw, err := os.ReadFile(filepath.Join(cfgHome, "user-dirs.dirs")); err == nil {
		for _, line := range pyfmt.Splitlines(string(raw)) {
			line = pyfmt.Strip(line)
			key, value, sep := strings.Cut(line, "=")
			if !sep || pyfmt.Strip(key) != "XDG_VIDEOS_DIR" {
				continue
			}
			value = strings.Trim(pyfmt.Strip(value), `"`)
			if value != "" {
				return pathStr(expandUser(expandVars(value)))
			}
		}
	}
	return filepath.Join(Home(), "Videos")
}

// SidecarDir is $XDG_STATE_HOME/arctis_manager/clips.
func SidecarDir() string {
	base := os.Getenv("XDG_STATE_HOME")
	if base == "" {
		base = filepath.Join(Home(), ".local", "state")
	}
	return filepath.Join(pathStr(base), "arctis_manager", "clips")
}

// stem / suffix are PurePath.stem / .suffix.
func suffixOf(name string) string {
	// Python 3.14: "a." has the suffix ".", a leading dot is not one.
	i := strings.LastIndexByte(name, '.')
	if i <= 0 {
		return ""
	}
	return name[i:]
}

func stemOf(name string) string { return strings.TrimSuffix(name, suffixOf(name)) }

// withSuffix is Path.with_suffix.
func withSuffix(p, suffix string) string {
	dir, name := filepath.Split(p)
	return dir + stemOf(name) + suffix
}

// resolveDir is str(Path.resolve()) of a clip's parent (strict=False).
func resolvePath(p string) string {
	abs, err := filepath.Abs(p)
	if err != nil {
		return p
	}
	if r, err := filepath.EvalSymlinks(abs); err == nil {
		return r
	}
	// Resolve the longest existing prefix, like Path.resolve(strict=False).
	dir, base := filepath.Split(abs)
	dir = strings.TrimSuffix(dir, "/")
	if dir == "" || dir == abs {
		return abs
	}
	return filepath.Join(resolvePath(dir), base)
}

func sidecarName(clip, suffix string) string {
	parent := filepath.Dir(resolvePath(clip))
	sum := sha1.Sum([]byte(parent))
	return stemOf(filepath.Base(clip)) + "." + hex.EncodeToString(sum[:])[:8] + suffix
}

func exists(p string) bool { _, err := os.Stat(p); return err == nil }

func isFile(p string) bool {
	st, err := os.Stat(p)
	return err == nil && st.Mode().IsRegular()
}

func isDir(p string) bool {
	st, err := os.Stat(p)
	return err == nil && st.IsDir()
}

func sidecar(clip, suffix string) string {
	nw := filepath.Join(SidecarDir(), sidecarName(clip, suffix))
	old := withSuffix(clip, suffix)
	if err := os.MkdirAll(filepath.Dir(nw), 0o777); err != nil {
		slog.Debug("cannot create sidecar dir — keeping sidecars beside the clip", "err", err)
		return old
	}
	if exists(old) && !exists(nw) {
		if err := os.Rename(old, nw); err != nil {
			slog.Debug("could not move sidecar aside", "name", filepath.Base(old), "err", err)
			return old
		}
	}
	return nw
}

// SweepSidecars moves every sidecar left in directory into the state
// directory and drops the obsolete ones. Returns how many were moved.
func SweepSidecars(directory string) int {
	entries, err := os.ReadDir(directory)
	if err != nil {
		return 0
	}
	moved := 0
	for _, e := range entries {
		name := e.Name()
		suffix := ""
		for _, s := range sidecarSuffixes {
			if strings.HasSuffix(name, s) {
				suffix = s
				break
			}
		}
		path := filepath.Join(directory, name)
		if suffix == "" || !isFile(path) {
			continue
		}
		if suffix == ".tracks.json" {
			if err := os.Remove(path); err != nil {
				slog.Debug("could not move sidecar aside", "name", name, "err", err)
			}
			continue
		}
		clip := filepath.Join(directory, name[:len(name)-len(suffix)]+ClipSuffixes[0])
		target := filepath.Join(SidecarDir(), sidecarName(clip, suffix))
		if err := os.MkdirAll(filepath.Dir(target), 0o777); err != nil {
			slog.Debug("could not move sidecar aside", "name", name, "err", err)
			continue
		}
		if exists(target) {
			err = os.Remove(path)
		} else {
			err = os.Rename(path, target)
		}
		if err != nil {
			slog.Debug("could not move sidecar aside", "name", name, "err", err)
			continue
		}
		moved++
	}
	return moved
}

// ConfiguredClipsDirectory reads general_settings.clips_directory (raw).
// A variable so tests can stand in for the settings file.
var ConfiguredClipsDirectory = func() any {
	return general.Load(slog.Default(), nil).Get("clips_directory")
}

// ConfiguredClipDir is the folder the user picked, or "" if none.
func ConfiguredClipDir() string {
	raw := ConfiguredClipsDirectory()
	if raw == nil {
		return ""
	}
	s := pyStr(raw)
	if pyfmt.Strip(s) == "" {
		return ""
	}
	return pathStr(expandUser(s))
}

func pyStr(v any) string {
	switch x := v.(type) {
	case string:
		return x
	case bool:
		if x {
			return "True"
		}
		return "False"
	case int:
		return strconv.Itoa(x)
	case float64:
		return pyfmt.Float(x)
	}
	return pyfmt.Repr(v)
}

// ClipDir is where clips are read from and written to.
func ClipDir() string {
	if c := ConfiguredClipDir(); c != "" {
		return c
	}
	if l := legacyClipDir(); isDir(l) && hasClips(l) {
		return l
	}
	return filepath.Join(VideosDir(), clipDirName)
}

func hasClips(dir string) bool {
	entries, err := os.ReadDir(dir)
	if err != nil {
		return false
	}
	for _, e := range entries {
		for _, s := range ClipSuffixes {
			if suffixOf(e.Name()) == s {
				return true
			}
		}
	}
	return false
}

// ShareDir is where exports are written.
func ShareDir() string { return filepath.Join(ClipDir(), ShareDirName) }

// IsExport is true for a file this app produced by exporting a clip.
func IsExport(path string) bool {
	stem := stemOf(filepath.Base(path))
	if strings.HasSuffix(stem, "_share") {
		return true
	}
	i := strings.LastIndex(stem, "_share-")
	if i < 0 {
		return false
	}
	return isDigits(stem[i+len("_share-"):])
}

// isDigits is str.isdigit (non-empty, every rune a digit).
func isDigits(s string) bool {
	if s == "" {
		return false
	}
	for _, r := range s {
		if !unicode.IsDigit(r) && !unicode.Is(unicode.No, r) {
			return false
		}
	}
	return true
}

// ListClips is recordings in directory (ClipDir when ""), newest first.
func ListClips(directory string) []string {
	root := directory
	if root == "" {
		root = ClipDir()
	}
	if !exists(root) {
		return nil
	}
	entries, err := os.ReadDir(root)
	if err != nil {
		slog.Warn("cannot read the clips folder — showing none", "dir", root, "err", err)
		return nil
	}
	if SweepSidecars(root) > 0 {
		if entries, err = os.ReadDir(root); err != nil {
			return nil
		}
	}
	type item struct {
		mtime float64
		path  string
		seq   int
	}
	var clips []item
	for i, e := range entries {
		p := filepath.Join(root, e.Name())
		st, err := os.Stat(p)
		if err != nil {
			if !os.IsNotExist(err) {
				slog.Warn("skipping unreadable clip", "path", p, "err", err)
			}
			continue
		}
		if !st.Mode().IsRegular() || !hasSuffix(strings.ToLower(suffixOf(e.Name()))) {
			continue
		}
		if IsExport(p) {
			continue
		}
		clips = append(clips, item{float64(st.ModTime().UnixNano()) / 1e9, p, i})
	}
	// sorted(key=mtime, reverse=True) is stable: equal mtimes keep the
	// iterdir order.
	sort.SliceStable(clips, func(i, j int) bool { return clips[i].mtime > clips[j].mtime })
	out := make([]string, len(clips))
	for i, c := range clips {
		out[i] = c.path
	}
	return out
}

func hasSuffix(s string) bool {
	for _, c := range ClipSuffixes {
		if s == c {
			return true
		}
	}
	return false
}

// ExportDestination is where an export of source should be written.
func ExportDestination(source, suffix, directory string) string {
	if suffix == "" {
		suffix = ".mp4"
	}
	root := directory
	if root == "" {
		root = ShareDir()
	}
	stem := stemOf(filepath.Base(source))
	cand := filepath.Join(root, stem+"_share"+suffix)
	for i := 2; exists(cand); i++ {
		cand = filepath.Join(root, stem+"_share-"+strconv.Itoa(i)+suffix)
	}
	return cand
}

// Sidecars is every file that belongs to clip.
func Sidecars(clip string) []string {
	var out []string
	for _, s := range sidecarSuffixes {
		out = append(out, filepath.Join(SidecarDir(), sidecarName(clip, s)))
	}
	for _, s := range sidecarSuffixes {
		out = append(out, withSuffix(clip, s))
	}
	return out
}

// TrimSidecar is the trim sidecar for clip.
func TrimSidecar(clip string) string { return sidecar(clip, TrimSuffix) }

// MixSidecar is the mix sidecar for clip.
func MixSidecar(clip string) string { return sidecar(clip, MixSuffix) }

// pyJSONFloat is float(x) for a JSON value (numbers, numeric strings, bools).
func pyJSONFloat(v any) (float64, bool) {
	switch x := v.(type) {
	case float64:
		return x, true
	case bool:
		if x {
			return 1, true
		}
		return 0, true
	case string:
		return pyfmt.ParseFloat(x)
	}
	return 0, false
}

// ReadTrim is the span last chosen for clip; ok=false when absent.
func ReadTrim(clip string) (float64, float64, bool) {
	raw, err := os.ReadFile(TrimSidecar(clip))
	if err != nil {
		return 0, 0, false
	}
	var m map[string]any
	if json.Unmarshal(raw, &m) != nil {
		return 0, 0, false
	}
	sv, ok1 := m["start_s"]
	ev, ok2 := m["end_s"]
	if !ok1 || !ok2 {
		return 0, 0, false
	}
	start, ok1 := pyJSONFloat(sv)
	end, ok2 := pyJSONFloat(ev)
	if !ok1 || !ok2 {
		return 0, 0, false
	}
	if start < 0 || end <= start {
		return 0, 0, false
	}
	return start, end, true
}

// pyRound is round(x, n) (correctly rounded, ties to even).
func pyRound(x float64, n int) float64 {
	f, _ := strconv.ParseFloat(strconv.FormatFloat(x, 'f', n, 64), 64)
	return f
}

// WriteTrim remembers clip's span.
func WriteTrim(clip string, start, end float64) bool {
	if end <= start {
		return false
	}
	body := pyfmt.Dumps(pyfmt.Obj{{Key: "start_s", Value: pyRound(start, 3)}, {Key: "end_s", Value: pyRound(end, 3)}})
	if err := os.WriteFile(TrimSidecar(clip), []byte(body), 0o666); err != nil {
		slog.Debug("could not remember the trim", "clip", filepath.Base(clip), "err", err)
		return false
	}
	return true
}

// MixEntry is one channel's remembered level.
type MixEntry struct {
	Name   string
	Volume float64
	Muted  bool
}

// ReadMix is the per-channel levels last chosen for clip, in file order.
func ReadMix(clip string) []MixEntry {
	raw, err := os.ReadFile(MixSidecar(clip))
	if err != nil {
		return nil
	}
	var top any
	if json.Unmarshal(raw, &top) != nil {
		return nil
	}
	obj, ok := top.(map[string]any)
	if !ok {
		return nil // raw.get on a non-dict raises AttributeError (not caught)
	}
	keys, vals, err := orderedKeys(raw, "tracks")
	if err != nil || !pyfmt.Truthy(obj["tracks"]) {
		return nil
	}
	var out []MixEntry
	for i, name := range keys {
		var e any
		if json.Unmarshal(vals[i], &e) != nil {
			continue
		}
		em, ok := e.(map[string]any)
		if !ok {
			continue
		}
		vv, ok1 := em["volume"]
		mv, ok2 := em["muted"]
		if !ok1 || !ok2 {
			continue
		}
		vol, ok := pyJSONFloat(vv)
		if !ok {
			continue
		}
		vol = min(max(vol, 0.0), 1.5)
		out = append(out, MixEntry{name, vol, pyfmt.Truthy(mv)})
	}
	return out
}

// orderedKeys returns the keys and raw values of top[field] in file order.
func orderedKeys(raw []byte, field string) ([]string, []json.RawMessage, error) {
	var top map[string]json.RawMessage
	if err := json.Unmarshal(raw, &top); err != nil {
		return nil, nil, err
	}
	dec := json.NewDecoder(strings.NewReader(string(top[field])))
	tok, err := dec.Token()
	if err != nil {
		return nil, nil, err
	}
	if d, ok := tok.(json.Delim); !ok || d != '{' {
		return nil, nil, os.ErrInvalid
	}
	seen := map[string]int{}
	var keys []string
	var vals []json.RawMessage
	for dec.More() {
		kt, err := dec.Token()
		if err != nil {
			return nil, nil, err
		}
		var v json.RawMessage
		if err := dec.Decode(&v); err != nil {
			return nil, nil, err
		}
		k := kt.(string)
		if i, dup := seen[k]; dup {
			vals[i] = v // later key wins, at the first one's position
			continue
		}
		seen[k] = len(keys)
		keys = append(keys, k)
		vals = append(vals, v)
	}
	return keys, vals, nil
}

// WriteMix remembers clip's channel levels (json.dumps(..., indent=2)).
func WriteMix(clip string, mix []MixEntry) bool {
	var b strings.Builder
	b.WriteString("{\n  \"tracks\": ")
	if len(mix) == 0 {
		b.WriteString("{}")
	} else {
		b.WriteString("{\n")
		// A dict: a repeated name keeps its first position, last value.
		idx := map[string]int{}
		var order []MixEntry
		for _, m := range mix {
			if i, ok := idx[m.Name]; ok {
				order[i] = m
				continue
			}
			idx[m.Name] = len(order)
			order = append(order, m)
		}
		for i, m := range order {
			b.WriteString("    " + pyfmt.JSONString(m.Name) + ": {\n")
			b.WriteString("      \"volume\": " + pyfmt.Dumps(pyRound(m.Volume, 3)) + ",\n")
			b.WriteString("      \"muted\": " + pyfmt.Dumps(m.Muted) + "\n    }")
			if i < len(order)-1 {
				b.WriteString(",")
			}
			b.WriteString("\n")
		}
		b.WriteString("  }")
	}
	b.WriteString("\n}")
	if err := os.WriteFile(MixSidecar(clip), []byte(b.String()), 0o666); err != nil {
		slog.Debug("could not remember the mix", "clip", filepath.Base(clip), "err", err)
		return false
	}
	return true
}

// DeleteClip removes clip and its sidecars (trash first).
func DeleteClip(clip string) bool {
	ok := trash(clip)
	if !ok {
		if err := os.Remove(clip); err != nil {
			slog.Warn("could not delete", "clip", filepath.Base(clip), "err", err)
			return false
		}
		ok = true
	}
	for _, sc := range Sidecars(clip) {
		if exists(sc) && !trash(sc) {
			_ = os.Remove(sc)
		}
	}
	return ok
}

// DeleteClips deletes several: (how many went, which refused).
func DeleteClips(clips []string) (int, []string) {
	gone := 0
	var failed []string
	for _, c := range clips {
		if DeleteClip(c) {
			gone++
		} else {
			failed = append(failed, c)
		}
	}
	return gone, failed
}

func trash(path string) bool {
	gio := Which("gio")
	if gio == "" {
		return false
	}
	r, err := Run(15, gio, "trash", "--", path)
	if err != nil {
		slog.Debug("gio trash failed to run", "path", filepath.Base(path), "err", err)
		return false
	}
	if r.Code != 0 {
		slog.Debug("gio trash refused", "path", filepath.Base(path), "stderr", truncate(pyfmt.Strip(string(r.Stderr)), 200))
		return false
	}
	return true
}

func truncate(s string, n int) string {
	r := []rune(s)
	if len(r) > n {
		return string(r[:n])
	}
	return s
}
