package shared

import (
	"os"
	"path/filepath"

	"gopkg.in/yaml.v3"
)

// SettingsFolder is constants.SETTINGS_FOLDER.
func SettingsFolder() string {
	return filepath.Join(xdgConfig(), "arctis_manager", "settings")
}

// GeneralSettingsFile is SETTINGS_FOLDER / 'general_settings.yaml'.
func GeneralSettingsFile() string {
	return filepath.Join(SettingsFolder(), "general_settings.yaml")
}

// ReadGeneral is _read_general_settings_file: the raw YAML mapping the
// daemon writes, {} when missing or unreadable. The tray reads it directly
// (it is a different process from the daemon), as the Python one does.
func ReadGeneral() map[string]any {
	b, err := os.ReadFile(GeneralSettingsFile())
	if err != nil {
		return map[string]any{}
	}
	var m map[string]any
	if yaml.Unmarshal(b, &m) != nil || m == nil {
		return map[string]any{}
	}
	return m
}

// Truthy is Python's bool(x) for YAML scalars.
func Truthy(v any) bool {
	switch x := v.(type) {
	case nil:
		return false
	case bool:
		return x
	case int:
		return x != 0
	case int64:
		return x != 0
	case float64:
		return x != 0
	case string:
		return x != ""
	case []any:
		return len(x) > 0
	case map[string]any:
		return len(x) > 0
	}
	return true
}

// Bool is bool(data.get(key, def)).
func Bool(m map[string]any, key string, def bool) bool {
	v, ok := m[key]
	if !ok {
		return def
	}
	return Truthy(v)
}

// Int is int(data.get(key, def)); ok=false when int() would raise.
func Int(m map[string]any, key string, def int) (int, bool) {
	v, ok := m[key]
	if !ok {
		return def, true
	}
	switch x := v.(type) {
	case int:
		return x, true
	case bool:
		if x {
			return 1, true
		}
		return 0, true
	case float64:
		return int(x), true
	}
	return 0, false
}

// Home is Path.home(); ConfigHome is ~/.config/arctis_manager under it
// (tray_eq_presets._CFG, profile_manager._CFG: home-based, not XDG).
func Home() string { h, _ := os.UserHomeDir(); return h }

// CfgDir is Path.home() / ".config" / "arctis_manager".
func CfgDir() string { return filepath.Join(Home(), ".config", "arctis_manager") }
