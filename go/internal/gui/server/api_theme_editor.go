package server

import (
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"net/url"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strconv"
	"strings"
)

// gui/theme.py (save / delete / export / import of user themes) and
// gui/theme_share.py (arctis-asm://import-theme links), for the theme
// editor and the Settings page's theme buttons.

// ThemeGroups is THEME_GROUPS (dict order), ColorLabelKeys COLOR_LABEL_KEYS.
var ThemeGroups = []struct {
	Key  string   `json:"key"`
	Keys []string `json:"keys"`
}{
	{"theme_group_backgrounds", []string{"BG_MAIN", "BG_SIDEBAR", "BG_CARD", "BG_BUTTON", "BG_BUTTON_HOVER", "BG_SIDEBAR_ACTIVE"}},
	{"theme_group_accents", []string{"ACCENT", "ACCENT2", "BORDER"}},
	{"theme_group_text", []string{"TEXT_PRIMARY", "TEXT_SECONDARY"}},
	{"theme_group_channels", []string{"COLOR_MIC", "COLOR_MASTER", "COLOR_GAME", "COLOR_CHAT", "COLOR_AUX", "COLOR_AUX2", "COLOR_HDMI"}},
	{"theme_group_toggles", []string{"TOGGLE_ON", "TOGGLE_OFF"}},
}

var ColorLabelKeys = map[string]string{
	"BG_MAIN": "theme_color_bg_main", "BG_SIDEBAR": "theme_color_bg_sidebar",
	"BG_CARD": "theme_color_bg_card", "BG_BUTTON": "theme_color_bg_button",
	"BG_BUTTON_HOVER":   "theme_color_bg_button_hover",
	"BG_SIDEBAR_ACTIVE": "theme_color_bg_sidebar_active",
	"ACCENT":            "theme_color_accent", "ACCENT2": "theme_color_accent2",
	"BORDER":       "theme_color_border",
	"TEXT_PRIMARY": "theme_color_text_primary", "TEXT_SECONDARY": "theme_color_text_secondary",
	"COLOR_GAME": "theme_color_game", "COLOR_CHAT": "theme_color_chat",
	"COLOR_AUX": "theme_color_aux", "COLOR_HDMI": "theme_color_hdmi",
	"COLOR_AUX2": "theme_color_aux2",
	"TOGGLE_ON":  "theme_color_toggle_on", "TOGGLE_OFF": "theme_color_toggle_off",
	"COLOR_MASTER": "theme_color_master",
	"COLOR_MIC":    "theme_color_mic",
}

var slugRE = regexp.MustCompile(`[^a-z0-9]+`)

// Slugify is slugify.
func Slugify(label string) string {
	r := strings.Trim(slugRE.ReplaceAllString(strings.ToLower(label), "-"), "-")
	if r == "" {
		return "custom"
	}
	return r
}

var interpKey = regexp.MustCompile(`%\(([^)]+)\)s`)

// configParserValue checks a value the way ConfigParser's BasicInterpolation
// before_set does (a stray '%' is a ValueError).
func configParserValue(v string) error {
	tmp := strings.ReplaceAll(v, "%%", "")
	tmp = interpKey.ReplaceAllString(tmp, "")
	if i := strings.Index(tmp, "%"); i >= 0 {
		return fmt.Errorf("invalid interpolation syntax in %s at position %d", pyRepr(v), i)
	}
	return nil
}

// pyRepr is repr() of a str (enough for error messages).
func pyRepr(s string) string {
	q := "'"
	if strings.Contains(s, "'") && !strings.Contains(s, `"`) {
		q = `"`
	}
	r := strings.NewReplacer(`\`, `\\`, "\n", `\n`, "\r", `\r`, "\t", `\t`)
	s = r.Replace(s)
	if q == "'" {
		s = strings.ReplaceAll(s, "'", `\'`)
	}
	return q + s + q
}

