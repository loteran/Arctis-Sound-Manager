package server

import (
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestTelemetryFileParityWithPython(t *testing.T) {
	raw, err := os.ReadFile("testdata/settings/parity.json")
	if err != nil {
		t.Fatal(err)
	}
	var cases []struct {
		Data map[string]any `json:"data"`
		Text string         `json:"text"`
	}
	if err := json.Unmarshal(raw, &cases); err != nil {
		t.Fatal(err)
	}
	t.Setenv("HOME", t.TempDir())
	for i, c := range cases {
		for k, v := range c.Data {
			if f, ok := v.(float64); ok && f == float64(int(f)) {
				c.Data[k] = int(f)
			}
		}
		telemetrySave(c.Data)
		b, _ := os.ReadFile(filepath.Join(os.Getenv("HOME"), ".config", "arctis_manager", "telemetry.yaml"))
		if string(b) != c.Text {
			t.Errorf("case %d: %q want %q", i, b, c.Text)
		}
		got := telemetryConsent()
		if got != c.Data["consent"] {
			t.Errorf("case %d: consent %v", i, got)
		}
	}
}

func TestZenityFilters(t *testing.T) {
	got := zenityFilters("Theme Files (*.ini);;All files (*)")
	want := []string{"Theme Files | *.ini", "All files | *"}
	if len(got) != len(want) || got[0] != want[0] || got[1] != want[1] {
		t.Fatalf("got %q want %q", got, want)
	}
	if g := zenityFilters(""); len(g) != 0 {
		t.Fatalf("empty filter: %q", g)
	}
	if g := zenityFilters("*.ini"); len(g) != 1 || g[0] != "*.ini" {
		t.Fatalf("bare pattern: %q", g)
	}
}

// help_content.json is HELP_CONTENT; regenerate with
// testdata/help/gen_help_content.py when help_page.py changes.
func TestHelpContent(t *testing.T) {
	raw, err := os.ReadFile("../web/pages/help_content.json")
	if err != nil {
		t.Fatal(err)
	}
	var c map[string]struct {
		Title, Subtitle string
		Sections        []struct{ Heading, Body string }
	}
	if err := json.Unmarshal(raw, &c); err != nil {
		t.Fatal(err)
	}
	en, ok := c["en"]
	if !ok || en.Title == "" || len(en.Sections) == 0 {
		t.Fatalf("no English manual: %+v", en)
	}
	src := filepath.Join("..", "..", "..", "..", "src", "arctis_sound_manager", "gui", "help_page.py")
	py, err := os.ReadFile(src)
	if err != nil {
		t.Skip("help_page.py not found")
	}
	for _, s := range en.Sections {
		if !strings.Contains(string(py), `"heading": "`+s.Heading+`"`) {
			t.Errorf("section %q not in help_page.py: regenerate help_content.json", s.Heading)
		}
	}
}
