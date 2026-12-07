package server

import (
	"encoding/json"
	"fmt"
	"log/slog"
	"math"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strconv"
	"strings"
)

// gui/theme.py: palettes, user themes, "follow the system".

// ThemeKeys is THEME_KEYS.
var ThemeKeys = []string{
	"BG_MAIN", "BG_SIDEBAR", "BG_CARD", "BG_BUTTON", "BG_BUTTON_HOVER",
	"BG_SIDEBAR_ACTIVE", "ACCENT", "ACCENT2", "TEXT_PRIMARY",
	"TEXT_SECONDARY", "BORDER", "COLOR_GAME", "COLOR_CHAT",
	"COLOR_AUX", "COLOR_HDMI", "COLOR_AUX2", "TOGGLE_ON", "TOGGLE_OFF",
	"COLOR_MASTER", "COLOR_MIC",
}

// ThemeKeysOptional is THEME_KEYS_OPTIONAL.
var ThemeKeysOptional = map[string]bool{"COLOR_AUX2": true, "TOGGLE_ON": true, "TOGGLE_OFF": true,
	"COLOR_MASTER": true, "COLOR_MIC": true}

var derivedDefaults = map[string]string{"TOGGLE_ON": "ACCENT", "TOGGLE_OFF": "BG_BUTTON", "COLOR_MIC": "COLOR_MASTER"}

// ThemeOrder is the THEMES dict order; ThemeLabels is THEMES_LABELS.
var ThemeOrder = []string{"steelseries", "aurora", "neon", "premium", "arctic", "matcha_sv"}
var ThemeLabels = map[string]string{"steelseries": "SteelSeries", "aurora": "Aurora Glass", "neon": "Neon Pulse",
	"premium": "Slate Premium", "arctic": "Arctic", "matcha_sv": "Matcha SV"}

func pal(kv ...string) map[string]string {
	m := map[string]string{}
	for i := 0; i < len(kv); i += 2 {
		m[kv[i]] = kv[i+1]
	}
	return m
}

