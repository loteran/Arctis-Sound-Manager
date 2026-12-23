// Package general is settings.py's GeneralSettings: general_settings.yaml,
// its defaults, its validation and the settings_config the GUI draws.
package general

import (
	"bytes"
	"encoding/json"
	"fmt"
	"log/slog"
	"os"
	"path/filepath"
	"slices"
	"sync"

	"github.com/loteran/arctis-sound-manager/go/internal/device"
	"github.com/loteran/arctis-sound-manager/go/internal/profile"
	"golang.org/x/sys/unix"
	"gopkg.in/yaml.v3"
)

type field struct {
	name string
	def  func() any
}

func v(x any) func() any { return func() any { return x } }

var defaultDisplayOrder = []string{"sonar_mode", "profile", "eq", "eq_chat", "media", "spare_battery", "anc", "weather"}

// fields in GeneralSettings' annotation order (to_dict keeps it).
var fields = []field{
	{"redirect_audio_on_connect", v(true)},
	{"redirect_audio_on_connect_channel", v(0)},
	{"redirect_audio_on_disconnect", v(false)},
	{"redirect_audio_on_disconnect_device", v(nil)},
	{"auto_repair_audio", v(true)},
	{"external_output_device", v(nil)},
	{"external_max_channels", v(true)},
	{"preferred_device", v(nil)},
	{"generic_device_mode", v(false)},
	{"usb_transport", v(1)},
	{"generic_output_device", v(nil)},
	{"generic_input_device", v(nil)},
	{"hrir_id", v("atmos")},
	{"micro_input_source", v("__auto__")},
	{"micro_alt_source", v("")},
	{"micro_autoswitch", v(0)},
	{"aux_enabled", v(false)},
	{"streamer_mode", v(false)},
	{"output_balance_enabled", v(false)},
	{"output_volume_left", v(100)},
	{"output_volume_right", v(100)},
	{"output_channel_visible", v(true)},
	{"hidden_channels", func() any { return []any{} }},
	{"chatmix_channels", func() any { return []any{"game"} }},
	{"headset_idle_off_minutes", v(0)},
	{"clips_enabled", v(false)},
	{"clips_autostart", v(false)},
	{"clips_capture_window", v(false)},
	{"clips_fps", v(0)},
	{"clips_directory", v(nil)},
	{"pipewire_quantum", v(0)},
	{"oled_brightness", v(8)},
	{"oled_screen_timeout", v(30)},
	{"oled_scroll_speed", v(2)},
	{"oled_eq_scroll_speed", v(2)},
	{"oled_custom_display", v(true)},
	{"oled_show_time", v(true)},
	{"oled_show_battery", v(true)},
	{"oled_show_profile", v(true)},
	{"oled_show_eq", v(true)},
	{"oled_show_mic_status", v(true)},
	{"oled_show_sonar_mode", v(true)},
	{"oled_show_eq_chat", v(false)},
	{"oled_show_media", v(true)},
	{"oled_show_weather_city", v(true)},
	{"oled_show_spare_battery", v(false)},
	{"oled_show_anc", v(false)},
	{"oled_off_when_away", v(true)},
	{"oled_time_24h", v(true)},
	{"oled_display_order", func() any { return toAnyList(defaultDisplayOrder) }},
	{"oled_font_time", v(20)},
	{"oled_font_battery", v(16)},
	{"oled_font_mic", v(12)},
	{"oled_font_profile", v(8)},
	{"oled_font_eq", v(8)},
	{"oled_font_eq_chat", v(8)},
	{"oled_font_media", v(8)},
	{"oled_font_spare_battery", v(10)},
	{"oled_font_anc", v(10)},
	{"oled_font_sonar_mode", v(8)},
	{"oled_font_weather_temp", v(20)},
	{"weather_enabled", v(false)},
	{"weather_location", v("")},
	{"weather_lat", v(0.0)},
	{"weather_lon", v(0.0)},
	{"weather_units", v("celsius")},
	{"weather_city_display", v("")},
	{"systray_show_battery", v(true)},
	{"systray_icon_color", v(0)},
	{"systray_chatmix_osd", v(true)},
	{"systray_master_osd", v(false)},
	{"preset_sync_enabled", v(true)},
	{"preset_sync_announce", v(true)},
	{"theme", v("steelseries")},
}

func toAnyList(s []string) []any {
	out := make([]any, len(s))
	for i, x := range s {
		out[i] = x
	}
	return out
}

func isField(name string) bool {
	for _, f := range fields {
		if f.name == name {
			return true
		}
	}
	return false
}

