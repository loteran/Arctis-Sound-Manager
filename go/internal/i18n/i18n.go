// Package i18n is i18n.py: lang/<code>.ini (bundled) overridden by
// ~/.config/arctis_manager/lang.
package i18n

import (
	"os"
	"path/filepath"
	"regexp"
	"strings"

	"github.com/loteran/arctis-sound-manager/go/internal/assets"
)

// i18n.py: lang/<code>.ini (bundled) overridden by ~/.config/arctis_manager/lang.

var keyLine = regexp.MustCompile(`^\s*[\w.\-]+\s*[=:]`)

// sanitizeINI is lang_sanitize.sanitize_ini_text.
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

// parseINI is RawConfigParser.read_string (keys lower-cased, continuation
// lines joined with "\n", values cut at '#' and stripped like translate()).
func parseINI(text string) (map[string]map[string]string, bool) {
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

func langDirs() (bundled, home string) {
	cfg := os.Getenv("XDG_CONFIG_HOME")
	if cfg == "" {
		h, _ := os.UserHomeDir()
		cfg = filepath.Join(h, ".config")
	}
	return assets.Dir("ASM_LANG_DIR", "lang"), filepath.Join(cfg, "arctis_manager", "lang")
}

func langFile() string { return filepath.Join(assets.ConfigDir(), ".language") }

func readINI(path string) (map[string]map[string]string, bool) {
	b, err := os.ReadFile(path)
	if err != nil {
		return nil, false
	}
	return parseINI(string(b))
}

func countKeys(m map[string]map[string]string) int {
	n := 0
	for _, s := range m {
		n += len(s)
	}
	return n
}

// CurrentLang is I18n._load_saved_lang.
func CurrentLang() string {
	b, err := os.ReadFile(langFile())
	if err != nil {
		return "en"
	}
	if s := strings.TrimSpace(string(b)); s != "" {
		return s
	}
	return "en"
}

// loadLang is set_language(code): the strings for code, with the bundled file
// under a community one, and the code actually used.
func loadLang(code string) (string, map[string]map[string]string) {
	bundled, home := langDirs()
	if code == "" {
		code = "en"
	}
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
	bundledOK := false
	if file == homePath {
		if m, ok := readINI(sysPath); ok {
			merge(m)
			bundledOK = true
		}
	}
	if m, ok := readINI(file); ok {
		merge(m)
		return code, merged
	}
	if bundledOK {
		return code, merged
	}
	if code != "en" {
		m, _ := readINI(filepath.Join(bundled, "en.ini"))
		return "en", m
	}
	return code, merged
}

// Load is set_language(code): the strings for code and the code used.
func Load(code string) (string, map[string]map[string]string) { return loadLang(code) }

// Translator is I18n.translate over the current language: the active
// locale, then English, then the key itself. An empty value counts as present.
func Translator() func(section, key string) string {
	code, m := loadLang(CurrentLang())
	var en map[string]map[string]string
	if code != "en" {
		_, en = loadLang("en")
	}
	return func(section, key string) string {
		k := strings.ToLower(key)
		if v, ok := m[section][k]; ok {
			return v
		}
		if v, ok := en[section][k]; ok {
			return v
		}
		return key
	}
}

// ParseRawINI is RawConfigParser.read_string on sanitize_ini_text's output:
// keys lower-cased, continuation lines joined with "\n", values stripped,
// inline '#' kept (no inline comment prefixes).
func ParseRawINI(text string) (map[string]map[string]string, []string, bool) {
	sections := map[string]map[string]string{}
	var order []string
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
				order = append(order, name)
			}
			cur, lastKey = sections[name], ""
			continue
		}
		if cur == nil {
			return nil, nil, false
		}
		i := strings.IndexAny(l, "=:")
		if i < 0 {
			return nil, nil, false
		}
		lastKey = strings.ToLower(strings.TrimSpace(l[:i]))
		cur[lastKey] = strings.TrimSpace(l[i+1:])
	}
	return sections, order, true
}
