// Package dbussvc exports the daemon on the session bus under the same
// names, paths and signatures as dbus_service.py, so the existing GUI,
// asm-cli and the Plasma widget talk to it unchanged.
package dbussvc

import (
	"encoding/json"
	"fmt"
	"log/slog"
	"net/http"
	"net/url"
	"os"
	"os/exec"
	"regexp"
	"strconv"
	"strings"
	"time"

	"github.com/godbus/dbus/v5"
	"github.com/godbus/dbus/v5/introspect"
	"github.com/loteran/arctis-sound-manager/go/internal/daemon"
	"github.com/loteran/arctis-sound-manager/go/internal/device"
	"github.com/loteran/arctis-sound-manager/go/internal/general"
	"github.com/loteran/arctis-sound-manager/go/internal/hrir"
	"github.com/loteran/arctis-sound-manager/go/internal/oled"
	"github.com/loteran/arctis-sound-manager/go/internal/profile"
)

const (
	BusName       = "name.giacomofurlan.ArctisManager.Next"
	basePath      = "/name/giacomofurlan/ArctisManager/Next"
	statusIface   = BusName + ".Status"
	settingsIface = BusName + ".Settings"
	statusPath    = basePath + "/Status"
	settingsPath  = basePath + "/Settings"
)

type statusObj struct {
	d *daemon.Daemon
	a Audio
}

func (s statusObj) GetStatus() (string, *dbus.Error) { return s.d.StatusJSON(), nil }

func (s statusObj) GetHealth() (string, *dbus.Error) {
	if s.a == nil {
		return "{}", nil
	}
	return s.a.HealthJSON(), nil
}

func (s statusObj) RepairAudio() (string, *dbus.Error) {
	if s.a == nil {
		return `{"ok": false, "steps": [], "error": "no audio engine"}`, nil
	}
	return s.a.RepairAudioJSON(), nil
}

type settingsObj struct {
	d   *daemon.Daemon
	log *slog.Logger
}

var dacKeys = []string{
	"oled_brightness", "oled_screen_timeout", "oled_scroll_speed", "oled_eq_scroll_speed", "oled_custom_display",
	"oled_show_time", "oled_time_24h", "oled_show_battery", "oled_show_profile",
	"oled_show_eq", "oled_show_mic_status", "oled_show_sonar_mode", "oled_show_eq_chat",
	"oled_show_media", "oled_show_spare_battery", "oled_show_anc", "oled_off_when_away",
	"oled_show_weather_city", "oled_display_order",
	"oled_font_time", "oled_font_battery", "oled_font_mic", "oled_font_profile",
	"oled_font_eq", "oled_font_eq_chat", "oled_font_media", "oled_font_sonar_mode",
	"oled_font_spare_battery", "oled_font_anc", "oled_font_weather_temp",
	"weather_enabled", "weather_location", "weather_units", "weather_city_display",
}

func newOM() *profile.OrderedMap { return &profile.OrderedMap{M: map[string]any{}} }

// GetSettings is dbus_service.py's get_settings, key for key.
func (s settingsObj) GetSettings() (string, *dbus.Error) {
	gs := s.d.General
	out := newOM()
	out.Set("general", gs.ToDict())
	out.Set("permission_error", false)
	out.Set("device", map[string]any{})
	dac := newOM()
	for _, k := range dacKeys {
		dac.Set(k, gs.Get(k))
	}
	out.Set("dac", dac)
	cfg := newOM()
	for _, c := range general.SettingsConfig {
		cfg.Set(c.Name, c.ToDict())
	}
	dcfg := newOM()
	for _, c := range general.DacSettingsConfig {
		dcfg.Set(c.Name, c.ToDict())
	}
	out.Set("settings_config", cfg)
	out.Set("dac_settings_config", dcfg)
	if e := s.d.Engine(); e != nil {
		out.Set("device", e.Store.Ordered())
		station := newOM()
		for _, st := range e.Profile.Settings {
			m := st.Config()
			cfg.Set(st.Name, m)
			if st.Section == "station" {
				station.Set(st.Name, m)
			}
		}
		out.Set("station_settings_config", station)
		// device_state.py strips the brand for node descriptions and the GUI.
		out.Set("device_name", strings.ReplaceAll(e.Profile.Name, "SteelSeries ", ""))
		// The headset sink ASM feeds; filled in by the PipeWire side.
		po := ""
		if s.d.PhysicalOut != nil {
			po = s.d.PhysicalOut()
		}
		out.Set("physical_out", po)
		out.Set("vendor_id", fmt.Sprintf("0x%04x", e.Profile.VendorID))
		out.Set("product_id", fmt.Sprintf("0x%04x", e.ProductID))
		screen, _ := oled.ForProfile(e.Profile)
		out.Set("has_dac", screen != nil)
		out.Set("has_hardware_eq", e.Profile.HasHardwareEq())
		out.Set("hardware_eq_range_db", e.Profile.HardwareEqRangeDB())
	}
	b, err := json.Marshal(out)
	if err != nil {
		return "", dbus.MakeFailedError(err)
	}
	return string(b), nil
}

