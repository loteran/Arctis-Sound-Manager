package tray

import (
	"encoding/json"
	"os"
	"path/filepath"
	"sort"
	"strings"

	"github.com/loteran/arctis-sound-manager/go/internal/gui/app/shared"
)

// tray_eq_presets.py: EQ preset helpers for the tray menu.

const maxPresets = 15

// SonarChannels is SONAR_CHANNELS (key, label).
var SonarChannels = [][2]string{
	{"game", "Game"}, {"media", "Media"}, {"chat", "Chat"}, {"micro", "Micro"}, {"output", "Output"},
}

// CurrentEQMode is current_eq_mode: "sonar" or "custom" (the file's text).
func CurrentEQMode() string {
	b, err := os.ReadFile(filepath.Join(shared.CfgDir(), ".eq_mode"))
	if err != nil {
		return "custom"
	}
	return strings.TrimSpace(string(b))
}

// orderedKeys returns a JSON object's keys in file order.
func orderedKeys(b []byte) ([]string, map[string]json.RawMessage, bool) {
	var m map[string]json.RawMessage
	if json.Unmarshal(b, &m) != nil || m == nil {
		return nil, nil, false
	}
	d := json.NewDecoder(strings.NewReader(string(b)))
	if t, err := d.Token(); err != nil || t != json.Delim('{') {
		return nil, nil, false
	}
	var keys []string
	seen := map[string]bool{}
	for d.More() {
		t, err := d.Token()
		if err != nil {
			return nil, nil, false
		}
		k, _ := t.(string)
		if !seen[k] {
			keys = append(keys, k)
			seen[k] = true
		}
		var skip json.RawMessage
		if d.Decode(&skip) != nil {
			return nil, nil, false
		}
	}
	return keys, m, true
}

func customPresetsFile() string { return filepath.Join(shared.CfgDir(), "eq_presets.json") }

// ListCustomPresets is list_custom_presets.
func ListCustomPresets() []string {
	b, err := os.ReadFile(customPresetsFile())
	if err != nil {
		return nil
	}
	keys, _, ok := orderedKeys(b)
	if !ok {
		return nil
	}
	if len(keys) > maxPresets {
		keys = keys[:maxPresets]
	}
	return keys
}

// ListSonarChannelPresets is list_sonar_channel_presets(channel) (capped at 15).
func ListSonarChannelPresets(channel string) []string {
	b, err := os.ReadFile(filepath.Join(shared.CfgDir(), ".sonar_favorites_"+channel+".json"))
	if err != nil {
		return nil
	}
	var names []any
	if json.Unmarshal(b, &names) != nil {
		return nil
	}
	out := []string{}
	for _, n := range names {
		s, ok := n.(string)
		if !ok {
			// Python keeps any truthy entry; only strings make a label.
			continue
		}
		if s != "" {
			out = append(out, s)
		}
	}
	if len(out) > maxPresets {
		out = out[:maxPresets]
	}
	return out
}

// SonarActivePreset is get_sonar_active_preset.
func SonarActivePreset(channel string) string {
	b, err := os.ReadFile(filepath.Join(shared.CfgDir(), ".sonar_preset_"+channel))
	if err != nil {
		return ""
	}
	return strings.TrimSpace(string(b))
}

// CustomPresetJSON is json.dumps(list(bands)) for apply_custom_preset
// ("", false when the preset is missing or the file unreadable).
func CustomPresetJSON(name string) (string, bool) {
	b, err := os.ReadFile(customPresetsFile())
	if err != nil {
		return "", false
	}
	var m map[string]json.RawMessage
	if json.Unmarshal(b, &m) != nil {
		return "", false
	}
	raw, ok := m[name]
	if !ok || string(raw) == "null" {
		return "", false
	}
	var list []json.RawMessage
	if json.Unmarshal(raw, &list) != nil {
		return "", false
	}
	compact, _ := json.Marshal(list)
	return pyDumps(compact), true
}

// Profile is the part of profile_manager.Profile the tray shows.
type Profile struct {
	Name string `json:"name"`
	File string `json:"-"`
}

var profileFields = map[string]bool{"name": true, "presets": true, "macros": true, "spatial_audio": true,
	"volumes": true, "eq_mode": true, "dac": true, "custom_eq_bands": true, "output_devices": true, "channels": true}

// ListProfiles is Profile.list_all(): ~/.config/arctis_manager/profiles/*.json,
// sorted by path; a file Profile(**data) would refuse (not an object, a
// missing required field, an unknown one) is skipped as corrupt.
func ListProfiles() []Profile {
	files, _ := filepath.Glob(filepath.Join(shared.CfgDir(), "profiles", "*.json"))
	sort.Strings(files)
	out := []Profile{}
	for _, f := range files {
		b, err := os.ReadFile(f)
		if err != nil {
			continue
		}
		var data map[string]any
		if json.Unmarshal(b, &data) != nil || data == nil {
			continue
		}
		ok := true
		for k := range data {
			if !profileFields[k] {
				ok = false
			}
		}
		for _, k := range []string{"name", "presets", "macros", "spatial_audio", "volumes"} {
			if _, has := data[k]; !has {
				ok = false
			}
		}
		if !ok {
			continue
		}
		out = append(out, Profile{Name: strOf(data["name"]), File: f})
	}
	return out
}

// ActiveProfileName is active_profile_name() ("" for None).
func ActiveProfileName() string {
	b, err := os.ReadFile(filepath.Join(shared.CfgDir(), ".active_profile"))
	if err != nil {
		return ""
	}
	return strings.TrimSpace(string(b))
}

// ChannelOutputsFile is channel_output_devices.json.
func ChannelOutputsFile() string {
	return filepath.Join(shared.CfgDir(), "channel_output_devices.json")
}

// LoadChannelOutputs reads it ({} on any error).
func LoadChannelOutputs() map[string]any {
	m := map[string]any{}
	if b, err := os.ReadFile(ChannelOutputsFile()); err == nil {
		if json.Unmarshal(b, &m) != nil || m == nil {
			m = map[string]any{}
		}
	}
	return m
}

// SetChannelOutput is _on_tray_channel_output's write: sink "" removes the entry.
func SetChannelOutput(channel, sink string) error {
	m := LoadChannelOutputs()
	if sink != "" {
		m[channel] = sink
	} else {
		delete(m, channel)
	}
	if err := os.MkdirAll(filepath.Dir(ChannelOutputsFile()), 0o755); err != nil {
		return err
	}
	b, err := json.Marshal(m)
	if err != nil {
		return err
	}
	// json.dumps' separators: ", " and ": ".
	tmp := strings.TrimSuffix(ChannelOutputsFile(), ".json") + ".tmp"
	if err := os.WriteFile(tmp, []byte(pyDumps(b)), 0o644); err != nil {
		return err
	}
	return os.Rename(tmp, ChannelOutputsFile())
}

// pyDumps re-spaces compact JSON the way json.dumps writes it (ensure_ascii aside).
func pyDumps(compact []byte) string {
	var sb strings.Builder
	inStr, esc := false, false
	for _, c := range string(compact) {
		if inStr {
			sb.WriteRune(c)
			if esc {
				esc = false
			} else if c == '\\' {
				esc = true
			} else if c == '"' {
				inStr = false
			}
			continue
		}
		switch c {
		case '"':
			inStr = true
			sb.WriteRune(c)
		case ',':
			sb.WriteString(", ")
		case ':':
			sb.WriteString(": ")
		default:
			sb.WriteRune(c)
		}
	}
	return sb.String()
}
