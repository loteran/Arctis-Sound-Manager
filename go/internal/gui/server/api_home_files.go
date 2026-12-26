package server

// The files the Channels page reads and writes, in the formats the Python
// writes them (json.dumps defaults unless noted). Paths hang off $HOME like
// the Python's Path.home() / ".config" / "arctis_manager".

import (
	"bytes"
	"encoding/json"
	"errors"
	"io"
	"os"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
	"unicode"

	"github.com/loteran/arctis-sound-manager/go/internal/assets"
	"github.com/loteran/arctis-sound-manager/go/internal/pyfmt"
)

func homeCfg(name ...string) string {
	hm, _ := os.UserHomeDir()
	return filepath.Join(append([]string{hm, ".config", "arctis_manager"}, name...)...)
}

// hWriteTmpReplace is `tmp = path.with_suffix(".tmp"); tmp.write_text(); tmp.replace(path)`.
func hWriteTmpReplace(path, text string) error {
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		return err
	}
	tmp := strings.TrimSuffix(path, filepath.Ext(path)) + ".tmp"
	if err := os.WriteFile(tmp, []byte(text), 0o644); err != nil {
		return err
	}
	return os.Rename(tmp, path)
}

func hWriteText(path, text string) error {
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		return err
	}
	return os.WriteFile(path, []byte(text), 0o644)
}

// ── ordered JSON (Python dicts keep their order) ───────────────────────────

// hLoadOrdered decodes JSON into pyfmt.Obj / []any / json.Number / string /
// bool / nil.
func hLoadOrdered(b []byte) (any, error) {
	dec := json.NewDecoder(bytes.NewReader(b))
	dec.UseNumber()
	v, err := hDecodeOrdered(dec)
	if err != nil {
		return nil, err
	}
	if _, err := dec.Token(); err != io.EOF {
		return nil, errors.New("extra data")
	}
	return v, nil
}

func hDecodeOrdered(dec *json.Decoder) (any, error) {
	tok, err := dec.Token()
	if err != nil {
		return nil, err
	}
	switch t := tok.(type) {
	case json.Delim:
		switch t {
		case '{':
			o := pyfmt.Obj{}
			for dec.More() {
				kt, err := dec.Token()
				if err != nil {
					return nil, err
				}
				v, err := hDecodeOrdered(dec)
				if err != nil {
					return nil, err
				}
				o.Set(kt.(string), v)
			}
			_, err := dec.Token()
			return o, err
		case '[':
			l := []any{}
			for dec.More() {
				v, err := hDecodeOrdered(dec)
				if err != nil {
					return nil, err
				}
				l = append(l, v)
			}
			_, err := dec.Token()
			return l, err
		}
	}
	return tok, nil
}

func hLoadOrderedFile(path string) (any, error) {
	b, err := os.ReadFile(path)
	if err != nil {
		return nil, err
	}
	return hLoadOrdered(b)
}

// hDumpIndent is json.dumps(v, indent=2[, ensure_ascii=False]).
func hDumpIndent(v any, ascii bool) string {
	var b strings.Builder
	hDumpI(&b, v, 0, ascii)
	return b.String()
}

func hDumpStr(s string, ascii bool) string {
	if ascii {
		return pyfmt.JSONString(s)
	}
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
		case r < 0x20:
			b.WriteString(`\u00`)
			b.WriteString(strconv.FormatInt(int64(r)>>4, 16))
			b.WriteString(strconv.FormatInt(int64(r)&15, 16))
		default:
			b.WriteRune(r)
		}
	}
	b.WriteByte('"')
	return b.String()
}