func pyJSONList(v []int) string {
	parts := make([]string, len(v))
	for i, x := range v {
		parts[i] = strconv.Itoa(x)
	}
	return "[" + strings.Join(parts, ", ") + "]"
}

func noDevice() string { return `{"ok": false, "error": "no_device"}` }

// SendEqCommand validates, saves eq_bands.json, then writes the curve.
func (s settingsObj) SendEqCommand(bandsJSON string) (bool, *dbus.Error) {
	dec := json.NewDecoder(strings.NewReader(bandsJSON))
	dec.UseNumber()
	var bands []any
	if err := dec.Decode(&bands); err != nil || len(bands) != 10 {
		return false, nil
	}
	e := s.d.Engine()
	var clean []int
	var ok bool
	if e != nil {
		clean, ok = e.SanitiseEqBands(bands)
	} else {
		clean, ok = (&device.Engine{Profile: &profile.Profile{}}).WithLog(s.log).SanitiseEqBands(bands)
	}
	if !ok {
		return false, nil
	}
	if err := device.AtomicWrite(device.EqBandsFile(), []byte(pyJSONList(clean))); err != nil {
		s.log.Error("SendEqCommand error", "err", err)
		return false, nil
	}
	if e != nil {
		e.SendEq(clean)
	}
	return true, nil
}

func (s settingsObj) GetEqBands() (string, *dbus.Error) {
	if b, err := os.ReadFile(device.EqBandsFile()); err == nil {
		return string(b), nil
	}
	return pyJSONList([]int{20, 20, 20, 20, 20, 20, 20, 20, 20, 20}), nil
}

func (s settingsObj) ReadHardwareEq() (string, *dbus.Error) {
	e := s.d.Engine()
	if e == nil {
		return noDevice(), nil
	}
	b, _ := json.Marshal(e.ReadHardwareEq())
	return string(b), nil
}

func (s settingsObj) ProbeDevice() (string, *dbus.Error) {
	e := s.d.Engine()
	if e == nil {
		return noDevice(), nil
	}
	b, _ := json.Marshal(e.ProbeDevice(600 * time.Millisecond))
	return string(b), nil
}

// ShowSplash shows the OLED splash; false without a screen.
func (s settingsObj) ShowSplash() (bool, *dbus.Error) {
	return s.d.ShowSplash != nil && s.d.ShowSplash(), nil
}

// GetListOptions fills the SELECT settings' option lists.
func (s settingsObj) GetListOptions(listName string) (string, *dbus.Error) {
	var result any = []any{}
	switch listName {
	case "hrir_files":
		result = hrir.Options()
	case "connected_arctis_devices":
		result = device.Connected(s.d.Profiles)
	case "pulse_audio_devices", "external_audio_devices", "pulse_audio_sources":
		if s.d.ListOptions != nil {
			if l := s.d.ListOptions(listName); l != nil {
				result = l
			}
		}
	}
	b, _ := json.Marshal(result)
	return string(b), nil
}

type geoResult struct {
	lat, lon float64
	name     string
}

// geocode is WeatherService.geocode (Nominatim, first hit, short name).
func geocode(city string, log *slog.Logger) *geoResult {
	q := url.Values{"q": {city}, "format": {"json"}, "limit": {"1"}}
	req, _ := http.NewRequest("GET", "https://nominatim.openstreetmap.org/search?"+q.Encode(), nil)
	req.Header.Set("User-Agent", "ArctisWeather/1.0")
	resp, err := (&http.Client{Timeout: 8 * time.Second}).Do(req)
	if err != nil {
		log.Warn("Geocoding failed", "city", city, "err", err)
		return nil
	}
	defer resp.Body.Close()
	var results []map[string]any
	if err := json.NewDecoder(resp.Body).Decode(&results); err != nil {
		log.Warn("Geocoding failed", "city", city, "err", err)
		return nil
	}
	if len(results) == 0 {
		return nil
	}
	r := results[0]
	lat, err1 := strconv.ParseFloat(fmt.Sprint(r["lat"]), 64)
	lon, err2 := strconv.ParseFloat(fmt.Sprint(r["lon"]), 64)
	if err1 != nil || err2 != nil {
		log.Warn("Geocoding failed", "city", city)
		return nil
	}
	display, _ := r["display_name"].(string)
	if display == "" {
		display = city
	}
	return &geoResult{lat, lon, strings.TrimSpace(strings.Split(display, ",")[0])}
}

