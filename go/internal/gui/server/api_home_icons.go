package server

// gui/app_icons.py: the icon of the application behind a stream, matched
// against the installed .desktop files, loaded from the icon theme (what
// QIcon.fromTheme does) and handed to the page as a data: URL.

import (
	"bufio"
	"encoding/base64"
	"encoding/json"
	"io/fs"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"sync"
)

var hHostBinaries = map[string]bool{
	"wine": true, "wine64": true, "wine-preloader": true, "wine64-preloader": true, "wineserver": true,
	"python": true, "python3": true, "java": true, "node": true, "electron": true, "bwrap": true,
	"flatpak": true, "steam": true,
}

var hLooseRe = regexp.MustCompile(`[^a-z0-9]`)

// hLoose is app_icons._loose.
func hLoose(text string) string {
	text = strings.ToLower(text)
	text = strings.TrimSuffix(text, ".exe")
	return hLooseRe.ReplaceAllString(text, "")
}

func hDataDirs() []string {
	hm, _ := os.UserHomeDir()
	dh := os.Getenv("XDG_DATA_HOME")
	if dh == "" {
		dh = filepath.Join(hm, ".local", "share")
	}
	dd := os.Getenv("XDG_DATA_DIRS")
	if dd == "" {
		dd = "/usr/local/share:/usr/share"
	}
	roots := append([]string{dh}, strings.Split(dd, ":")...)
	return append(roots, filepath.Join(hm, ".local/share/flatpak/exports/share"), "/var/lib/flatpak/exports/share")
}

func hApplicationDirs() []string {
	var out []string
	for _, r := range hDataDirs() {
		if r == "" {
			continue
		}
		p := filepath.Join(r, "applications")
		if st, err := os.Stat(p); err == nil && st.IsDir() && !hContainsStr(out, p) {
			out = append(out, p)
		}
	}
	return out
}

func hContainsStr(l []string, s string) bool {
	for _, x := range l {
		if x == s {
			return true
		}
	}
	return false
}

// hReadDesktopEntry is _read_desktop_entry.
func hReadDesktopEntry(path string) map[string]string {
	entry := map[string]string{}
	f, err := os.Open(path)
	if err != nil {
		return entry
	}
	defer f.Close()
	in := false
	sc := bufio.NewScanner(f)
	sc.Buffer(make([]byte, 1<<16), 1<<20)
	for sc.Scan() {
		line := strings.TrimSpace(sc.Text())
		if strings.HasPrefix(line, "[") {
			if in {
				break
			}
			in = line == "[Desktop Entry]"
			continue
		}
		if in && strings.Contains(line, "=") {
			k, v, _ := strings.Cut(line, "=")
			k = strings.TrimSpace(k)
			switch k {
			case "Icon", "Exec", "StartupWMClass", "Name":
				if _, has := entry[k]; !has {
					entry[k] = strings.TrimSpace(v)
				}
			}
		}
	}
	return entry
}

// hExecBinary is _exec_binary.
func hExecBinary(line string) string {
	var tokens []string
	for _, t := range strings.Fields(line) {
		if !strings.HasPrefix(t, "%") {
			tokens = append(tokens, t)
		}
	}
	for len(tokens) > 0 && (strings.HasSuffix(tokens[0], "/env") || tokens[0] == "env" || strings.Contains(tokens[0], "=")) {
		tokens = tokens[1:]
	}
	if len(tokens) == 0 {
		return ""
	}
	base := func(s string) string { return s[strings.LastIndex(s, "/")+1:] }
	if base(tokens[0]) == "flatpak" {
		for _, t := range tokens[1:] {
			if t != "run" && !strings.HasPrefix(t, "-") {
				return t
			}
		}
		return ""
	}
	return base(tokens[0])
}

var (
	hDeskOnce  sync.Once
	hDeskIndex [4]map[string]string // by id, wm class, exec, name
)

