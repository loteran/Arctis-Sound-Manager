package server

// DAC page (dac_page.py): the weather lookup. Every other control writes
// through SetSetting like the rest of the GUI.

import (
	"encoding/json"
	"time"
)

func init() {
	// dac.weather {enabled, location, units} → SetWeatherSettings' JSON
	// result, or {ok: false, error} when the call fails
	// (DbusWrapper.set_weather_settings).
	Handle("dac.weather", func(s *Server, raw json.RawMessage) (any, error) {
		var a struct {
			Enabled  bool   `json:"enabled"`
			Location string `json:"location"`
			Units    string `json:"units"`
		}
		if err := json.Unmarshal(raw, &a); err != nil {
			return nil, err
		}
		// Geocoding goes over the network; dbus-next waited without a limit.
		v, err := CallDaemon("Settings", "SetWeatherSettings", 120*time.Second, a.Enabled, a.Location, a.Units)
		if err != nil {
			return map[string]any{"ok": false, "error": err.Error()}, nil
		}
		str, _ := v.(string)
		if str == "" {
			return map[string]any{"ok": false}, nil
		}
		var out any
		if err := json.Unmarshal([]byte(str), &out); err != nil {
			return map[string]any{"ok": false, "error": err.Error()}, nil
		}
		return out, nil
	})
}