// Config is one ConfigSetting: name, type, default, then its kwargs in order.
type Config struct {
	Name    string
	Type    string
	Default any
	Kw      *profile.OrderedMap
	// valid values for a button group (values_mapping keys); nil = any int
	allowed []int
	min     *int
	max     *int
}

func (c Config) ToDict() *profile.OrderedMap {
	m := &profile.OrderedMap{M: map[string]any{}}
	m.Set("type", c.Type)
	m.Set("default_value", c.Default)
	if c.Kw != nil {
		for _, k := range c.Kw.Keys {
			m.Set(k, c.Kw.M[k])
		}
	}
	return m
}

func om(kv ...any) *profile.OrderedMap {
	m := &profile.OrderedMap{M: map[string]any{}}
	for i := 0; i+1 < len(kv); i += 2 {
		m.Set(fmt.Sprint(kv[i]), kv[i+1])
	}
	return m
}

func ip(n int) *int { return &n }

func toggle(name string, def bool, extra ...any) Config {
	kw := om("values", om("on", true, "off", false, "off_label", "off", "on_label", "on"))
	for i := 0; i+1 < len(extra); i += 2 {
		kw.Set(fmt.Sprint(extra[i]), extra[i+1])
	}
	return Config{Name: name, Type: "toggle", Default: def, Kw: kw}
}

func buttons(name string, def int, mapping [][2]any, extra ...any) Config {
	vm := om()
	var allowed []int
	for _, p := range mapping {
		vm.Set(fmt.Sprint(p[0]), p[1])
		allowed = append(allowed, p[0].(int))
	}
	kw := om("values_mapping", vm)
	for i := 0; i+1 < len(extra); i += 2 {
		kw.Set(fmt.Sprint(extra[i]), extra[i+1])
	}
	return Config{Name: name, Type: "button_group", Default: def, Kw: kw, allowed: allowed}
}

func sel(name string, def any, source, label string) Config {
	return Config{Name: name, Type: "select", Default: def,
		Kw: om("options_source", source, "options_mapping", om("value", "id", "label", label))}
}

func slider(name string, def, lo, hi, step int, extra ...any) Config {
	kw := om("min", lo, "max", hi, "step", step)
	for i := 0; i+1 < len(extra); i += 2 {
		kw.Set(fmt.Sprint(extra[i]), extra[i+1])
	}
	return Config{Name: name, Type: "slider", Default: def, Kw: kw, min: ip(lo), max: ip(hi)}
}

var SettingsConfig = []Config{
	toggle("redirect_audio_on_connect", true),
	buttons("redirect_audio_on_connect_channel", 0, [][2]any{{0, "redirect_channel_media"}, {1, "redirect_channel_game"}, {2, "redirect_channel_chat"}}),
	toggle("redirect_audio_on_disconnect", false, "inert_without", "redirect_audio_on_disconnect_device"),
	sel("redirect_audio_on_disconnect_device", nil, "pulse_audio_devices", "description"),
	sel("external_output_device", nil, "external_audio_devices", "description"),
	toggle("external_max_channels", true),
	sel("preferred_device", nil, "connected_arctis_devices", "name"),
	buttons("headset_idle_off_minutes", 0, [][2]any{{0, "never"}, {1, "1_minute"}, {5, "5_minutes"}, {10, "10_minutes"}, {15, "15_minutes"}, {20, "20_minutes"}, {30, "30_minutes"}, {45, "45_minutes"}, {60, "60_minutes"}, {75, "75_minutes"}, {90, "90_minutes"}}),
	buttons("usb_transport", 1, [][2]any{{1, "usb_transport_hidraw"}, {0, "usb_transport_libusb"}}),
	toggle("generic_device_mode", false),
	sel("generic_output_device", nil, "external_audio_devices", "description"),
	sel("generic_input_device", nil, "pulse_audio_sources", "description"),
	sel("hrir_id", nil, "hrir_files", "name"),
	sel("micro_input_source", "__auto__", "pulse_audio_sources", "name"),
	sel("micro_alt_source", "", "pulse_audio_sources", "name"),
	buttons("micro_autoswitch", 0, [][2]any{{0, "micro_autoswitch_off"}, {1, "micro_autoswitch_connection"}, {2, "micro_autoswitch_mute"}, {3, "micro_autoswitch_both"}},
		"option_requires_status", om("2", "mic_status")),
	buttons("pipewire_quantum", 0, [][2]any{{0, "pipewire_quantum_auto"}, {1024, "pipewire_quantum_1024"}, {2048, "pipewire_quantum_2048"}}),
	toggle("systray_show_battery", true),
	toggle("systray_chatmix_osd", true),
	toggle("systray_master_osd", false),
	buttons("systray_icon_color", 0, [][2]any{{0, "systray_icon_color_auto"}, {1, "systray_icon_color_white"}, {2, "systray_icon_color_black"}}),
	toggle("preset_sync_enabled", true),
	toggle("preset_sync_announce", true),
}