func hDesktopIndex() [4]map[string]string {
	hDeskOnce.Do(func() {
		for i := range hDeskIndex {
			hDeskIndex[i] = map[string]string{}
		}
		set := func(m map[string]string, k, v string) {
			if _, has := m[k]; !has {
				m[k] = v
			}
		}
		for _, dir := range hApplicationDirs() {
			var files []string
			filepath.WalkDir(dir, func(p string, d fs.DirEntry, err error) error {
				if err == nil && strings.HasSuffix(p, ".desktop") {
					files = append(files, p)
				}
				return nil
			})
			for _, p := range files {
				e := hReadDesktopEntry(p)
				icon := e["Icon"]
				if icon == "" {
					continue
				}
				stem := strings.ToLower(strings.TrimSuffix(filepath.Base(p), ".desktop"))
				set(hDeskIndex[0], stem, icon)
				set(hDeskIndex[0], stem[strings.LastIndex(stem, ".")+1:], icon)
				if w := e["StartupWMClass"]; w != "" {
					set(hDeskIndex[1], strings.ToLower(w), icon)
				}
				if b := strings.ToLower(hExecBinary(e["Exec"])); b != "" && !hHostBinaries[b] {
					set(hDeskIndex[2], b, icon)
				}
				if n := e["Name"]; n != "" && hLoose(n) != "" {
					set(hDeskIndex[3], hLoose(n), icon)
				}
			}
		}
	})
	return hDeskIndex
}

// ── icon theme lookup (QIcon.fromTheme) ────────────────────────────────────

var (
	hThemeOnce  sync.Once
	hThemeChain []string
)

func hIconBaseDirs() []string {
	hm, _ := os.UserHomeDir()
	out := []string{filepath.Join(hm, ".icons")}
	for _, r := range hDataDirs() {
		if r != "" {
			out = append(out, filepath.Join(r, "icons"))
		}
	}
	return out
}

func hCurrentIconTheme() string {
	hm, _ := os.UserHomeDir()
	if b, err := os.ReadFile(filepath.Join(hm, ".config", "kdeglobals")); err == nil {
		in := false
		for _, l := range strings.Split(string(b), "\n") {
			l = strings.TrimSpace(l)
			if strings.HasPrefix(l, "[") {
				in = l == "[Icons]"
				continue
			}
			if in && strings.HasPrefix(l, "Theme=") {
				return strings.TrimPrefix(l, "Theme=")
			}
		}
		return "breeze"
	}
	if out, err := exec.Command("gsettings", "get", "org.gnome.desktop.interface", "icon-theme").Output(); err == nil {
		if t := strings.Trim(strings.TrimSpace(string(out)), "'"); t != "" {
			return t
		}
	}
	return "hicolor"
}

func hThemeInherits(name string) []string {
	for _, base := range hIconBaseDirs() {
		b, err := os.ReadFile(filepath.Join(base, name, "index.theme"))
		if err != nil {
			continue
		}
		for _, l := range strings.Split(string(b), "\n") {
			if strings.HasPrefix(l, "Inherits=") {
				var out []string
				for _, p := range strings.Split(strings.TrimPrefix(l, "Inherits="), ",") {
					if p = strings.TrimSpace(p); p != "" {
						out = append(out, p)
					}
				}
				return out
			}
		}
		return nil
	}
	return nil
}

func hIconThemes() []string {
	hThemeOnce.Do(func() {
		queue := []string{hCurrentIconTheme()}
		for len(queue) > 0 && len(hThemeChain) < 12 {
			t := queue[0]
			queue = queue[1:]
			if hContainsStr(hThemeChain, t) {
				continue
			}
			hThemeChain = append(hThemeChain, t)
			queue = append(queue, hThemeInherits(t)...)
		}
		if !hContainsStr(hThemeChain, "hicolor") {
			hThemeChain = append(hThemeChain, "hicolor")
		}
	})
	return hThemeChain
}

