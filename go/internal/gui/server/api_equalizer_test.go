package server

import (
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/loteran/arctis-sound-manager/go/internal/pwconf"
)

// testdata/equalizer/parity.json is recorded by gen_parity.py from the
// Python modules (sonar_page, preset_share, sonar_pw_diff).
type eqParity struct {
	Parse []struct {
		In  json.RawMessage `json:"in"`
		Out []eqBand        `json:"out"`
	} `json:"parse"`
	SaveCustom struct {
		File string `json:"file"`
		Text string `json:"text"`
	} `json:"save_custom"`
	Share struct {
		Link    string `json:"link"`
		Decoded struct {
			Name   string          `json:"name"`
			Device string          `json:"virtualAudioDevice"`
			Data   json.RawMessage `json:"data"`
		} `json:"decoded"`
		Sanitize map[string]string `json:"sanitize"`
		Tag      map[string]string `json:"tag"`
	} `json:"share"`
	Diff []struct {
		Old    string                        `json:"old"`
		New    string                        `json:"new"`
		Ladspa bool                          `json:"ladspa"`
		Out    map[string]map[string]float64 `json:"out"`
	} `json:"diff"`
	Files map[string]string `json:"files"`
}

func loadEqParity(t *testing.T) eqParity {
	t.Helper()
	raw, err := os.ReadFile(filepath.Join("testdata", "equalizer", "parity.json"))
	if err != nil {
		t.Fatal(err)
	}
	var p eqParity
	if err := json.Unmarshal(raw, &p); err != nil {
		t.Fatal(err)
	}
	return p
}

func eqTempHome(t *testing.T) string {
	t.Helper()
	h := t.TempDir()
	t.Setenv("HOME", h)
	t.Setenv("XDG_CONFIG_HOME", filepath.Join(h, ".config"))
	return h
}

func TestEqParsePresetDataParity(t *testing.T) {
	for i, c := range loadEqParity(t).Parse {
		v, err := pwconf.JSONLoads(string(c.In))
		if err != nil {
			t.Fatal(err)
		}
		got := eqParsePresetData(v)
		if len(got) != len(c.Out) {
			t.Fatalf("case %d: %d bands, want %d (%+v)", i, len(got), len(c.Out), got)
		}
		for j := range got {
			if got[j] != c.Out[j] {
				t.Errorf("case %d band %d: %+v, want %+v", i, j, got[j], c.Out[j])
			}
		}
	}
}

func TestEqSaveCustomPresetParity(t *testing.T) {
	p := loadEqParity(t)
	eqTempHome(t)
	bands := []eqBand{
		{Freq: 100.123456, Gain: 3.333333, Q: 0.70711111, Type: "peakingEQ", Enabled: true},
		{Freq: 12000.0, Gain: -4.5, Q: 1.0, Type: "highShelving", Enabled: false},
	}
	macros := pwconf.NewObject().Set("basses", 1.234).Set("voix", 0.0).Set("aigus", -2.0)
	settings, _ := pwconf.JSONLoads(`{"boost": {"enabled": true, "db": 3.0}}`)
	path, err := eqSaveCustomPreset("chat", "My/Préset", bands, macros, settings.(*pwconf.Object))
	if err != nil {
		t.Fatal(err)
	}
	if filepath.Base(path) != p.SaveCustom.File {
		t.Errorf("file %q, want %q", filepath.Base(path), p.SaveCustom.File)
	}
	got, _ := os.ReadFile(path)
	if string(got) != p.SaveCustom.Text {
		t.Errorf("preset file:\n%s\nwant:\n%s", got, p.SaveCustom.Text)
	}
}

func TestEqShareParity(t *testing.T) {
	p := loadEqParity(t)
	data, err := pwconf.JSONLoads(`{"parametricEQ": {"filter1": {"enabled": true, "qFactor": 0.707, "frequency": 100.0, "gain": 3.5, "type": "peakingEQ"}}, "name": "Ünïcode"}`)
	if err != nil {
		t.Fatal(err)
	}
	if got := buildASMLink("Mé Preset", "output", data); got != p.Share.Link {
		t.Errorf("link\n%s\nwant\n%s", got, p.Share.Link)
	}
	info, err := decodeASMLink(p.Share.Link)
	if err != nil {
		t.Fatal(err)
	}
	if info.name != p.Share.Decoded.Name || info.device != p.Share.Decoded.Device {
		t.Errorf("decoded %q/%q", info.name, info.device)
	}
	for in, want := range p.Share.Sanitize {
		if got := sanitizeFilename(in); got != want {
			t.Errorf("sanitize(%q) = %q, want %q", in, got, want)
		}
	}
	for in, want := range p.Share.Tag {
		if got := virtualDeviceToTag(in); got != want {
			t.Errorf("tag(%q) = %q, want %q", in, got, want)
		}
	}
	if _, err := decodeASMLink("arctis-asm://import?data=e30"); err == nil {
		t.Error("payload without name accepted")
	}
}

