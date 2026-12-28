package tray

import (
	"encoding/json"
	"log/slog"
	"os"
	"os/exec"
	"path/filepath"
	"reflect"
	"runtime"
	"testing"

	"github.com/loteran/arctis-sound-manager/go/internal/gui/app/shared"
	"github.com/loteran/arctis-sound-manager/go/internal/pw"
	"github.com/loteran/arctis-sound-manager/go/internal/svc"
)

func repoRoot(t *testing.T) string {
	_, file, _, _ := runtime.Caller(0)
	root := filepath.Join(filepath.Dir(file), "..", "..", "..", "..")
	if _, err := os.Stat(filepath.Join(root, "src", "arctis_sound_manager")); err != nil {
		t.Skip("no Python sources next to the Go module")
	}
	return root
}

var fixtureSinks = []map[string]any{
	{"name": "alsa_output.pci-0000_00_1f.3.analog-stereo", "proplist": map[string]string{"node.description": "Built-in Audio Analog Stereo"}},
	{"name": "bluez_output.AA_BB_CC_DD_EE_FF.1", "proplist": map[string]string{"node.nick": "BT Headphones"}},
	{"name": "alsa_output.usb-SteelSeries_Arctis_Nova_7-00.analog-stereo", "proplist": map[string]string{"node.description": "Arctis Nova 7"}},
	{"name": "alsa_output.usb-Other_Vendor-00.analog-stereo", "proplist": map[string]string{"device.vendor.id": "0x1038", "node.description": "Hidden"}},
	{"name": "alsa_output.platform-hdmi.hdmi-stereo", "proplist": map[string]string{}},
	{"name": "Arctis_Game", "proplist": map[string]string{"node.description": "Arctis Game"}},
}