// hFindThemeIcon returns the file of the best-sized *name* icon.
func hFindThemeIcon(name string) string {
	if name == "" || strings.Contains(name, "/") {
		return ""
	}
	for _, theme := range hIconThemes() {
		best, bestScore := "", -1
		for _, base := range hIconBaseDirs() {
			root := filepath.Join(base, theme)
			if _, err := os.Stat(root); err != nil {
				continue
			}
			matches, _ := filepath.Glob(filepath.Join(root, "*", "*", name+".*"))
			more, _ := filepath.Glob(filepath.Join(root, "*", name+".*"))
			for _, m := range append(matches, more...) {
				ext := filepath.Ext(m)
				if ext != ".svg" && ext != ".png" && ext != ".svgz" {
					continue
				}
				if ext == ".svgz" {
					continue
				}
				score := 0
				low := strings.ToLower(m)
				if ext == ".svg" {
					score = 500
				}
				for _, part := range strings.Split(m[len(root):], "/") {
					if x, _, ok := strings.Cut(part, "x"); ok {
						if n, err := strconv.Atoi(x); err == nil {
							score = max(score, min(n, 256))
						}
					}
					if n, err := strconv.Atoi(part); err == nil {
						score = max(score, min(n, 256))
					}
				}
				if strings.Contains(low, "/apps/") {
					score += 1000
				}
				if score > bestScore {
					best, bestScore = m, score
				}
			}
		}
		if best != "" {
			return best
		}
	}
	for _, ext := range []string{".svg", ".png", ".xpm"} {
		p := filepath.Join("/usr/share/pixmaps", name+ext)
		if _, err := os.Stat(p); err == nil && ext != ".xpm" {
			return p
		}
	}
	return ""
}

// hLoadIcon is app_icons._load: an absolute path or a theme name.
func hLoadIcon(icon string) string {
	if filepath.IsAbs(icon) {
		if _, err := os.Stat(icon); err == nil {
			return icon
		}
		return ""
	}
	return hFindThemeIcon(icon)
}

// hAppIconFile is app_icons.app_icon: the file to show, "" when unknown.
func hAppIconFile(iconName, binary, appID, appName string) string {
	if iconName != "" {
		if f := hLoadIcon(iconName); f != "" {
			return f
		}
	}
	binary = binary[strings.LastIndex(binary, "/")+1:]
	if hHostBinaries[strings.ToLower(binary)] {
		binary = ""
	}
	var cands []string
	for _, c := range []string{appID, binary, appName} {
		if c = strings.ToLower(strings.TrimSpace(c)); c != "" {
			cands = append(cands, c)
		}
	}
	idx := hDesktopIndex()
	looseC := make([]string, len(cands))
	for i, c := range cands {
		looseC[i] = hLoose(c)
	}
	for t, keys := range [][]string{cands, cands, cands, looseC} {
		for _, k := range keys {
			if k == "" {
				continue
			}
			if icon := idx[t][k]; icon != "" {
				if f := hLoadIcon(icon); f != "" {
					return f
				}
			}
		}
	}
	for _, k := range cands {
		if f := hLoadIcon(k); f != "" {
			return f
		}
	}
	return ""
}

var (
	hIconCacheMu sync.Mutex
	hIconCache   = map[string]string{}
)

func init() {
	// hm.icon {hint: [icon_name, binary, app_id], name} → data: URL or "".
	Handle("home.icon", func(s *Server, raw json.RawMessage) (any, error) {
		a, err := hDecode[struct {
			Hint [3]string `json:"hint"`
			Name string    `json:"name"`
		}](raw)
		if err != nil {
			return nil, err
		}
		key := strings.Join(append(a.Hint[:], a.Name), "\x00")
		hIconCacheMu.Lock()
		if v, ok := hIconCache[key]; ok {
			hIconCacheMu.Unlock()
			return v, nil
		}
		hIconCacheMu.Unlock()
		url := ""
		if f := hAppIconFile(a.Hint[0], a.Hint[1], a.Hint[2], a.Name); f != "" {
			if b, err := os.ReadFile(f); err == nil && len(b) < 2<<20 {
				mime := "image/png"
				if strings.HasSuffix(f, ".svg") {
					mime = "image/svg+xml"
				}
				url = "data:" + mime + ";base64," + base64.StdEncoding.EncodeToString(b)
			}
		}
		hIconCacheMu.Lock()
		hIconCache[key] = url
		hIconCacheMu.Unlock()
		return url, nil
	})
}