func hDumpI(b *strings.Builder, v any, level int, ascii bool) {
	ind := func(l int) string { return "\n" + strings.Repeat("  ", l) }
	switch x := v.(type) {
	case pyfmt.Obj:
		if len(x) == 0 {
			b.WriteString("{}")
			return
		}
		b.WriteByte('{')
		for i, kv := range x {
			if i > 0 {
				b.WriteByte(',')
			}
			b.WriteString(ind(level + 1))
			b.WriteString(hDumpStr(kv.Key, ascii))
			b.WriteString(": ")
			hDumpI(b, kv.Value, level+1, ascii)
		}
		b.WriteString(ind(level))
		b.WriteByte('}')
	case []any:
		if len(x) == 0 {
			b.WriteString("[]")
			return
		}
		b.WriteByte('[')
		for i, e := range x {
			if i > 0 {
				b.WriteByte(',')
			}
			b.WriteString(ind(level + 1))
			hDumpI(b, e, level+1, ascii)
		}
		b.WriteString(ind(level))
		b.WriteByte(']')
	case []string:
		l := make([]any, len(x))
		for i, s := range x {
			l[i] = s
		}
		hDumpI(b, l, level, ascii)
	case string:
		b.WriteString(hDumpStr(x, ascii))
	default:
		b.WriteString(pyfmt.Dumps(x))
	}
}

// ── routing_overrides.json / hidden_apps.json ──────────────────────────────

func hOverridesFile() string  { return homeCfg("routing_overrides.json") }
func hHiddenAppsFile() string { return homeCfg("hidden_apps.json") }

// hLoadOverrides is _load_overrides (an ordered dict, {} on any error).
func hLoadOverrides() pyfmt.Obj {
	v, err := hLoadOrderedFile(hOverridesFile())
	if o, ok := v.(pyfmt.Obj); ok && err == nil {
		return o
	}
	return pyfmt.Obj{}
}

func hSaveOverrides(o pyfmt.Obj) error { return hWriteTmpReplace(hOverridesFile(), pyfmt.Dumps(o)) }

// hLoadHiddenApps is _load_hidden_apps.
func hLoadHiddenApps() map[string]bool {
	out := map[string]bool{}
	v, err := hLoadOrderedFile(hHiddenAppsFile())
	if err != nil {
		return out
	}
	if l, ok := v.([]any); ok {
		for _, k := range l {
			out[hPyStr(k)] = true
		}
	}
	return out
}

// hPyStr is str() of a decoded JSON value.
func hPyStr(v any) string {
	switch x := v.(type) {
	case string:
		return x
	case json.Number:
		if f, err := x.Float64(); err == nil && strings.ContainsAny(string(x), ".eE") {
			return pyfmt.Float(f)
		}
		return string(x)
	case nil:
		return "None"
	case bool:
		if x {
			return "True"
		}
		return "False"
	}
	return pyfmt.Dumps(v)
}

func hSaveHiddenApps(keys map[string]bool) error {
	l := make([]string, 0, len(keys))
	for k := range keys {
		l = append(l, k)
	}
	sort.Strings(l)
	return hWriteTmpReplace(hHiddenAppsFile(), pyfmt.Dumps(l))
}

// ── channel_volumes.json (channel_volumes.save_channel_volume) ────────────

func hSaveChannelVolume(node string, pct int) error {
	path := homeCfg("channel_volumes.json")
	data := pyfmt.Obj{}
	if v, err := hLoadOrderedFile(path); err == nil {
		if o, ok := v.(pyfmt.Obj); ok {
			for _, kv := range o {
				if n, ok := kv.Value.(json.Number); ok {
					f, _ := n.Float64()
					data.Set(kv.Key, max(0, min(100, int(f))))
				}
			}
		}
	}
	data.Set(node, max(0, min(100, pct)))
	return hWriteTmpReplace(path, pyfmt.Dumps(data))
}

// ── channel_output_devices.json ────────────────────────────────────────────

func hChannelOutputsFile() string { return homeCfg("channel_output_devices.json") }

func hLoadChannelOutputs() pyfmt.Obj {
	v, err := hLoadOrderedFile(hChannelOutputsFile())
	if o, ok := v.(pyfmt.Obj); ok && err == nil {
		return o
	}
	return pyfmt.Obj{}
}