// ThemeINI is ConfigParser.write() of [theme] name + [colors] (the
// export_theme_to_file / save_user_theme / _build_ini_text format).
func ThemeINI(label string, colors map[string]string) (string, error) {
	if err := configParserValue(label); err != nil {
		return "", err
	}
	var b strings.Builder
	b.WriteString("[theme]\nname = " + strings.ReplaceAll(label, "\n", "\n\t") + "\n\n[colors]\n")
	for _, k := range ThemeKeys {
		b.WriteString(k + " = " + colors[k] + "\n")
	}
	b.WriteString("\n")
	return b.String(), nil
}

func fillColors(colors map[string]string, fallback func(string) string) map[string]string {
	out := map[string]string{}
	for _, k := range ThemeKeys {
		if v, ok := colors[k]; ok {
			out[k] = v
		} else {
			out[k] = fallback(k)
		}
	}
	return out
}

func steelseriesOr(k string) string {
	if v, ok := Themes["steelseries"][k]; ok {
		return v
	}
	return "#000000"
}

// SaveUserTheme is save_user_theme (themeID "" = a new theme). colors is a
// dict: keys outside THEME_KEYS are validated but not written.
func SaveUserTheme(dir string, label string, colors map[string]string, themeID string) (string, error) {
	keys := make([]string, 0, len(colors))
	for k := range colors {
		keys = append(keys, k)
	}
	sort.Strings(keys)
	for _, k := range keys {
		if !ValidColor(colors[k]) {
			return "", fmt.Errorf("Invalid color for %s: %s", k, pyRepr(colors[k]))
		}
	}
	if themeID == "" {
		user := map[string]bool{}
		files, _ := filepath.Glob(filepath.Join(dir, "*.ini"))
		for _, f := range files {
			id := strings.TrimSuffix(filepath.Base(f), ".ini")
			if !IsBuiltinTheme(id) {
				user[id] = true
			}
		}
		base := Slugify(label)
		tid := base
		for n := 2; IsBuiltinTheme(tid) || user[tid]; n++ {
			tid = base + "-" + strconv.Itoa(n)
		}
		themeID = tid
	}
	text, err := ThemeINI(label, fillColors(colors, steelseriesOr))
	if err != nil {
		return "", err
	}
	if err := os.MkdirAll(dir, 0o777); err == nil {
		err = os.WriteFile(filepath.Join(dir, themeID+".ini"), []byte(text), 0o666)
		if err == nil {
			return themeID, nil
		}
		return "", fmt.Errorf("Cannot save theme: %s", pyOSError(err))
	} else {
		return "", fmt.Errorf("Cannot save theme: %s", pyOSError(err))
	}
}

// pyOSError formats an OS error like str(OSError).
func pyOSError(err error) string {
	var pe *os.PathError
	if errors.As(err, &pe) {
		if en, ok := pe.Err.(interface{ Error() string }); ok {
			msg := en.Error()
			if msg != "" {
				msg = strings.ToUpper(msg[:1]) + msg[1:]
			}
			return fmt.Sprintf("%s: '%s'", msg, pe.Path)
		}
	}
	return err.Error()
}

// DeleteUserTheme is delete_user_theme.
func DeleteUserTheme(dir, id string) error {
	if IsBuiltinTheme(id) {
		return fmt.Errorf("Cannot delete builtin theme: %s", pyRepr(id))
	}
	err := os.Remove(filepath.Join(dir, id+".ini"))
	if err != nil && !os.IsNotExist(err) {
		return err
	}
	return nil
}

// ImportThemeINI is import_theme_from_file over the file's text; stem is
// the file name without its extension (the label fallback).
func ImportThemeINI(dir, text, stem string) (string, error) {
	ini := caseINI(text)
	cols, ok := ini["colors"]
	if !ok {
		return "", errors.New("Missing [colors] section")
	}
	label := stem
	if v, ok := ini["theme"]["name"]; ok {
		label = v
	}
	colors := map[string]string{}
	for _, k := range ThemeKeys {
		v := cols[k]
		if v == "" && ThemeKeysOptional[k] {
			colors[k] = DefaultFor(k, colors)
			continue
		}
		if !ValidColor(v) {
			return "", fmt.Errorf("Invalid or missing color for %s", k)
		}
		colors[k] = v
	}
	return SaveUserTheme(dir, label, colors, "")
}