var DacSettingsConfig = []Config{
	toggle("oled_custom_display", true),
	slider("oled_brightness", 8, 0, 10, 1),
	slider("oled_screen_timeout", 30, 0, 300, 10, "values_mapping", om("0", "never")),
	toggle("oled_off_when_away", true),
	slider("oled_scroll_speed", 2, 0, 5, 1),
	slider("oled_eq_scroll_speed", 2, 0, 5, 1),
	toggle("oled_show_time", true),
	toggle("oled_time_24h", true),
	toggle("oled_show_battery", true),
	toggle("oled_show_profile", true),
	toggle("oled_show_eq", true),
	toggle("oled_show_mic_status", true),
	toggle("oled_show_sonar_mode", true),
	toggle("oled_show_eq_chat", false),
	toggle("oled_show_media", true),
	toggle("oled_show_weather_city", true),
	toggle("oled_show_spare_battery", false),
	toggle("oled_show_anc", false),
}

func FindConfig(name string) *Config {
	for _, list := range [][]Config{SettingsConfig, DacSettingsConfig} {
		for i := range list {
			if list[i].Name == name {
				return &list[i]
			}
		}
	}
	return nil
}

// Int reads an integer the way Python's `type(v) is int` would: bools and
// non-integral numbers are not ints.
func Int(x any) (int, bool) {
	switch n := x.(type) {
	case int:
		return n, true
	case int64:
		return int(n), true
	case uint64:
		return int(n), true
	case json.Number:
		i, err := n.Int64()
		return int(i), err == nil
	}
	return 0, false
}

// Valid is validate_config_setting_value.
func (c Config) Valid(x any) bool {
	switch c.Type {
	case "toggle":
		_, ok := x.(bool)
		return ok
	case "select":
		if x == nil {
			return true
		}
		_, ok := x.(string)
		return ok
	case "slider":
		n, ok := Int(x)
		if !ok {
			return false
		}
		return (c.min == nil || n >= *c.min) && (c.max == nil || n <= *c.max)
	case "button_group":
		n, ok := Int(x)
		if !ok {
			return false
		}
		return c.allowed == nil || slices.Contains(c.allowed, n)
	}
	return false
}

var hrirMigrations = map[string]string{"ssc_hù": "ssc_hu", "ssc_hù+": "ssc_hu+"}

// Settings is the live general settings: what the file holds over the
// defaults. Safe for concurrent use.
type Settings struct {
	mu   sync.Mutex
	data map[string]any
	// ValidHrir reports whether an hrir_id is in the bundled catalogue.
	ValidHrir func(string) bool
	log       *slog.Logger
}

func Path() string { return filepath.Join(device.SettingsDir(), "general_settings.yaml") }

// Load is GeneralSettings.read_from_file.
func Load(log *slog.Logger, validHrir func(string) bool) *Settings {
	s := &Settings{data: map[string]any{}, ValidHrir: validHrir, log: log}
	path := Path()
	raw, err := os.ReadFile(path)
	if err != nil {
		s.normalise()
		return s
	}
	var data map[string]any
	if err := yaml.Unmarshal(raw, &data); err != nil || data == nil {
		log.Warn("general_settings.yaml is unreadable; backing up and using defaults", "err", err)
		os.Rename(path, path+".broken")
		s.normalise()
		return s
	}
	if id, ok := data["hrir_id"].(string); ok {
		if m, ok := hrirMigrations[id]; ok {
			data["hrir_id"] = m
		}
	}
	if _, has := data["chatmix_channels"]; !has {
		if old, ok := data["chatmix_extra_channels"].([]any); ok {
			delete(data, "chatmix_extra_channels")
			ch := []any{"game"}
			for _, c := range old {
				if c != "game" {
					ch = append(ch, c)
				}
			}
			data["chatmix_channels"] = ch
		}
	}
	for k, val := range data {
		if c := FindConfig(k); c != nil && !c.Valid(val) {
			log.Warn("general_settings.yaml: value out of domain; using default", "key", k, "value", val)
			delete(data, k)
		}
	}
	if id, ok := data["hrir_id"].(string); ok && validHrir != nil && !validHrir(id) {
		log.Warn("general_settings.yaml: hrir_id not in the HRIR catalogue; using default", "hrir_id", id)
		delete(data, "hrir_id")
	}
	s.data = data
	s.normalise()
	return s
}