func hSaveChannelOutputs(o pyfmt.Obj) error {
	return hWriteTmpReplace(hChannelOutputsFile(), pyfmt.Dumps(o))
}

// ── output_preference.json (OutputMemory) ──────────────────────────────────

func hLoadOutputMemory() *hOutputMemory {
	v, err := hLoadOrderedFile(homeCfg("output_preference.json"))
	m := &hOutputMemory{}
	if err != nil {
		return m
	}
	o, ok := v.(pyfmt.Obj)
	if !ok {
		return m
	}
	l, ok := o.Get("order")
	if !ok {
		return m
	}
	list, ok := l.([]any)
	if !ok {
		return m
	}
	for _, d := range list {
		if s, ok := d.(string); ok {
			m.Order = append(m.Order, s)
		}
	}
	return m
}

func (m *hOutputMemory) save() error {
	return hWriteText(homeCfg("output_preference.json"), hDumpIndent(pyfmt.Obj{{Key: "order", Value: append([]string{}, m.Order...)}}, true))
}

// ── EQ presets (tray_eq_presets.py / sonar_page.py) ────────────────────────

func hCurrentEQMode() string {
	b, err := os.ReadFile(homeCfg(".eq_mode"))
	if err != nil {
		return "custom"
	}
	return pyfmt.Strip(string(b))
}

// hListSonarChannelPresets is list_sonar_channel_presets(channel, limit=None).
func hListSonarChannelPresets(channel string) []string {
	v, err := hLoadOrderedFile(homeCfg(".sonar_favorites_" + channel + ".json"))
	out := []string{}
	if err != nil {
		return out
	}
	l, ok := v.([]any)
	if !ok {
		return out
	}
	for _, n := range l {
		if pyfmt.Truthy(n) {
			s, ok := n.(string)
			if !ok {
				return []string{} // json names must be str; anything else raised
			}
			out = append(out, s)
		}
	}
	return out
}

// hGetSonarActivePreset is get_sonar_active_preset.
func hGetSonarActivePreset(channel string) string {
	b, err := os.ReadFile(homeCfg(".sonar_preset_" + channel))
	if err != nil {
		return ""
	}
	return pyfmt.Strip(string(b))
}

var hChannelTag = map[string]string{"game": "[Game]", "media": "[Game]", "aux": "[Game]",
	"chat": "[Chat]", "micro": "[Mic]", "output": "[Game]"}

// presetOrigin: "own", "community" or "" (bundled / synced).
type hPresetEntry struct {
	Name   string `json:"name"`
	Origin string `json:"origin"`
}

// hListPresetOrigins is _list_presets(channel) reduced to each name's folder.
func hListPresetOrigins(channel string) map[string]string {
	tag, ok := hChannelTag[channel]
	if !ok {
		tag = "[Game]"
	}
	suffix := " " + tag + ".json"
	out := map[string]string{}
	dirs := []struct{ dir, origin string }{
		{filepath.Join(assets.Dir("ASM_GUI_PRESETS", "gui/presets")), "bundled"},
		{homeCfg("sonar_presets"), "own"},
		{homeCfg("sonar_presets_community"), "community"},
		{homeCfg("sonar_presets_synced"), "synced"},
	}
	for _, d := range dirs {
		matches, _ := filepath.Glob(filepath.Join(d.dir, "*.json"))
		sort.Strings(matches)
		for _, p := range matches {
			base := filepath.Base(p)
			if !strings.HasSuffix(base, suffix) {
				continue
			}
			stem := strings.TrimSuffix(base, ".json")
			name := pyfmt.Strip(stem[:len(stem)-len(tag)-1])
			if _, dup := out[name]; !dup {
				out[name] = d.origin
			}
		}
	}
	return out
}