// ── theme_share.py ──────────────────────────────────────────────────────────

var shareColorRE = regexp.MustCompile(`^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$`)

// shareColorOK is _COLOR_RE.match (Python's $ also matches before a final \n).
func shareColorOK(v string) bool {
	return shareColorRE.MatchString(strings.TrimSuffix(v, "\n"))
}

func validateShareColors(colors any) (map[string]string, error) {
	m, ok := colors.(map[string]any)
	if !ok {
		return nil, errors.New("'colors' must be a JSON object")
	}
	out := map[string]string{}
	for _, k := range ThemeKeys {
		raw, ok := m[k]
		if !ok {
			if ThemeKeysOptional[k] {
				out[k] = DefaultFor(k, out)
				continue
			}
			return nil, fmt.Errorf("colors missing key: %s", k)
		}
		s, ok := raw.(string)
		if !ok || !shareColorOK(s) {
			return nil, fmt.Errorf("invalid color for %s: %s", k, pyValueRepr(raw))
		}
		out[k] = s
	}
	return out, nil
}

// pyValueRepr is repr() of a decoded JSON value.
func pyValueRepr(v any) string {
	switch x := v.(type) {
	case nil:
		return "None"
	case bool:
		if x {
			return "True"
		}
		return "False"
	case string:
		return pyRepr(x)
	case float64:
		return pyNum(x)
	case []any:
		parts := make([]string, len(x))
		for i, e := range x {
			parts[i] = pyValueRepr(e)
		}
		return "[" + strings.Join(parts, ", ") + "]"
	case map[string]any:
		return "{...}"
	}
	return fmt.Sprint(v)
}

// pyNum: a JSON number as Python prints it (integers as int).
func pyNum(f float64) string {
	if f == float64(int64(f)) && f > -1e16 && f < 1e16 {
		return strconv.FormatInt(int64(f), 10)
	}
	return strconv.FormatFloat(f, 'g', -1, 64)
}

// pyStrValue is str() of a decoded JSON value.
func pyStrValue(v any) string {
	if s, ok := v.(string); ok {
		return s
	}
	return pyValueRepr(v)
}