// Themes is THEMES.
var Themes = map[string]map[string]string{
	"steelseries": pal("BG_MAIN", "#16191E", "BG_SIDEBAR", "#1B1E22", "BG_CARD", "#1C2026", "BG_BUTTON", "#2D363E",
		"BG_BUTTON_HOVER", "#3A4550", "BG_SIDEBAR_ACTIVE", "#262B30", "ACCENT", "#FB4A00", "ACCENT2", "#FB4A00",
		"TEXT_PRIMARY", "#C8C8C8", "TEXT_SECONDARY", "#8D96AA", "BORDER", "#2A3038", "COLOR_GAME", "#04C5A8",
		"COLOR_CHAT", "#2791CE", "COLOR_AUX", "#FB4A00", "COLOR_HDMI", "#9B59B6", "COLOR_AUX2", "#E4B53C",
		"TOGGLE_ON", "#FB4A00", "TOGGLE_OFF", "#2D363E", "COLOR_MASTER", "#9E9E9E", "COLOR_MIC", "#E05A8A"),
	"aurora": pal("BG_MAIN", "#0d0d1f", "BG_SIDEBAR", "#0a0a1a", "BG_CARD", "#121224", "BG_BUTTON", "#1a1a3a",
		"BG_BUTTON_HOVER", "#252545", "BG_SIDEBAR_ACTIVE", "#1e1040", "ACCENT", "#7B2FFF", "ACCENT2", "#00D4FF",
		"TEXT_PRIMARY", "#E0DEFF", "TEXT_SECONDARY", "#6060AA", "BORDER", "#2a2050", "COLOR_GAME", "#7B2FFF",
		"COLOR_CHAT", "#00D4FF", "COLOR_AUX", "#f472b6", "COLOR_HDMI", "#34d399", "COLOR_AUX2", "#facc15",
		"TOGGLE_ON", "#7B2FFF", "TOGGLE_OFF", "#1a1a3a", "COLOR_MASTER", "#9E9E9E", "COLOR_MIC", "#a3e635"),
	"neon": pal("BG_MAIN", "#07070f", "BG_SIDEBAR", "#050508", "BG_CARD", "#0b0b15", "BG_BUTTON", "#0f0f1e",
		"BG_BUTTON_HOVER", "#141428", "BG_SIDEBAR_ACTIVE", "#0d1f1a", "ACCENT", "#00ffcc", "ACCENT2", "#ff00aa",
		"TEXT_PRIMARY", "#C8FFF0", "TEXT_SECONDARY", "#2a6655", "BORDER", "#0a2a20", "COLOR_GAME", "#00ffcc",
		"COLOR_CHAT", "#ff00aa", "COLOR_AUX", "#ff6600", "COLOR_HDMI", "#9b59b6", "COLOR_AUX2", "#ffe600",
		"TOGGLE_ON", "#00ffcc", "TOGGLE_OFF", "#0f0f1e", "COLOR_MASTER", "#9E9E9E", "COLOR_MIC", "#00aaff"),
	"premium": pal("BG_MAIN", "#131a24", "BG_SIDEBAR", "#0f1520", "BG_CARD", "#18202c", "BG_BUTTON", "#1e2938",
		"BG_BUTTON_HOVER", "#263344", "BG_SIDEBAR_ACTIVE", "#1a2535", "ACCENT", "#F59E0B", "ACCENT2", "#EF4444",
		"TEXT_PRIMARY", "#F0EDE8", "TEXT_SECONDARY", "#5a6880", "BORDER", "#2a3040", "COLOR_GAME", "#F59E0B",
		"COLOR_CHAT", "#EF4444", "COLOR_AUX", "#3b82f6", "COLOR_HDMI", "#8b5cf6", "COLOR_AUX2", "#10b981",
		"TOGGLE_ON", "#F59E0B", "TOGGLE_OFF", "#1e2938", "COLOR_MASTER", "#9E9E9E", "COLOR_MIC", "#f472b6"),
	"arctic": pal("BG_MAIN", "#111d2c", "BG_SIDEBAR", "#0c1825", "BG_CARD", "#162030", "BG_BUTTON", "#1c2d40",
		"BG_BUTTON_HOVER", "#24384e", "BG_SIDEBAR_ACTIVE", "#142038", "ACCENT", "#4cc9f0", "ACCENT2", "#1d6fa4",
		"TEXT_PRIMARY", "#D8EFF8", "TEXT_SECONDARY", "#3d6080", "BORDER", "#1a3050", "COLOR_GAME", "#4cc9f0",
		"COLOR_CHAT", "#0ea5e9", "COLOR_AUX", "#06b6d4", "COLOR_HDMI", "#6366f1", "COLOR_AUX2", "#a78bfa",
		"TOGGLE_ON", "#4cc9f0", "TOGGLE_OFF", "#1c2d40", "COLOR_MASTER", "#9E9E9E", "COLOR_MIC", "#94e2d5"),
	"matcha_sv": pal("BG_MAIN", "#141a16", "BG_SIDEBAR", "#0f1411", "BG_CARD", "#1a221c", "BG_BUTTON", "#243028",
		"BG_BUTTON_HOVER", "#2e3d33", "BG_SIDEBAR_ACTIVE", "#1f2e24", "ACCENT", "#8fbf5a", "ACCENT2", "#c3dd9a",
		"TEXT_PRIMARY", "#f1ecdf", "TEXT_SECONDARY", "#7d8f7f", "BORDER", "#2a372d", "COLOR_GAME", "#8fbf5a",
		"COLOR_CHAT", "#e8a0a8", "COLOR_AUX", "#d9b779", "COLOR_HDMI", "#7fb7a4", "COLOR_AUX2", "#b39ddb",
		"TOGGLE_ON", "#8fbf5a", "TOGGLE_OFF", "#243028", "COLOR_MASTER", "#b8b2a2", "COLOR_MIC", "#9ec1e0"),
}