// writeFixture lays out the files menu_setup reads under home.
func writeFixture(t *testing.T, home, eqMode string) {
	cfg := filepath.Join(home, ".config", "arctis_manager")
	w := func(rel, content string) {
		p := filepath.Join(cfg, rel)
		if err := os.MkdirAll(filepath.Dir(p), 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(p, []byte(content), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	w("profiles/a_gaming.json", `{"name": "Gaming & Fun", "presets": {}, "macros": {}, "spatial_audio": {}, "volumes": {}}`)
	w("profiles/b_music.json", `{"name": "Music_Mode", "presets": {}, "macros": {}, "spatial_audio": {}, "volumes": {}}`)
	w("profiles/c_broken.json", `{not json`)
	w("profiles/d_partial.json", `{"name": "Partial"}`)
	w("profiles/e_extra.json", `{"name": "Extra", "presets": {}, "macros": {}, "spatial_audio": {}, "volumes": {}, "bogus": 1}`)
	w("profiles/f_full.json", `{"name": "Full", "presets": {}, "macros": {}, "spatial_audio": {}, "volumes": {}, "eq_mode": "sonar", "dac": {}, "custom_eq_bands": [], "output_devices": {}, "channels": {}}`)
	w(".active_profile", "Music_Mode\n")
	w(".eq_mode", eqMode)
	w("eq_presets.json", `{"Flat": [0,0,0,0,0,0,0,0,0,0], "Bass Boost": [6,4,2,0,0,0,0,0,0,0], "Vocal": [0,0,0,2,4,4,2,0,0,0]}`)
	w(".sonar_favorites_game.json", `["Halo [Game]", "", "Doom"]`)
	w(".sonar_favorites_chat.json", `["Clear Voice"]`)
	w(".sonar_preset_game", "Doom\n")
	w("channel_output_devices.json", `{"chat": "bluez_output.AA_BB_CC_DD_EE_FF.1"}`)
	w("settings/general_settings.yaml", "aux_enabled: true\nsystray_show_battery: true\n")
	b, _ := json.Marshal(fixtureSinks)
	if err := os.WriteFile(filepath.Join(home, "sinks.json"), b, 0o644); err != nil {
		t.Fatal(err)
	}
}

// dumpItems is menu_dump.py's shape.
func dumpItems(items []*Item) []map[string]any {
	out := []map[string]any{}
	for _, it := range items {
		if it.Separator {
			out = append(out, map[string]any{"sep": true})
			continue
		}
		e := map[string]any{"label": it.Label, "enabled": !it.Disabled}
		if it.Checkable {
			e["checked"] = it.Checked
		}
		if it.Submenu {
			e["children"] = dumpItems(it.Children)
		}
		out = append(out, e)
	}
	return out
}

func goSinks() []pw.Sink {
	var s []pw.Sink
	for _, m := range fixtureSinks {
		s = append(s, pw.Sink{Name: m["name"].(string), Props: m["proplist"].(map[string]string)})
	}
	return s
}

// TestMenuParity builds the menu from one fixture with the Python tray's
// menu_setup (testdata/menu_dump.py, Qt offscreen, PulseAudio and the
// service manager faked) and with BuildMenu, and compares them item by
// item: labels, separators, submenus, enabled state.
func TestMenuParity(t *testing.T) {
	root := repoRoot(t)
	py, err := exec.LookPath("python3")
	if err != nil {
		t.Skip("no python3")
	}
	if exec.Command(py, "-c", "import PySide6.QtWidgets").Run() != nil {
		t.Skip("no PySide6")
	}
	t.Setenv("ASM_LANG_DIR", filepath.Join(root, "src", "arctis_sound_manager", "lang"))
	statuses := map[string]string{
		"empty": `{}`,
		"on":    `{"headset": {"headset_power_status": {"value": "online", "type": "label"}, "headset_battery_charge": {"value": 80, "type": "percentage"}}}`,
		"two":   `{"headset": {"headset_power_status": {"value": "offline"}}, "gamedac": {"x": {"value": 1}}, "base": {"headset_power_status": {"value": "cable_charging"}}}`,
	}
	for _, mode := range []string{"sonar", "custom"} {
		for _, mgr := range []string{"1", "0"} {
			for sname, status := range statuses {
				t.Run(mode+"_mgr"+mgr+"_"+sname, func(t *testing.T) {
					home := t.TempDir()
					writeFixture(t, home, mode)
					cmd := exec.Command(py, filepath.Join(root, "go", "internal", "gui", "tray", "testdata", "menu_dump.py"), mgr, status)
					cmd.Env = append(os.Environ(), "HOME="+home, "XDG_CONFIG_HOME="+filepath.Join(home, ".config"),
						"QT_QPA_PLATFORM=offscreen", "PYTHONPATH="+filepath.Join(root, "src"), "LANG=en_US.UTF-8")
					out, err := cmd.Output()
					if err != nil {
						if ee, ok := err.(*exec.ExitError); ok {
							t.Fatalf("menu_dump.py: %v\n%s", err, ee.Stderr)
						}
						t.Fatal(err)
					}
					var want any
					if err := json.Unmarshal(out, &want); err != nil {
						t.Fatalf("%v\n%s", err, out)
					}

					t.Setenv("HOME", home)
					t.Setenv("XDG_CONFIG_HOME", filepath.Join(home, ".config"))
					c := svc.New(slog.Default())
					c.LookPath = func(n string) string {
						if mgr == "1" && n == "systemctl" {
							return "/usr/bin/systemctl"
						}
						return ""
					}
					c.DetectInit = func() string {
						if mgr == "1" {
							return "systemd"
						}
						return "unknown"
					}
					tr := &Tray{cfg: Config{Svc: c, I18n: shared.LoadI18n("en", slog.Default())}, log: slog.Default(),
						last: ParseStatus(status)}
					old := SinkLister
					SinkLister = func(*pw.Tools) ([]pw.Sink, error) { return goSinks(), nil }
					defer func() { SinkLister = old }()
					gotB, _ := json.Marshal(dumpItems(tr.BuildMenu()))
					var got any
					_ = json.Unmarshal(gotB, &got)
					if !reflect.DeepEqual(got, want) {
						g, _ := json.MarshalIndent(got, "", " ")
						t.Fatalf("menu differs.\nGo:\n%s\nPython:\n%s", g, out)
					}
				})
			}
		}
	}
}