// pyJSONASCII is json.dumps(s) (ensure_ascii) for one string.
func pyJSONASCII(s string) string {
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

// IsThemeLink is is_theme_link.
func IsThemeLink(link string) bool {
	u, err := url.Parse(link)
	if err != nil {
		return false
	}
	return strings.ToLower(u.Scheme) == "arctis-asm" && u.Host == "import-theme" && u.User == nil
}

// BuildThemeLink is build_theme_link.
func BuildThemeLink(name string, colors map[string]string) (string, error) {
	m := map[string]any{}
	for k, v := range colors {
		m[k] = v
	}
	valid, err := validateShareColors(m)
	if err != nil {
		return "", err
	}
	var b strings.Builder
	b.WriteString(`{"v":1,"name":` + pyJSONASCII(name) + `,"colors":{`)
	for i, k := range ThemeKeys {
		if i > 0 {
			b.WriteByte(',')
		}
		b.WriteString(pyJSONASCII(k) + ":" + pyJSONASCII(valid[k]))
	}
	b.WriteString("}}")
	return "arctis-asm://import-theme?data=" + base64.RawURLEncoding.EncodeToString([]byte(b.String())), nil
}

// b64DecodeLoose is _b64_decode: base64 / base64url, missing padding
// tolerated, characters outside the alphabet discarded (b64decode's
// validate=False).
func b64DecodeLoose(s string) ([]byte, error) {
	s = strings.TrimSpace(s)
	s = strings.NewReplacer("-", "+", "_", "/").Replace(s)
	pad := (4 - len(s)%4) % 4
	s += strings.Repeat("=", pad)
	var clean strings.Builder
	for _, r := range s {
		if r >= 'A' && r <= 'Z' || r >= 'a' && r <= 'z' || r >= '0' && r <= '9' || r == '+' || r == '/' || r == '=' {
			clean.WriteRune(r)
		}
	}
	c := clean.String()
	// Data after the first padding is ignored by binascii; stop there.
	if i := strings.Index(c, "="); i >= 0 {
		c = strings.TrimRight(c[:i], "=")
		c += strings.Repeat("=", (4-len(c)%4)%4)
	}
	if len(c)%4 == 1 {
		return nil, errors.New("Invalid base64-encoded string")
	}
	return base64.StdEncoding.DecodeString(c)
}

// DecodeThemeLink is decode_theme_link → (name, colors).
func DecodeThemeLink(link string) (string, map[string]string, error) {
	u, err := url.Parse(link)
	if err != nil {
		return "", nil, fmt.Errorf("invalid URL: %v", err)
	}
	if strings.ToLower(u.Scheme) != "arctis-asm" {
		return "", nil, fmt.Errorf("expected scheme 'arctis-asm', got '%s'", strings.ToLower(u.Scheme))
	}
	host := u.Host
	if u.User != nil {
		host = u.User.String() + "@" + host
	}
	if host != "import-theme" {
		return "", nil, fmt.Errorf("expected host 'import-theme', got '%s'", host)
	}
	q, _ := url.ParseQuery(u.RawQuery)
	data := ""
	if v := q["data"]; len(v) > 0 {
		data = v[0]
	}
	if data == "" {
		return "", nil, errors.New("missing 'data' query parameter")
	}
	raw, err := b64DecodeLoose(data)
	if err != nil {
		return "", nil, fmt.Errorf("could not decode payload: %v", err)
	}
	var payload any
	if err := json.Unmarshal(raw, &payload); err != nil {
		return "", nil, fmt.Errorf("could not decode payload: %v", err)
	}
	obj, ok := payload.(map[string]any)
	if !ok {
		return "", nil, errors.New("payload must be a JSON object")
	}
	name, ok := obj["name"]
	if !ok {
		return "", nil, errors.New("payload missing 'name'")
	}
	if _, ok := obj["colors"]; !ok {
		return "", nil, errors.New("payload missing 'colors'")
	}
	colors, err := validateShareColors(obj["colors"])
	if err != nil {
		return "", nil, err
	}
	return pyStrValue(name), colors, nil
}

func themeLabel(s *Server, id string) string {
	if id == SystemThemeID {
		used, strs := loadLang(CurrentLang())
		_ = used
		if v := strs["ui"]["theme_follow_system"]; v != "" {
			return v
		}
		return "Follow the system"
	}
	if l, ok := ThemeLabels[id]; ok {
		return l
	}
	for _, u := range LoadUserThemes(s.Log) {
		if u.ID == id {
			return u.Label
		}
	}
	return id
}

func themeColors(s *Server, id string) map[string]string {
	if id == SystemThemeID {
		return SystemColors()
	}
	if t, ok := Themes[id]; ok {
		return t
	}
	for _, u := range LoadUserThemes(s.Log) {
		if u.ID == id {
			return u.Colors
		}
	}
	return Themes["steelseries"]
}

func init() {
	// theme.meta → {groups, labels}: THEME_GROUPS and COLOR_LABEL_KEYS.
	Handle("theme.meta", func(s *Server, _ json.RawMessage) (any, error) {
		return map[string]any{"groups": ThemeGroups, "labels": ColorLabelKeys}, nil
	})
	// theme.save {label, colors, id?} → theme id (save_user_theme).
	Handle("theme.save", func(s *Server, raw json.RawMessage) (any, error) {
		var a struct {
			Label  string            `json:"label"`
			Colors map[string]string `json:"colors"`
			ID     string            `json:"id"`
		}
		if err := json.Unmarshal(raw, &a); err != nil {
			return nil, err
		}
		return SaveUserTheme(UserThemesDir(), a.Label, a.Colors, a.ID)
	})
	// theme.delete {id} (delete_user_theme).
	Handle("theme.delete", func(s *Server, raw json.RawMessage) (any, error) {
		var a struct {
			ID string `json:"id"`
		}
		if err := json.Unmarshal(raw, &a); err != nil {
			return nil, err
		}
		return true, DeleteUserTheme(UserThemesDir(), a.ID)
	})
	// theme.get {id} → {label, colors} (get_theme_label / get_theme).
	Handle("theme.get", func(s *Server, raw json.RawMessage) (any, error) {
		var a struct {
			ID string `json:"id"`
		}
		if err := json.Unmarshal(raw, &a); err != nil {
			return nil, err
		}
		return map[string]any{"label": themeLabel(s, a.ID), "colors": themeColors(s, a.ID)}, nil
	})
	// theme.export {name, colors} → {link, ini} (ThemeExportDialog).
	Handle("theme.export", func(s *Server, raw json.RawMessage) (any, error) {
		var a struct {
			Name   string            `json:"name"`
			Colors map[string]string `json:"colors"`
		}
		if err := json.Unmarshal(raw, &a); err != nil {
			return nil, err
		}
		link, err := BuildThemeLink(a.Name, a.Colors)
		if err != nil {
			return nil, err
		}
		ini, err := ThemeINI(a.Name, fillColors(a.Colors, func(string) string { return "#000000" }))
		if err != nil {
			return nil, err
		}
		return map[string]any{"link": link, "ini": ini}, nil
	})
	// theme.write_file {path, text}: the .ini the export dialog saves.
	Handle("theme.write_file", func(s *Server, raw json.RawMessage) (any, error) {
		var a struct {
			Path string `json:"path"`
			Text string `json:"text"`
		}
		if err := json.Unmarshal(raw, &a); err != nil {
			return nil, err
		}
		if strings.HasPrefix(a.Path, "~/") {
			h, _ := os.UserHomeDir()
			a.Path = filepath.Join(h, a.Path[2:])
		}
		return filepath.Base(a.Path), os.WriteFile(a.Path, []byte(a.Text), 0o666)
	})
	// theme.import_file {path} | {text, stem} → theme id (import_theme_from_file).
	Handle("theme.import_file", func(s *Server, raw json.RawMessage) (any, error) {
		var a struct {
			Path string `json:"path"`
			Text string `json:"text"`
			Stem string `json:"stem"`
		}
		if err := json.Unmarshal(raw, &a); err != nil {
			return nil, err
		}
		if a.Path != "" {
			b, err := os.ReadFile(a.Path)
			if err != nil {
				return nil, errors.New(pyOSError(err))
			}
			a.Text = string(b)
			a.Stem = strings.TrimSuffix(filepath.Base(a.Path), filepath.Ext(a.Path))
		}
		return ImportThemeINI(UserThemesDir(), a.Text, a.Stem)
	})
	// theme.import_link {url} → {id, name}, or {invalid: true} when it is no
	// theme link at all (is_theme_link), or an error (ThemeImportError ...).
	Handle("theme.import_link", func(s *Server, raw json.RawMessage) (any, error) {
		var a struct {
			URL string `json:"url"`
		}
		if err := json.Unmarshal(raw, &a); err != nil {
			return nil, err
		}
		if !IsThemeLink(a.URL) {
			return map[string]any{"invalid": true}, nil
		}
		name, colors, err := DecodeThemeLink(a.URL)
		if err != nil {
			return nil, err
		}
		id, err := SaveUserTheme(UserThemesDir(), name, colors, "")
		if err != nil {
			return nil, err
		}
		return map[string]any{"id": id, "name": name}, nil
	})
}