// SystemThemeID is SYSTEM_THEME_ID.
const SystemThemeID = "system"

var colorRE = regexp.MustCompile(`^#[0-9a-fA-F]{6}$`)

// ValidColor is _validate_color.
func ValidColor(v string) bool { return colorRE.MatchString(v) }

// DefaultFor is default_for.
func DefaultFor(key string, colors map[string]string) string {
	if src, ok := derivedDefaults[key]; ok {
		if v, ok := colors[src]; ok {
			return v
		}
	}
	if v, ok := Themes["steelseries"][key]; ok {
		return v
	}
	return "#000000"
}

// IsBuiltinTheme is is_builtin.
func IsBuiltinTheme(id string) bool { _, ok := Themes[id]; return ok || id == SystemThemeID }

// UserThemesDir is USER_THEMES_DIR.
func UserThemesDir() string {
	cfg := os.Getenv("XDG_CONFIG_HOME")
	if cfg == "" {
		h, _ := os.UserHomeDir()
		cfg = filepath.Join(h, ".config")
	}
	return filepath.Join(cfg, "arctis-sound-manager", "themes")
}

// UserTheme is one ~/.config/arctis-sound-manager/themes/<id>.ini.
type UserTheme struct {
	ID     string            `json:"id"`
	Label  string            `json:"label"`
	Colors map[string]string `json:"colors"`
}

// caseINI parses a ConfigParser file with optionxform = str.
func caseINI(text string) map[string]map[string]string {
	out := map[string]map[string]string{}
	var cur map[string]string
	for _, line := range strings.Split(text, "\n") {
		st := strings.TrimSpace(line)
		if st == "" || st[0] == '#' || st[0] == ';' {
			continue
		}
		if st[0] == '[' && st[len(st)-1] == ']' {
			cur = map[string]string{}
			out[st[1:len(st)-1]] = cur
			continue
		}
		if cur == nil {
			continue
		}
		if i := strings.IndexAny(st, "=:"); i > 0 {
			cur[strings.TrimSpace(st[:i])] = strings.TrimSpace(st[i+1:])
		}
	}
	return out
}

// LoadUserThemes is reload_user_themes.
func LoadUserThemes(log *slog.Logger) []UserTheme {
	dir := UserThemesDir()
	_ = os.MkdirAll(dir, 0o755)
	files, _ := filepath.Glob(filepath.Join(dir, "*.ini"))
	sort.Strings(files)
	out := []UserTheme{}
	for _, f := range files {
		id := strings.TrimSuffix(filepath.Base(f), ".ini")
		if IsBuiltinTheme(id) {
			log.Warn(fmt.Sprintf("Skipping user theme %s: conflicts with builtin", id))
			continue
		}
		b, err := os.ReadFile(f)
		if err != nil {
			log.Warn(fmt.Sprintf("Failed to load user theme %s", f))
			continue
		}
		ini := caseINI(string(b))
		label := id
		if v, ok := ini["theme"]["name"]; ok {
			label = v
		}
		colors := map[string]string{}
		for _, k := range ThemeKeys {
			if v := ini["colors"][k]; ValidColor(v) {
				colors[k] = v
			} else {
				colors[k] = DefaultFor(k, colors)
			}
		}
		out = append(out, UserTheme{ID: id, Label: label, Colors: colors})
	}
	return out
}

// ── follow the system (KDE colour scheme, as the Qt platform theme reads it) ──

type rgb struct{ r, g, b float64 }

func parseRGB(s string) (rgb, bool) {
	s = strings.TrimSpace(s)
	if strings.HasPrefix(s, "#") && len(s) == 7 {
		v, err := strconv.ParseUint(s[1:], 16, 32)
		if err != nil {
			return rgb{}, false
		}
		return rgb{float64(v >> 16), float64(v >> 8 & 0xff), float64(v & 0xff)}, true
	}
	p := strings.Split(s, ",")
	if len(p) < 3 {
		return rgb{}, false
	}
	var c [3]float64
	for i := 0; i < 3; i++ {
		n, err := strconv.Atoi(strings.TrimSpace(p[i]))
		if err != nil {
			return rgb{}, false
		}
		c[i] = float64(n)
	}
	return rgb{c[0], c[1], c[2]}, true
}