// SetWeatherSettings geocodes a changed location and saves the weather settings.
func (s settingsObj) SetWeatherSettings(enabled bool, location, units string) (string, *dbus.Error) {
	gs := s.d.General
	result := newOM()
	result.Set("ok", true)
	result.Set("city", gs.Get("weather_city_display"))
	if cur, _ := gs.Get("weather_location").(string); location != "" && location != cur {
		geo := geocode(location, s.log)
		if geo == nil {
			return `{"ok": false, "error": "City not found"}`, nil
		}
		gs.Set("weather_lat", geo.lat)
		gs.Set("weather_lon", geo.lon)
		gs.Set("weather_city_display", geo.name)
		result.Set("city", geo.name)
		result.Set("lat", general.PyFloat(geo.lat))
		result.Set("lon", general.PyFloat(geo.lon))
	}
	gs.Set("weather_enabled", enabled)
	gs.Set("weather_location", location)
	gs.Set("weather_units", units)
	if s.d.OnGeneralChange != nil {
		go s.d.OnGeneralChange("weather_enabled", enabled)
	}
	b, _ := json.Marshal(result)
	return string(b), nil
}

var fontKeys = map[string]bool{
	"oled_font_time": true, "oled_font_battery": true, "oled_font_mic": true, "oled_font_profile": true,
	"oled_font_eq": true, "oled_font_eq_chat": true, "oled_font_media": true,
	"oled_font_sonar_mode": true, "oled_font_weather_temp": true,
	"oled_font_spare_battery": true, "oled_font_anc": true,
}

var minutesLabel = regexp.MustCompile(`^(\d+)_minutes?$`)

// SetSetting is dbus_service.py's set_setting. Value is JSON.
func (s settingsObj) SetSetting(name, value string) (bool, *dbus.Error) {
	dec := json.NewDecoder(strings.NewReader(value))
	dec.UseNumber()
	var v any
	if err := dec.Decode(&v); err != nil {
		s.log.Error("SetSetting: error while parsing JSON value", "value", value, "err", err)
		return false, nil
	}
	ok := s.set(name, v)
	return ok, nil
}

func isFloat(x any) bool {
	n, ok := x.(json.Number)
	return ok && strings.ContainsAny(n.String(), ".eE")
}

func (s settingsObj) saveGeneral(name string, v any) bool {
	if err := s.d.General.Set(name, v); err != nil {
		s.log.Error("could not write general_settings.yaml", "err", err)
		return false
	}
	if s.d.OnGeneralChange != nil {
		go s.d.OnGeneralChange(name, s.d.General.Get(name))
	}
	return true
}