// hPresetDialogEntries is _PresetSearchDialog's list for *items*: own first,
// then community, alphabetical within each, then the rest in order.
func hPresetDialogEntries(channel string, items []string) []hPresetEntry {
	known := hListPresetOrigins(channel)
	var own, comm, rest []string
	for _, n := range items {
		switch known[n] {
		case "own":
			own = append(own, n)
		case "community":
			comm = append(comm, n)
		default:
			rest = append(rest, n)
		}
	}
	sort.Strings(own)
	sort.Strings(comm)
	out := []hPresetEntry{}
	for _, n := range own {
		out = append(out, hPresetEntry{n, "own"})
	}
	for _, n := range comm {
		out = append(out, hPresetEntry{n, "community"})
	}
	for _, n := range rest {
		out = append(out, hPresetEntry{n, ""})
	}
	return out
}

// ── profiles (profile_manager.py) ──────────────────────────────────────────

var hProfileChannels = []string{"game", "media", "chat", "micro", "output"}

var hDacKeys = []string{
	"oled_custom_display", "oled_brightness", "oled_screen_timeout", "oled_scroll_speed",
	"oled_eq_scroll_speed", "oled_show_time", "oled_time_24h", "oled_show_battery",
	"oled_show_profile", "oled_show_eq", "oled_display_order", "oled_font_time",
	"oled_font_battery", "oled_font_profile", "oled_font_eq", "oled_font_weather_temp",
	"weather_enabled", "weather_location", "weather_lat", "weather_lon", "weather_units",
	"weather_city_display",
}

// hProfileSlug is Profile.slug(). Python's \w is Unicode-aware.
func hProfileSlug(name string) string {
	s := strings.TrimSpace(strings.ToLower(name))
	var b strings.Builder
	for _, r := range s {
		if r == '-' || r == '_' || hIsWordRune(r) {
			b.WriteRune(r)
		} else {
			b.WriteByte('_')
		}
	}
	return b.String()
}

func hProfilesDir() string { return homeCfg("profiles") }

// hProfileOrder is asdict(Profile)'s key order.
var hProfileOrder = []string{"name", "presets", "macros", "spatial_audio", "volumes", "eq_mode",
	"dac", "custom_eq_bands", "output_devices", "channels"}

// hProfileDefaults are Profile.load's setdefault()s.
var hProfileDefaults = map[string]func() any{
	"eq_mode": func() any { return "" }, "dac": func() any { return pyfmt.Obj{} },
	"custom_eq_bands": func() any { return []any{} }, "output_devices": func() any { return pyfmt.Obj{} },
	"channels": func() any { return pyfmt.Obj{} },
}

// hLoadProfile is Profile.load: the file's dict, normalised to the
// dataclass' fields (a missing required one or an unknown one is an error,
// as Profile(**data) raises).
func hLoadProfile(path string) (pyfmt.Obj, error) {
	v, err := hLoadOrderedFile(path)
	if err != nil {
		return nil, err
	}
	o, ok := v.(pyfmt.Obj)
	if !ok {
		return nil, errors.New("not a dict")
	}
	for k, def := range hProfileDefaults {
		if _, has := o.Get(k); !has {
			o.Set(k, def())
		}
	}
	out := pyfmt.Obj{}
	for _, k := range hProfileOrder {
		val, has := o.Get(k)
		if !has {
			return nil, errors.New("missing " + k)
		}
		out = append(out, pyfmt.KV{Key: k, Value: val})
	}
	if len(o) != len(out) {
		return nil, errors.New("unexpected keyword argument")
	}
	return out, nil
}

func hProfileName(p pyfmt.Obj) string {
	v, _ := p.Get("name")
	return hPyStr(v)
}

// hListProfiles is Profile.list_all.
func hListProfiles() []pyfmt.Obj {
	matches, _ := filepath.Glob(filepath.Join(hProfilesDir(), "*.json"))
	sort.Strings(matches)
	out := []pyfmt.Obj{}
	for _, p := range matches {
		if prof, err := hLoadProfile(p); err == nil {
			out = append(out, prof)
		}
	}
	return out
}