func (c rgb) hex() string {
	return fmt.Sprintf("#%02x%02x%02x", int(c.r), int(c.g), int(c.b))
}

// mix is _mix: a moved amount of the way towards b (Python round: half-even).
func mix(a, b string, amount float64) string {
	x, _ := parseRGB(a)
	y, _ := parseRGB(b)
	f := func(p, q float64) float64 { return math.RoundToEven(p + (q-p)*amount) }
	return rgb{f(x.r, y.r), f(x.g, y.g), f(x.b, y.b)}.hex()
}

// lightness is QColor.lightness(): (max+min)/2 of the components.
func lightness(c rgb) float64 {
	return (math.Max(c.r, math.Max(c.g, c.b)) + math.Min(c.r, math.Min(c.g, c.b))) / 2
}

// SystemColors is system_colors(), from ~/.config/kdeglobals.
func SystemColors() map[string]string {
	colors := map[string]string{}
	for k, v := range Themes["steelseries"] {
		colors[k] = v
	}
	cfg := os.Getenv("XDG_CONFIG_HOME")
	if cfg == "" {
		h, _ := os.UserHomeDir()
		cfg = filepath.Join(h, ".config")
	}
	b, err := os.ReadFile(filepath.Join(cfg, "kdeglobals"))
	if err != nil {
		return colors
	}
	ini := caseINI(string(b))
	get := func(sec, key string) (string, bool) {
		c, ok := parseRGB(ini[sec][key])
		if !ok {
			return "", false
		}
		return c.hex(), true
	}
	window, ok1 := get("Colors:Window", "BackgroundNormal")
	text, ok2 := get("Colors:Window", "ForegroundNormal")
	button, ok3 := get("Colors:Button", "BackgroundNormal")
	accent, ok4 := get("Colors:Selection", "BackgroundNormal")
	if !(ok1 && ok2 && ok3 && ok4) {
		return colors
	}
	link, ok := get("Colors:View", "ForegroundLink")
	if !ok {
		link = accent
	}
	w, _ := parseRGB(window)
	dark := lightness(w) < 128
	toward, away := "#000000", "#ffffff"
	if dark {
		toward, away = "#ffffff", "#000000"
	}
	colors["BG_MAIN"] = window
	colors["BG_SIDEBAR"] = mix(window, away, 0.18)
	colors["BG_CARD"] = mix(window, toward, 0.05)
	colors["BG_BUTTON"] = button
	colors["BG_BUTTON_HOVER"] = mix(button, toward, 0.10)
	colors["BG_SIDEBAR_ACTIVE"] = mix(window, accent, 0.25)
	colors["ACCENT"] = accent
	colors["ACCENT2"] = link
	colors["TEXT_PRIMARY"] = text
	colors["TEXT_SECONDARY"] = mix(text, window, 0.40)
	colors["BORDER"] = mix(window, text, 0.15)
	colors["TOGGLE_ON"] = accent
	colors["TOGGLE_OFF"] = button
	return colors
}

func init() {
	// theme.list → {order, labels, themes, user[]}; the system palette is
	// computed now (it follows the desktop).
	Handle("theme.list", func(s *Server, _ json.RawMessage) (any, error) {
		themes := map[string]map[string]string{SystemThemeID: SystemColors()}
		for k, v := range Themes {
			themes[k] = v
		}
		user := LoadUserThemes(s.Log)
		sort.SliceStable(user, func(i, j int) bool {
			return strings.ToLower(user[i].Label) < strings.ToLower(user[j].Label)
		})
		return map[string]any{"order": append([]string{SystemThemeID}, ThemeOrder...),
			"labels": ThemeLabels, "themes": themes, "user": user, "keys": ThemeKeys}, nil
	})
}