func (s settingsObj) set(name string, v any) bool {
	switch name {
	case "weather_enabled":
		_, ok := v.(bool)
		return ok && s.saveGeneral(name, v)
	case "weather_location", "weather_units", "weather_city_display":
		_, ok := v.(string)
		return ok && s.saveGeneral(name, v)
	case "weather_lat", "weather_lon":
		return isFloat(v) && s.saveGeneral(name, v)
	case "oled_display_order":
		_, ok := v.([]any)
		return ok && s.saveGeneral(name, v)
	case "hrir_id":
		if v != nil {
			id, ok := v.(string)
			if !ok || !hrir.Valid(id) {
				s.log.Error("SetSetting hrir_id: unknown id", "value", v)
				return false
			}
		}
		return s.saveGeneral(name, v)
	case "output_balance_enabled":
		if _, ok := v.(bool); !ok {
			s.log.Error("SetSetting: expected bool", "setting", name, "value", v)
			return false
		}
		return s.saveGeneral(name, v)
	case "output_volume_left", "output_volume_right":
		n, ok := general.Int(v)
		if !ok || n < 0 || n > 100 {
			s.log.Error("SetSetting: expected 0-100", "setting", name, "value", v)
			return false
		}
		return s.saveGeneral(name, n)
	case "aux_enabled", "streamer_mode":
		if _, ok := v.(bool); !ok {
			s.log.Error("SetSetting: expected bool", "setting", name, "value", v)
			return false
		}
		return s.saveGeneral(name, v)
	case "chatmix_channels":
		l, ok := v.([]any)
		if !ok {
			return false
		}
		for _, c := range l {
			if c != "game" && c != "media" && c != "aux" {
				s.log.Error("SetSetting chatmix_channels: expected game/media/aux", "value", v)
				return false
			}
		}
		if len(l) == 0 {
			l = []any{"game"}
		}
		return s.saveGeneral(name, l)
	}
	if fontKeys[name] {
		n, ok := general.Int(v)
		return ok && n >= 7 && n <= 30 && s.saveGeneral(name, n)
	}
	if general.Has(name) {
		c := general.FindConfig(name)
		if c == nil {
			s.log.Error("Unknown general setting configuration", "setting", name)
			return false
		}
		if !c.Valid(v) {
			s.log.Error("SetSetting: value rejected", "setting", name, "value", v, "type", c.Type)
			return false
		}
		if !s.saveGeneral(name, v) {
			return false
		}
		if name == "preferred_device" {
			s.log.Info("preferred_device set — re-acquiring the headset", "value", v)
			s.d.Reattach()
		}
		if name == "pipewire_quantum" {
			n, _ := general.Int(v)
			if out, err := exec.Command("pw-metadata", "-n", "settings", "0", "clock.force-quantum", strconv.Itoa(n)).CombinedOutput(); err != nil {
				s.log.Warn("pw-metadata clock.force-quantum failed", "value", n, "err", err, "out", string(out))
			}
		}
		return true
	}

	e := s.d.Engine()
	if e == nil {
		return false
	}
	st := e.Profile.Setting(name)
	if st == nil {
		return false
	}
	// isinstance(value, int): a bool is an int to Python, a float is not.
	var n int
	switch x := v.(type) {
	case bool:
		if x {
			n = 1
		}
	default:
		var ok bool
		if n, ok = general.Int(v); !ok {
			s.log.Error("Value type mismatch", "setting", name, "value", v)
			return false
		}
	}
	if err := e.SetSetting(name, n); err != nil {
		s.log.Error("SetSetting failed", "setting", name, "err", err)
		return false
	}
	if name == "pm_shutdown" {
		if vm, ok := st.Extra["values_mapping"].(*profile.OrderedMap); ok {
			label := fmt.Sprint(vm.M[strconv.Itoa(n)])
			if label == "never" {
				s.d.General.Set("headset_idle_off_minutes", 0)
			} else if m := minutesLabel.FindStringSubmatch(label); m != nil {
				mins, _ := strconv.Atoi(m[1])
				s.d.General.Set("headset_idle_off_minutes", mins)
			} else {
				s.log.Warn("SetSetting pm_shutdown: no minutes in label; headset_idle_off_minutes untouched", "value", n)
			}
		}
	}
	return true
}

// Serve exports the interfaces and claims name (BusName, or a test name).
// a may be nil (device-only mode: no Config interface).
func Serve(d *daemon.Daemon, a Audio, name string, log *slog.Logger, stop <-chan struct{}) (*dbus.Conn, error) {
	conn, err := dbus.ConnectSessionBus()
	if err != nil {
		return nil, err
	}
	st := statusObj{d, a}
	se := settingsObj{d, log}
	if err := conn.Export(st, statusPath, statusIface); err != nil {
		return nil, err
	}
	if err := conn.Export(se, settingsPath, settingsIface); err != nil {
		return nil, err
	}
	conn.Export(introspect.NewIntrospectable(&introspect.Node{
		Name: statusPath,
		Interfaces: []introspect.Interface{introspect.IntrospectData,
			{Name: statusIface, Methods: introspect.Methods(st),
				Signals: []introspect.Signal{
					{Name: "StatusChanged", Args: []introspect.Arg{{Name: "payload", Type: "s"}}},
					{Name: "HealthChanged", Args: []introspect.Arg{{Name: "payload", Type: "s"}}}}}},
	}), statusPath, "org.freedesktop.DBus.Introspectable")
	conn.Export(introspect.NewIntrospectable(&introspect.Node{
		Name:       settingsPath,
		Interfaces: []introspect.Interface{introspect.IntrospectData, {Name: settingsIface, Methods: introspect.Methods(se)}},
	}), settingsPath, "org.freedesktop.DBus.Introspectable")

	if a != nil {
		if err := exportAudio(conn, a, st, stop); err != nil {
			return nil, err
		}
	}
	reply, err := conn.RequestName(name, dbus.NameFlagDoNotQueue)
	if err != nil {
		return nil, err
	}
	if reply != dbus.RequestNameReplyPrimaryOwner {
		return nil, fmt.Errorf("bus name %s is already taken", name)
	}
	d.OnStatusJSON(func(payload string) {
		conn.Emit(statusPath, statusIface+".StatusChanged", payload)
	})
	return conn, nil
}
