package server

// The profile bar's backend: profile_manager.py (snapshot_current,
// apply_profile, Profile.save/delete/list_all, the active-profile marker).

import (
	"encoding/json"
	"fmt"
	"log/slog"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"time"

	"github.com/loteran/arctis-sound-manager/go/internal/general"
	"github.com/loteran/arctis-sound-manager/go/internal/pwconf"
	"github.com/loteran/arctis-sound-manager/go/internal/pyfmt"

	"gopkg.in/yaml.v3"
)

// hSnapshotVolumes is _snapshot_volumes.
func hSnapshotVolumes() pyfmt.Obj {
	sinks, err := hm.sinks()
	if err != nil {
		return pyfmt.Obj{{Key: "game", Value: 100}, {Key: "chat", Value: 100}, {Key: "media", Value: 100}}
	}
	out := pyfmt.Obj{}
	for _, s := range sinks {
		n := s.Name
		pct := hVolPct(s.Volume)
		switch {
		case strings.Contains(n, "Arctis_Game"):
			out.Set("game", pct)
		case strings.Contains(n, "Arctis_Chat"):
			out.Set("chat", pct)
		case strings.Contains(n, "Arctis_Media"):
			out.Set("media", pct)
		case (strings.HasPrefix(n, "alsa_output") || strings.HasPrefix(n, "bluez_output")) &&
			s.Props["device.vendor.id"] != hSteelSeriesVidID:
			if _, has := out.Get("output"); !has {
				out.Set("output", pct)
			}
		}
	}
	return out
}

// hYamlToPy turns a decoded YAML value into what pyfmt.Dumps writes like
// json.dumps of the ruamel/PyYAML value.
func hYamlToPy(v any) any {
	switch x := v.(type) {
	case []any:
		out := make([]any, len(x))
		for i, e := range x {
			out[i] = hYamlToPy(e)
		}
		return out
	case map[string]any:
		keys := make([]string, 0, len(x))
		for k := range x {
			keys = append(keys, k)
		}
		sort.Strings(keys)
		o := pyfmt.Obj{}
		for _, k := range keys {
			o.Set(k, hYamlToPy(x[k]))
		}
		return o
	}
	return v
}

// hSnapshotDAC is _snapshot_dac.
func hSnapshotDAC() pyfmt.Obj {
	b, err := os.ReadFile(general.Path())
	if err != nil {
		return pyfmt.Obj{}
	}
	var m map[string]any
	if yaml.Unmarshal(b, &m) != nil || m == nil {
		return pyfmt.Obj{}
	}
	out := pyfmt.Obj{}
	for _, k := range hDacKeys {
		if v, ok := m[k]; ok {
			out.Set(k, hYamlToPy(v))
		}
	}
	return out
}

// hSnapshotChannels is _snapshot_channels.
func hSnapshotChannels(log *slog.Logger) pyfmt.Obj {
	g := General(log)
	hidden := []any{}
	if l, ok := g.Get("hidden_channels").([]any); ok {
		hidden = append(hidden, l...)
	}
	aux, _ := g.Get("aux_enabled").(bool)
	outp, _ := g.Get("output_channel_visible").(bool)
	return pyfmt.Obj{{Key: "hidden", Value: hidden}, {Key: "aux", Value: aux}, {Key: "output", Value: outp}}
}

// hSnapshotCurrent is snapshot_current (name "").
func hSnapshotCurrent(log *slog.Logger) pyfmt.Obj {
	presets, macros := pyfmt.Obj{}, pyfmt.Obj{}
	for _, c := range hProfileChannels {
		presets.Set(c, hActivePresetName(c))
	}
	for _, c := range hProfileChannels {
		macros.Set(c, hLoadMacro(c))
	}
	return pyfmt.Obj{
		{Key: "name", Value: ""}, {Key: "presets", Value: presets}, {Key: "macros", Value: macros},
		{Key: "spatial_audio", Value: hLoadSpatialAudio()}, {Key: "volumes", Value: hSnapshotVolumes()},
		{Key: "eq_mode", Value: hCurrentEQMode()}, {Key: "dac", Value: hSnapshotDAC()},
		{Key: "custom_eq_bands", Value: hSnapshotCustomEQ()}, {Key: "output_devices", Value: hLoadChannelOutputs()},
		{Key: "channels", Value: hSnapshotChannels(log)},
	}
}

func hObjGet(o pyfmt.Obj, k string) pyfmt.Obj {
	v, _ := o.Get(k)
	r, _ := v.(pyfmt.Obj)
	return r
}

func hNumF(v any) (float64, bool) {
	switch x := v.(type) {
	case json.Number:
		f, err := x.Float64()
		return f, err == nil
	case int:
		return float64(x), true
	case float64:
		return x, true
	case bool:
		if x {
			return 1, true
		}
		return 0, true
	}
	return 0, false
}

