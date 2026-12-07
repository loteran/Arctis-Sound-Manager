// Package shared holds what the tray, the OSD and the process model of
// asm-gui all read: the translations (i18n.py) and the shared settings file.
package shared

import (
	"log/slog"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"sync"

	"github.com/loteran/arctis-sound-manager/go/internal/assets"
)

// i18n.py: lang/<code>.ini (bundled) overridden by ~/.config/arctis_manager/lang.
// A reader of its own (the server's is not exported); same parse as
// gui/server/i18n.go: lang_sanitize + RawConfigParser.

var keyLine = regexp.MustCompile(`^\s*[\w.\-]+\s*[=:]`)

func sanitizeINI(text string) []string {
	var out []string
	for _, raw := range strings.SplitAfter(text, "\n") {
		if raw == "" {
			continue
		}
		stripped := strings.TrimSpace(raw)
		spill := len(out) > 0 && stripped != "" &&
			!(raw[0] == ' ' || raw[0] == '\t') &&
			!strings.HasPrefix(stripped, ";") && !strings.HasPrefix(stripped, "#") && !strings.HasPrefix(stripped, "[") &&
			!keyLine.MatchString(raw)
		if spill {
			out[len(out)-1] = strings.TrimRight(strings.TrimRight(out[len(out)-1], "\r\n"), " \t") + " " + strings.TrimLeft(raw, " \t")
		} else {
			out = append(out, raw)
		}
	}
	return out
}

// ParseINI is RawConfigParser.read_string (keys lower-cased, values cut at
// '#' and stripped like translate()). ok=false on a parse error.
func ParseINI(text string) (map[string]map[string]string, bool) {
	sections := map[string]map[string]string{}
	var cur map[string]string
	var lastKey string
	for _, line := range sanitizeINI(text) {
		l := strings.TrimRight(line, "\r\n")
		st := strings.TrimSpace(l)
		if st == "" || strings.HasPrefix(st, ";") || strings.HasPrefix(st, "#") {
			lastKey = ""
			continue
		}
		if (l[0] == ' ' || l[0] == '\t') && cur != nil && lastKey != "" {
			cur[lastKey] += "\n" + st
			continue
		}
		if strings.HasPrefix(st, "[") && strings.HasSuffix(st, "]") {
			name := st[1 : len(st)-1]
			if sections[name] == nil {
				sections[name] = map[string]string{}
			}
			cur, lastKey = sections[name], ""
			continue
		}
		if cur == nil {
			return nil, false
		}
		i := strings.IndexAny(l, "=:")
		if i < 0 {
			return nil, false
		}
		lastKey = strings.ToLower(strings.TrimSpace(l[:i]))
		cur[lastKey] = strings.TrimSpace(l[i+1:])
	}
	for _, sec := range sections {
		for k, v := range sec {
			sec[k] = strings.TrimSpace(strings.SplitN(v, "#", 2)[0])
		}
	}
	return sections, true
}

func readINI(path string) (map[string]map[string]string, bool) {
	b, err := os.ReadFile(path)
	if err != nil {
		return nil, false
	}
	return ParseINI(string(b))
}

func xdgConfig() string {
	if c := os.Getenv("XDG_CONFIG_HOME"); c != "" {
		return c
	}
	h, _ := os.UserHomeDir()
	return filepath.Join(h, ".config")
}

// SavedLang is I18n._load_saved_lang.
func SavedLang() string {
	b, err := os.ReadFile(filepath.Join(assets.ConfigDir(), ".language"))
	if err != nil {
		return "en"
	}
	if s := strings.TrimSpace(string(b)); s != "" {
		return s
	}
	return "en"
}

// I18n is the loaded translations.
type I18n struct {
	Lang string
	// requested is the code asked for ("" = follow the saved language).
	requested string
	asked     string
	strings   map[string]map[string]string
	en        map[string]map[string]string
	log       *slog.Logger
	mu        sync.Mutex
	missing   map[[2]string]bool
}

// LoadI18n is I18n.set_language(code) ("" = the saved language).
func LoadI18n(code string, log *slog.Logger) *I18n {
	if log == nil {
		log = slog.Default()
	}
	req := code
	if code == "" {
		code = SavedLang()
	}
	bundled := assets.Dir("ASM_LANG_DIR", "lang")
	home := filepath.Join(xdgConfig(), "arctis_manager", "lang")
	homePath := filepath.Join(home, code+".ini")
	sysPath := filepath.Join(bundled, code+".ini")
	file := sysPath
	if st, err := os.Stat(homePath); err == nil && !st.IsDir() {
		file = homePath
	}
	if _, err := os.Stat(file); err != nil {
		file = filepath.Join(bundled, "en.ini")
	}
	merged := map[string]map[string]string{}
	merge := func(m map[string]map[string]string) {
		for s, kv := range m {
			if merged[s] == nil {
				merged[s] = map[string]string{}
			}
			for k, v := range kv {
				merged[s][k] = v
			}
		}
	}
	used := code
	bundledOK := false
	if file == homePath {
		if m, ok := readINI(sysPath); ok {
			merge(m)
			bundledOK = true
		}
	}
	if m, ok := readINI(file); ok {
		merge(m)
	} else if !bundledOK && code != "en" {
		merged, _ = readINI(filepath.Join(bundled, "en.ini"))
		used = "en"
	}
	en, _ := readINI(filepath.Join(bundled, "en.ini"))
	return &I18n{Lang: used, requested: req, asked: code, strings: merged, en: en, log: log, missing: map[[2]string]bool{}}
}

// Follow is LoadI18n("") that keeps following the saved language: Refresh
// reloads when the GUI switched it (I18n is one object per process in
// Python, so the tray menu follows a language change made in the window).
func Follow(log *slog.Logger) *I18n { return LoadI18n("", log) }

// Refresh reloads the strings if the saved language changed.
func (i *I18n) Refresh() {
	if i == nil || i.requested != "" {
		return
	}
	code := SavedLang()
	i.mu.Lock()
	same := code == i.asked
	i.mu.Unlock()
	if same {
		return
	}
	n := LoadI18n(code, i.log)
	i.mu.Lock()
	i.Lang, i.asked, i.strings, i.en = n.Lang, n.asked, n.strings, n.en
	i.missing = map[[2]string]bool{}
	i.mu.Unlock()
}

// T is I18n.translate(section, key): the active language, then English,
// then the key itself.
func (i *I18n) T(section, key string) string {
	if i == nil {
		return key
	}
	k := strings.ToLower(key)
	i.mu.Lock()
	cur, en, lang := i.strings, i.en, i.Lang
	i.mu.Unlock()
	if v, ok := cur[section][k]; ok {
		return v
	}
	if lang != "en" {
		if v, ok := en[section][k]; ok {
			i.once(section, key, "Missing translation ["+lang+"] "+section+"."+key+" — using en fallback.")
			return v
		}
	}
	i.once(section, key, "Missing translation ["+lang+"] "+section+"."+key+" — using key as label.")
	return key
}

func (i *I18n) once(section, key, msg string) {
	i.mu.Lock()
	defer i.mu.Unlock()
	if i.missing[[2]string{section, key}] {
		return
	}
	i.missing[[2]string{section, key}] = true
	i.log.Warn(msg)
}