func TestEqDiffFilterConfParity(t *testing.T) {
	for i, c := range loadEqParity(t).Diff {
		got, ok, err := diffFilterConf(c.Old, c.New, c.Ladspa)
		if err != nil {
			t.Fatalf("case %d: %v", i, err)
		}
		if c.Out == nil {
			if ok {
				t.Errorf("case %d: got %+v, want None", i, got)
			}
			continue
		}
		if !ok {
			t.Errorf("case %d: got None, want %v", i, c.Out)
			continue
		}
		m := map[string]map[string]float64{}
		for _, n := range got {
			m[n.Node] = map[string]float64{}
			for _, f := range n.Fields {
				m[n.Node][f.Key] = f.Value
			}
		}
		a, _ := json.Marshal(m)
		b, _ := json.Marshal(c.Out)
		if string(a) != string(b) {
			t.Errorf("case %d: %s, want %s", i, a, b)
		}
	}
}

func eqCall(t *testing.T, name string, args any) any {
	t.Helper()
	h, ok := handlers[name]
	if !ok {
		t.Fatalf("no handler %s", name)
	}
	raw, _ := json.Marshal(args)
	v, err := h(nil, raw)
	if err != nil {
		t.Fatalf("%s: %v", name, err)
	}
	return v
}

func TestEqStateFilesParity(t *testing.T) {
	p := loadEqParity(t)
	home := eqTempHome(t)
	eqCall(t, "equalizer.sonar.favorites", map[string]any{"channel": "game", "favs": []string{"Flat", "Ünï"}})
	eqCall(t, "equalizer.sonar.macro", map[string]any{"channel": "game", "basses": 1.5, "voix": 0, "aigus": -12})
	for name, want := range p.Files {
		got, err := os.ReadFile(filepath.Join(home, ".config", "arctis_manager", name))
		if err != nil {
			t.Fatal(err)
		}
		if string(got) != want {
			t.Errorf("%s: %s, want %s", name, got, want)
		}
	}
}

func TestEqCustomPresetsFile(t *testing.T) {
	home := eqTempHome(t)
	_ = os.MkdirAll(filepath.Join(home, ".config", "arctis_manager"), 0o755)
	eqCall(t, "equalizer.custom.save", map[string]any{"name": "Bass", "bands": []int{20, 24, 18, 20, 20, 20, 20, 20, 20, 40}})
	eqCall(t, "equalizer.custom.save", map[string]any{"name": "Two", "bands": []int{0, 1, 2, 3, 4, 5, 6, 7, 8, 9}})
	eqCall(t, "equalizer.custom.delete", map[string]any{"name": "Bass"})
	got, _ := os.ReadFile(filepath.Join(home, ".config", "arctis_manager", "eq_presets.json"))
	want := "{\n  \"Two\": [\n    0,\n    1,\n    2,\n    3,\n    4,\n    5,\n    6,\n    7,\n    8,\n    9\n  ]\n}"
	if string(got) != want {
		t.Errorf("eq_presets.json:\n%s", got)
	}
}

func TestEqImportFileAndSave(t *testing.T) {
	home := eqTempHome(t)
	text := `{"parametricEQ": {"filter1": {"enabled": true, "qFactor": 1, "frequency": 90, "gain": 4, "type": "peakingEQ"}}}`
	for i := 0; i < 2; i++ {
		r := eqCall(t, "equalizer.import.file", map[string]any{"channel": "chat", "filename": "Café.json", "text": text}).(map[string]any)
		want := "Café"
		if i == 1 {
			want = "Café (2)"
		}
		if r["ok"] != true || r["name"] != want || r["tag"] != "[Chat]" {
			t.Fatalf("import %d: %v", i, r)
		}
	}
	got, _ := os.ReadFile(filepath.Join(home, ".config", "arctis_manager", "sonar_presets_community", "Café (2) [Chat].json"))
	if !strings.HasPrefix(string(got), "{\n  \"parametricEQ\": {\n    \"filter1\": {\n      \"enabled\": true,\n      \"qFactor\": 1,") {
		t.Errorf("imported file: %s", got)
	}
	// The imported preset is listed for the channel and exports back.
	ex := eqCall(t, "equalizer.sonar.export", map[string]any{"channel": "chat", "name": "Café"}).(map[string]any)
	if ex["ok"] != true || !strings.HasPrefix(ex["link"].(string), "arctis-asm://import?data=") {
		t.Fatalf("export: %v", ex)
	}
	info, err := decodeASMLink(ex["link"].(string))
	if err != nil || info.device != "chat" || info.name != "Café" {
		t.Fatalf("export link decodes to %+v, %v", info, err)
	}
	if !strings.Contains(ex["share_url"].(string), "submit=1&data=arctis-asm%3A%2F%2Fimport%3Fdata%3D") {
		t.Errorf("share url %v", ex["share_url"])
	}
}

func TestEqOutputMemory(t *testing.T) {
	home := eqTempHome(t)
	m := loadOutputMemory()
	for _, id := range []string{"a", "b", "a", "c"} {
		m.remember(id)
	}
	m.save()
	got, _ := os.ReadFile(filepath.Join(home, ".config", "arctis_manager", "output_preference.json"))
	if string(got) != "{\n  \"order\": [\n    \"c\",\n    \"a\",\n    \"b\"\n  ]\n}" {
		t.Errorf("output_preference.json: %s", got)
	}
	m = loadOutputMemory()
	if r := m.resolve([]string{"x", "b"}, "x"); r != "b" {
		t.Errorf("resolve = %q", r)
	}
	if r := m.resolve([]string{"y", "x"}, "x"); r != "x" {
		t.Errorf("fallback = %q", r)
	}
	if !m.isFallback("b") || m.isFallback("c") {
		t.Error("isFallback")
	}
}