// hSonarOn / sonarOff are sonar_toggle_widget._SONAR_ON / _SONAR_OFF.
var hSonarOn = [][2]string{
	{"[0x06, 0x3b, 0x01]", "[0x06, 0x3b, 0x00]"},
	{"[0x06, 0x8d, 0x00]", "[0x06, 0x8d, 0x01]"},
	{"[0x06, 0x49, 0x00]", "[0x06, 0x49, 0x01]"},
}

// hApplyYAML is sonar_toggle_widget._apply_yaml.
func hApplyYAML(mode string) bool {
	files, _ := filepath.Glob(homeCfg("devices", "*.yaml"))
	sort.Strings(files)
	for _, f := range files {
		b, err := os.ReadFile(f)
		if err != nil {
			return false
		}
		content := string(b)
		n := content
		for _, sw := range hSonarOn {
			old, nw := sw[0], sw[1]
			if mode != "sonar" {
				old, nw = nw, old
			}
			n = strings.ReplaceAll(n, old, nw)
		}
		if n != content {
			if os.WriteFile(f, []byte(n), 0o644) != nil {
				return false
			}
		}
	}
	return true
}

// hApplyProfile is apply_profile.
func hApplyProfile(log *slog.Logger, p pyfmt.Obj) {
	presets, macros := hObjGet(p, "presets"), hObjGet(p, "macros")
	for _, ch := range hProfileChannels {
		if v, ok := presets.Get(ch); ok {
			_ = hWriteText(homeCfg(".sonar_preset_"+ch), hPyStr(v))
		}
		if v, ok := macros.Get(ch); ok {
			_ = hWriteText(homeCfg("sonar_macro_"+ch+".json"), pyfmt.Dumps(v))
		}
	}
	sp, _ := p.Get("spatial_audio")
	_ = hWriteText(homeCfg("sonar_spatial_audio.json"), hDumpIndent(sp, true))
	hApplyVolumes(hObjGet(p, "volumes"))

	if bands, _ := p.Get("custom_eq_bands"); bands != nil {
		if l, ok := bands.([]any); ok && len(l) == 10 {
			text := pyfmt.Dumps(l)
			if os.WriteFile(homeCfg("eq_bands.json"), []byte(text), 0o644) == nil {
				go func() {
					if _, err := CallDaemon("Settings", "SendEqCommand", 5*time.Second, text); err != nil {
						log.Error("Error in send_eq_command", "err", err)
					}
				}()
			}
		}
	}
	if m, _ := p.Get("eq_mode"); pyfmt.Truthy(m) {
		mode := hPyStr(m)
		if hCurrentEQMode() != mode {
			hApplyYAML(mode)
			hm, _ := os.UserHomeDir()
			(&pwconf.Env{Home: hm, Log: log}).GenerateVirtualSinksConf(mode == "sonar")
			_ = os.WriteFile(homeCfg(".eq_mode"), []byte(mode), 0o644)
		}
	}
	dac := hObjGet(p, "dac")
	for _, k := range hDacKeys {
		if v, ok := dac.Get(k); ok {
			hChangeSetting(log, k, v)
		}
	}
	if od := hObjGet(p, "output_devices"); len(od) > 0 {
		hApplyOutputDevices(od)
	}
	if ch := hObjGet(p, "channels"); len(ch) > 0 {
		hApplyChannels(log, ch)
	}
	hSetActiveProfile(hProfileName(p))
}

// hApplyVolumes is _apply_volumes.
func hApplyVolumes(volumes pyfmt.Obj) {
	sinks, err := hm.sinks()
	if err != nil {
		return
	}
	for _, c := range [][2]string{{"game", hGameSinkName}, {"chat", hChatSinkName}, {"media", hMediaSinkName}} {
		v, ok := volumes.Get(c[0])
		if !ok {
			continue
		}
		f, ok := hNumF(v)
		if !ok {
			return
		}
		val := max(0, min(100, f)) / 100.0
		for _, s := range sinks {
			if s.Name == c[1] {
				_ = hm.setAll("sink", s, val)
			}
		}
	}
	if v, ok := volumes.Get("output"); ok {
		f, ok := hNumF(v)
		if !ok {
			return
		}
		val := max(0, min(100, f)) / 100.0
		for _, s := range sinks {
			if (strings.HasPrefix(s.Name, "alsa_output") || strings.HasPrefix(s.Name, "bluez_output")) &&
				s.Props["device.vendor.id"] != hSteelSeriesVidID {
				_ = hm.setAll("sink", s, val)
				break
			}
		}
	}
}