func hSaveProfile(p pyfmt.Obj) error {
	return hWriteText(filepath.Join(hProfilesDir(), hProfileSlug(hProfileName(p))+".json"), hDumpIndent(p, false))
}

func hDeleteProfile(name string) {
	_ = os.Remove(filepath.Join(hProfilesDir(), hProfileSlug(name)+".json"))
}

// hActiveProfileName is active_profile_name ("" = None).
func hActiveProfileName() string {
	b, err := os.ReadFile(homeCfg(".active_profile"))
	if err != nil {
		return ""
	}
	return pyfmt.Strip(string(b))
}

func hSetActiveProfile(name string) {
	_ = os.MkdirAll(homeCfg(), 0o755)
	if name != "" {
		_ = os.WriteFile(homeCfg(".active_profile"), []byte(name), 0o644)
	} else {
		_ = os.Remove(homeCfg(".active_profile"))
	}
}

// hActivePresetName is sonar_page._active_preset_name.
func hActivePresetName(channel string) string {
	b, err := os.ReadFile(homeCfg(".sonar_preset_" + channel))
	if err != nil {
		return "Flat"
	}
	return pyfmt.Strip(string(b))
}

// hLoadMacro is sonar_page._load_macro.
func hLoadMacro(channel string) any {
	path := homeCfg("sonar_macro_" + channel + ".json")
	if _, err := os.Stat(path); err == nil {
		if v, err := hLoadOrderedFile(path); err == nil {
			return v
		}
	}
	return pyfmt.Obj{{Key: "basses", Value: 0.0}, {Key: "voix", Value: 0.0}, {Key: "aigus", Value: 0.0}}
}

// hSpatialDefaults is sonar_page._SPATIAL_DEFAULTS.
func hSpatialDefaults() pyfmt.Obj {
	return pyfmt.Obj{{Key: "enabled", Value: true}, {Key: "auto", Value: false},
		{Key: "mode", Value: "headphones"}, {Key: "immersion", Value: json.Number("50")},
		{Key: "distance", Value: json.Number("50")}}
}

// hLoadSpatialAudio is sonar_page._load_spatial_audio("game").
func hLoadSpatialAudio() pyfmt.Obj {
	out := hSpatialDefaults()
	path := homeCfg("sonar_spatial_audio.json")
	if _, err := os.Stat(path); err != nil {
		return out
	}
	v, err := hLoadOrderedFile(path)
	o, ok := v.(pyfmt.Obj)
	if err != nil || !ok {
		return hSpatialDefaults()
	}
	out.Update(o)
	return out
}

// hSnapshotCustomEQ is _snapshot_custom_eq.
func hSnapshotCustomEQ() []any {
	def := make([]any, 10)
	for i := range def {
		def[i] = 20
	}
	v, err := hLoadOrderedFile(homeCfg("eq_bands.json"))
	l, ok := v.([]any)
	if err != nil || !ok || len(l) != 10 {
		return def
	}
	out := make([]any, 10)
	for i, b := range l {
		switch x := b.(type) {
		case json.Number:
			if n, err := x.Int64(); err == nil {
				out[i] = int(n)
			} else if f, err := x.Float64(); err == nil {
				out[i] = int(f)
			} else {
				return def
			}
		case bool:
			out[i] = map[bool]int{true: 1, false: 0}[x]
		case string:
			n, err := strconv.Atoi(strings.TrimSpace(x))
			if err != nil {
				return def
			}
			out[i] = n
		default:
			return def
		}
	}
	return out
}

// hIsWordRune is Python's Unicode \w minus "_" (letters, digits, numbers).
func hIsWordRune(r rune) bool {
	return unicode.IsLetter(r) || unicode.IsNumber(r) || unicode.Is(unicode.Mn, r)
}