// normalise keeps oled_display_order to the known items, adding new ones.
func (s *Settings) normalise() {
	var order []any
	if o, ok := s.data["oled_display_order"].([]any); ok {
		order = append(order, o...)
	} else {
		order = toAnyList(defaultDisplayOrder)
	}
	for _, k := range defaultDisplayOrder {
		if !slices.Contains(order, any(k)) {
			order = append(order, k)
		}
	}
	out := []any{}
	for _, k := range order {
		if ks, ok := k.(string); ok && slices.Contains(defaultDisplayOrder, ks) {
			out = append(out, k)
		}
	}
	s.data["oled_display_order"] = out
}

// Get is a field's value (file over default).
func (s *Settings) Get(name string) any {
	s.mu.Lock()
	defer s.mu.Unlock()
	return pyValue(s.get(name))
}

func (s *Settings) get(name string) any {
	if x, ok := s.data[name]; ok {
		return x
	}
	for _, f := range fields {
		if f.name == name {
			return f.def()
		}
	}
	return nil
}

// PyFloat marshals like Python's json: 0.0, not 0.
type PyFloat float64

func (f PyFloat) MarshalJSON() ([]byte, error) {
	b, err := json.Marshal(float64(f))
	if err != nil {
		return nil, err
	}
	if !bytes.ContainsAny(b, ".eE") {
		b = append(b, '.', '0')
	}
	return b, nil
}

// MarshalYAML writes a float as a float (41.0), like PyYAML.
func (f PyFloat) MarshalYAML() (any, error) {
	b, _ := f.MarshalJSON()
	return &yaml.Node{Kind: yaml.ScalarNode, Tag: "!!float", Value: string(b)}, nil
}

func pyValue(v any) any {
	if f, ok := v.(float64); ok {
		return PyFloat(f)
	}
	return v
}

// ToDict is GeneralSettings.to_dict(): every field, in declaration order.
func (s *Settings) ToDict() *profile.OrderedMap {
	s.mu.Lock()
	defer s.mu.Unlock()
	m := &profile.OrderedMap{M: map[string]any{}}
	for _, f := range fields {
		m.Set(f.name, pyValue(s.get(f.name)))
	}
	return m
}

// Has reports whether name is a GeneralSettings field.
func Has(name string) bool { return isField(name) }

// lockFile serialises writers across processes: the daemon and the GUI both
// write general_settings.yaml. Without a lock the write still goes ahead.
func lockFile() func() {
	path := Path() + ".lock"
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		return func() {}
	}
	f, err := os.OpenFile(path, os.O_RDWR|os.O_CREATE, 0o644)
	if err != nil {
		return func() {}
	}
	if err := unix.Flock(int(f.Fd()), unix.LOCK_EX); err != nil {
		f.Close()
		return func() {}
	}
	return func() { f.Close() } // closing drops the lock
}

// Set stores one field and writes the file. The other fields are read from
// the file again first: another process may have changed them since Load, and
// writing the copy held here would undo that.
func (s *Settings) Set(name string, value any) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	defer lockFile()()
	if _, err := os.Stat(Path()); err == nil {
		s.data = Load(s.log, s.ValidHrir).data
	}
	if json, ok := value.(json.Number); ok {
		if i, err := json.Int64(); err == nil {
			value = int(i)
		} else if f, err := json.Float64(); err == nil {
			value = f
		}
	}
	s.data[name] = value
	return s.write()
}

func (s *Settings) write() error {
	out := map[string]any{}
	for k, val := range s.data {
		if f, ok := val.(float64); ok {
			val = PyFloat(f)
		}
		out[k] = val
	}
	var buf bytes.Buffer
	enc := yaml.NewEncoder(&buf)
	enc.SetIndent(2)
	if err := enc.Encode(out); err != nil {
		return err
	}
	enc.Close()
	return device.AtomicWrite(Path(), buf.Bytes())
}

// ChatmixChannels is chatmix_channels_or_default.
func (s *Settings) ChatmixChannels() []string {
	var out []string
	if l, ok := s.Get("chatmix_channels").([]any); ok {
		for _, c := range l {
			if cs, ok := c.(string); ok {
				out = append(out, cs)
			}
		}
	}
	if len(out) == 0 {
		return []string{"game"}
	}
	return out
}