// hApplyOutputDevices is _apply_output_devices.
func hApplyOutputDevices(od pyfmt.Obj) {
	_ = hSaveChannelOutputs(od)
	sinks, err := hm.sinks()
	if err != nil {
		return
	}
	inputs, err := hm.t().PulseSinkInputs()
	if err != nil {
		return
	}
	virtual := map[string]string{"game": "Arctis_Game", "chat": "Arctis_Chat", "media": "Arctis_Media"}
	for _, kv := range od {
		frag, ok := virtual[kv.Key]
		if !ok {
			continue
		}
		name, _ := kv.Value.(string)
		var target *hHSink
		for i := range sinks {
			if sinks[i].Name == name {
				target = &sinks[i]
				break
			}
		}
		if target == nil {
			continue
		}
		for _, si := range inputs {
			if si.Props["application.name"] == "" {
				continue
			}
			for _, cs := range sinks {
				if cs.Index == si.Sink {
					if strings.Contains(cs.Name, frag) && si.Sink != target.Index {
						if hm.t().MoveSinkInput(si.Index, target.Index) != nil {
							return
						}
					}
					break
				}
			}
		}
	}
}

// hApplyChannels is _apply_channels.
func hApplyChannels(log *slog.Logger, ch pyfmt.Obj) {
	g := General(log)
	auxBefore, _ := g.Get("aux_enabled").(bool)
	if v, ok := ch.Get("hidden"); ok {
		l, _ := v.([]any)
		if l == nil {
			l = []any{}
		}
		_ = g.Set("hidden_channels", l)
	}
	if v, ok := ch.Get("output"); ok {
		_ = g.Set("output_channel_visible", pyfmt.Truthy(v))
	}
	if v, ok := ch.Get("aux"); ok {
		_ = g.Set("aux_enabled", pyfmt.Truthy(v))
		if pyfmt.Truthy(v) != auxBefore {
			hChangeSetting(log, "aux_enabled", pyfmt.Truthy(v))
		}
	}
}

func hFindProfile(name string) (pyfmt.Obj, bool) {
	for _, p := range hListProfiles() {
		if hProfileName(p) == name {
			return p, true
		}
	}
	return nil, false
}

func init() {
	// hm.profiles → {profiles: [names], active}.
	Handle("home.profiles", func(s *Server, _ json.RawMessage) (any, error) {
		names := []string{}
		for _, p := range hListProfiles() {
			names = append(names, hProfileName(p))
		}
		var active any
		if a := hActiveProfileName(); a != "" {
			active = a
		}
		return map[string]any{"profiles": names, "active": active}, nil
	})
	// hm.profile_apply {name}: apply_profile (MainApp._on_apply_profile;
	// the page then reloads the channel visibility and asks the Equalizer
	// page to re-apply its EQ from the files).
	Handle("home.profile_apply", func(s *Server, raw json.RawMessage) (any, error) {
		a, err := hDecode[struct {
			Name string `json:"name"`
		}](raw)
		if err != nil {
			return nil, err
		}
		p, ok := hFindProfile(a.Name)
		if !ok {
			return nil, fmt.Errorf("no profile %q", a.Name)
		}
		hApplyProfile(homeLog(s), p)
		s.Publish("settings", map[string]any{"name": "profile", "value": a.Name})
		return nil, nil
	})
	// hm.profile_delete {name}: Profile.delete.
	Handle("home.profile_delete", func(s *Server, raw json.RawMessage) (any, error) {
		a, err := hDecode[struct {
			Name string `json:"name"`
		}](raw)
		if err != nil {
			return nil, err
		}
		hDeleteProfile(a.Name)
		return nil, nil
	})
	// hm.profile_save {name, volumes, spatial, eq_mode, output_devices}:
	// SaveProfileDialog._on_save.
	Handle("home.profile_save", func(s *Server, raw json.RawMessage) (any, error) {
		a, err := hDecode[struct {
			Name          string `json:"name"`
			Volumes       bool   `json:"volumes"`
			Spatial       bool   `json:"spatial"`
			EQMode        bool   `json:"eq_mode"`
			OutputDevices bool   `json:"output_devices"`
		}](raw)
		if err != nil {
			return nil, err
		}
		name := pyfmt.Strip(a.Name)
		if name == "" {
			return nil, fmt.Errorf("empty name")
		}
		p := hSnapshotCurrent(homeLog(s))
		p.Set("name", name)
		if !a.Volumes {
			p.Set("volumes", pyfmt.Obj{})
		}
		if !a.Spatial {
			p.Set("spatial_audio", pyfmt.Obj{})
		}
		if !a.EQMode {
			p.Set("eq_mode", "")
		}
		if !a.OutputDevices {
			p.Set("output_devices", pyfmt.Obj{})
		}
		return nil, hSaveProfile(p)
	})
	// hm.profile_update: ProfileBar._on_update (snapshot into the active one).
	Handle("home.profile_update", func(s *Server, _ json.RawMessage) (any, error) {
		name := hActiveProfileName()
		if name == "" {
			return false, nil
		}
		p := hSnapshotCurrent(homeLog(s))
		p.Set("name", name)
		return true, hSaveProfile(p)
	})
}
