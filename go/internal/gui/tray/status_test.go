package tray

import (
	"encoding/json"
	"log/slog"
	"os"
	"os/exec"
	"path/filepath"
	"reflect"
	"strings"
	"testing"

	"github.com/loteran/arctis-sound-manager/go/internal/gui/app/shared"
)

var statusCases = []string{
	`{}`,
	`{"headset": {"headset_battery_charge": {"value": 80, "type": "percentage"}}}`,
	`{"headset": {"headset_battery_charge": {"value": 80, "type": "percentage"}, "headset_power_status": {"value": "online"}}}`,
	`{"headset": {"headset_battery_charge": {"value": 0, "type": "percentage"}, "headset_power_status": {"value": "standby"}}}`,
	`{"headset": {"headset_battery_charge": {"value": 55, "type": "percentage"}, "headset_power_status": {"value": "offline"}}}`,
	`{"headset": {"headset_battery_charge": {"value": 55, "type": "percentage"}, "headset_power_status": {"value": "cable_charging"}}}`,
	`{"headset": {"headset_battery_charge": {"value": "70", "type": "percentage"}}}`,
	`{"headset": {"headset_battery_charge": {"value": 7.9, "type": "percentage"}}}`,
	`{"headset": {"headset_battery_charge": {"value": "full", "type": "percentage"}}}`,
	`{"headset": {"headset_battery_charge": {"value": 3, "type": "level"}}, "x": {"headset_battery_charge": {"value": 33, "type": "percentage"}}}`,
	`{"headset": {"headset_battery_charge": {"value": 90, "type": "percentage"}, "left_bud_battery": {"value": 95, "type": "percentage"}, "right_bud_battery": {"value": "charging"}}, "charging_case": {"case_battery_charge": {"value": 42}}}`,
	`{"charging_case": {"case_battery_charge": {"value": 42}}}`,
}

// TestStatusParity: _extract_battery_percent and _tooltip_text against the
// Python tray (testdata/status_dump.py).
func TestStatusParity(t *testing.T) {
	root := repoRoot(t)
	py, err := exec.LookPath("python3")
	if err != nil || exec.Command(py, "-c", "import PySide6.QtWidgets").Run() != nil {
		t.Skip("no python3 / PySide6")
	}
	t.Setenv("ASM_LANG_DIR", filepath.Join(root, "src", "arctis_sound_manager", "lang"))
	home := t.TempDir()
	cmd := exec.Command(py, filepath.Join(root, "go", "internal", "gui", "tray", "testdata", "status_dump.py"))
	cmd.Env = append(os.Environ(), "HOME="+home, "XDG_CONFIG_HOME="+filepath.Join(home, ".config"),
		"QT_QPA_PLATFORM=offscreen", "PYTHONPATH="+filepath.Join(root, "src"))
	cmd.Stdin = strings.NewReader("[" + strings.Join(statusCases, ",") + "]")
	out, err := cmd.Output()
	if err != nil {
		t.Fatalf("status_dump.py: %v", err)
	}
	var want [][]any
	if err := json.Unmarshal(out, &want); err != nil {
		t.Fatalf("%v: %s", err, out)
	}
	t.Setenv("HOME", home)
	i18n := shared.LoadI18n("en", slog.Default())
	for i, c := range statusCases {
		st := ParseStatus(c)
		pct := ExtractBatteryPercent(st)
		var gotPct any
		if pct != nil {
			gotPct = float64(*pct)
		}
		got := []any{gotPct, TooltipText(st, pct, true, i18n.T), TooltipText(st, nil, false, i18n.T)}
		if !reflect.DeepEqual(got, want[i]) {
			t.Errorf("%s:\n go %q\n py %q", c, got, want[i])
		}
	}
}
