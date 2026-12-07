package osd

import (
	"encoding/json"
	"image"
	"image/png"
	"os"
	"os/exec"
	"path/filepath"
	"reflect"
	"runtime"
	"strings"
	"testing"
)

func repoRoot(t *testing.T) string {
	_, file, _, _ := runtime.Caller(0)
	root := filepath.Join(filepath.Dir(file), "..", "..", "..", "..")
	if _, err := os.Stat(filepath.Join(root, "src", "arctis_sound_manager")); err != nil {
		t.Skip("no Python sources next to the Go module")
	}
	return root
}

// steelseries is the default palette (theme.THEMES["steelseries"]).
var steelseries = map[string]string{"BG_MAIN": "#16191E", "BG_SIDEBAR": "#1B1E22", "BG_CARD": "#1C2026", "BG_BUTTON": "#2D363E",
	"BG_BUTTON_HOVER": "#3A4550", "BG_SIDEBAR_ACTIVE": "#262B30", "ACCENT": "#FB4A00", "ACCENT2": "#FB4A00",
	"TEXT_PRIMARY": "#C8C8C8", "TEXT_SECONDARY": "#8D96AA", "BORDER": "#2A3038", "COLOR_GAME": "#04C5A8",
	"COLOR_CHAT": "#2791CE", "COLOR_AUX": "#FB4A00", "COLOR_HDMI": "#9B59B6", "COLOR_AUX2": "#E4B53C",
	"TOGGLE_ON": "#FB4A00", "TOGGLE_OFF": "#2D363E", "COLOR_MASTER": "#9E9E9E", "COLOR_MIC": "#E05A8A"}

var enUI = map[string]string{"game": "Game", "media": "Media", "aux": "Aux", "chat": "Chat", "dac_wheel": "DAC wheel"}

func trEN(_, k string) string {
	if v, ok := enUI[k]; ok {
		return v
	}
	return k
}

func ip(n int) *int { return &n }

type render struct {
	Kind     string
	Value    int
	Channels []string
}

// TestOSDParity runs testdata/osd_dump.py (the Python ChatMix OSD, Qt
// offscreen) and compares: bar positions, volume→mix, the DAC wheel
// reading, the styles, the window size, and the pixels (card, bar and cap
// placement; labels come from another text stack, hence a tolerance).
func TestOSDParity(t *testing.T) {
	root := repoRoot(t)
	py, err := exec.LookPath("python3")
	if err != nil || exec.Command(py, "-c", "import PySide6.QtWidgets").Run() != nil {
		t.Skip("no python3 / PySide6")
	}
	type lv = map[string]*int
	positions := []struct {
		Levels   lv
		Channels []string
	}{
		{lv{"game": ip(100), "chat": ip(100)}, []string{"game"}},
		{lv{"game": ip(100), "chat": ip(31)}, []string{"game"}},
		{lv{"game": ip(45), "chat": ip(100)}, []string{"game"}},
		{lv{"game": ip(100), "media": ip(50), "chat": ip(100)}, []string{"game", "media"}},
		{lv{"game": ip(99), "media": ip(100), "chat": ip(100)}, []string{"game", "media"}},
		{lv{"game": ip(100), "chat": nil}, []string{"game"}},
		{lv{"game": nil, "chat": ip(50)}, []string{"game"}},
		{lv{"game": ip(1), "chat": ip(100)}, []string{"game", "aux"}},
		{lv{"game": ip(100), "chat": ip(1)}, []string{"game"}},
		{lv{"game": ip(100), "chat": ip(3)}, []string{"game"}},
		{lv{"game": ip(97), "chat": ip(100)}, []string{"game"}},
	}
	volumes := []float64{0, 0.1, 0.5, 0.7937, 0.9, 1, 1.2, -0.1}
	wheels := []string{`{"gamedac": {"station_volume": {"type": "percentage", "value": 42}}}`,
		`{"gamedac": {"station_volume": {"type": "percentage", "value": 42.0}}}`,
		`{"gamedac": {"station_volume": {"type": "level", "value": 42}}}`, `{}`, `not json`, `[]`}
	renders := []render{{"chatmix", 30, []string{"game", "media"}}, {"chatmix", 50, []string{"game"}},
		{"chatmix", 100, []string{"aux", "game", "media"}}, {"master", 70, nil}, {"master", 0, nil}}

	in := map[string]any{"volumes": volumes, "wheels": wheels}
	var ps, rs []any
	for _, p := range positions {
		ps = append(ps, []any{p.Levels, p.Channels})
	}
	for _, r := range renders {
		ch := r.Channels
		if ch == nil {
			ch = []string{}
		}
		rs = append(rs, []any{r.Kind, r.Value, ch})
	}
	in["positions"], in["renders"] = ps, rs
	b, _ := json.Marshal(in)
	dir := t.TempDir()
	cmd := exec.Command(py, filepath.Join(root, "go", "internal", "gui", "osd", "testdata", "osd_dump.py"), dir)
	cmd.Env = append(os.Environ(), "HOME="+dir, "XDG_CONFIG_HOME="+filepath.Join(dir, ".config"),
		"QT_QPA_PLATFORM=offscreen", "PYTHONPATH="+filepath.Join(root, "src"))
	cmd.Stdin = strings.NewReader(string(b))
	out, err := cmd.Output()
	if err != nil {
		if ee, ok := err.(*exec.ExitError); ok {
			t.Fatalf("%v\n%s", err, ee.Stderr)
		}
		t.Fatal(err)
	}
	var want struct {
		Positions []*int
		Volumes   []int
		Wheels    []*int
		Styles    []map[string]any
		Sizes     [][2]int
	}
	if err := json.Unmarshal(out, &want); err != nil {
		t.Fatal(err)
	}
	for i, p := range positions {
		got := BarPosition(p.Levels, p.Channels)
		if (got == nil) != (want.Positions[i] == nil) || got != nil && *got != *want.Positions[i] {
			t.Errorf("position %d: got %v want %v", i, deref(got), deref(want.Positions[i]))
		}
	}
	for i, v := range volumes {
		if got := VolumeToMix(v); got != want.Volumes[i] {
			t.Errorf("volume_to_mix(%v) = %d, want %d", v, got, want.Volumes[i])
		}
	}
	for i, w := range wheels {
		got := DacWheelLevel(w)
		if (got == nil) != (want.Wheels[i] == nil) || got != nil && *got != *want.Wheels[i] {
			t.Errorf("wheel %s: got %v want %v", w, deref(got), deref(want.Wheels[i]))
		}
	}
	for i, r := range renders {
		var st Style
		if r.Kind == "chatmix" {
			st = OSDStyle(r.Channels, steelseries, trEN)
		} else {
			st = MasterStyle(r.Value, steelseries, trEN)
		}
		var gs map[string]any
		sb, _ := json.Marshal(st)
		_ = json.Unmarshal(sb, &gs)
		if !reflect.DeepEqual(gs, want.Styles[i]) {
			t.Errorf("style %d:\n go %v\n py %v", i, gs, want.Styles[i])
		}
		if want.Sizes[i] != [2]int{Width, Height} {
			t.Errorf("size %v, want %dx%d", want.Sizes[i], Width, Height)
		}
		got := Render(st, r.Value, "Sans Serif")
		f, err := os.Open(filepath.Join(dir, "osd_"+string(rune('0'+i))+".png"))
		if err != nil {
			t.Fatal(err)
		}
		pyImg, err := png.Decode(f)
		f.Close()
		if err != nil {
			t.Fatal(err)
		}
		d := meanDiff(got, pyImg)
		gc, wc := capX(got), capX(pyImg)
		t.Logf("render %d: mean |Δ| %.2f, cap x %d vs %d", i, d, gc, wc)
		if d > 6 {
			t.Errorf("render %d: mean colour difference %.2f", i, d)
		}
		if gc-wc > 4 || wc-gc > 4 {
			t.Errorf("render %d: cap at x=%d, Python x=%d", i, gc, wc)
		}
	}
}

func deref(p *int) any {
	if p == nil {
		return nil
	}
	return *p
}

func meanDiff(a, b image.Image) float64 {
	var sum, n float64
	for y := 0; y < Height; y++ {
		for x := 0; x < Width; x++ {
			r1, g1, b1, a1 := a.At(x, y).RGBA()
			r2, g2, b2, a2 := b.At(x, y).RGBA()
			for _, p := range [][2]uint32{{r1, r2}, {g1, g2}, {b1, b2}, {a1, a2}} {
				d := float64(p[0]>>8) - float64(p[1]>>8)
				if d < 0 {
					d = -d
				}
				sum += d
				n++
			}
		}
	}
	return sum / n
}

// capX is the centre of the bright fader cap on the bar's row.
func capX(img image.Image) int {
	y := 24
	lo, hi := -1, -1
	for x := 0; x < Width; x++ {
		r, g, b, _ := img.At(x, y).RGBA()
		if r>>8 > 200 && g>>8 > 200 && b>>8 > 200 {
			if lo < 0 {
				lo = x
			}
			hi = x
		}
	}
	return (lo + hi) / 2
}

// TestWatcher: the first reading is a baseline, a move shows, the same
// position does not, a switched-off OSD stays quiet.
func TestWatcher(t *testing.T) {
	var shown []int
	w := &Watcher{Theme: func() map[string]string { return steelseries }, Show: func(_ Style, v int) { shown = append(shown, v) }}
	w.chatmixEnabled, w.masterEnabled, w.channels = true, false, []string{"game"}
	levels := func(g, c int) map[string]*int { return map[string]*int{"game": ip(g), "chat": ip(c)} }
	w.OnVolumes(nil)
	w.OnVolumes(levels(100, 100)) // baseline
	w.OnVolumes(levels(100, 100))
	w.OnVolumes(levels(100, 50)) // 25
	w.OnVolumes(levels(100, 50))
	w.OnVolumes(nil)
	w.OnVolumes(levels(100, 20)) // new baseline
	w.OnVolumes(levels(60, 100)) // 70
	w.OnWheel(ip(10))
	w.OnWheel(ip(20)) // master off
	w.masterEnabled = true
	w.OnWheel(ip(30)) // 30
	w.OnWheel(nil)
	w.OnWheel(ip(40)) // baseline
	w.chatmixEnabled = false
	w.OnVolumes(levels(100, 100))
	if !reflect.DeepEqual(shown, []int{25, 70, 30}) {
		t.Fatalf("shown %v", shown)
	}
}

func TestStrv(t *testing.T) {
	if got := ParseStrv("@as []"); len(got) != 0 {
		t.Error(got)
	}
	got := ParseStrv("['a@b', \"it's\"]\n")
	if !reflect.DeepEqual(got, []string{"a@b", "it's"}) {
		t.Error(got)
	}
	if s := PyStrList([]string{"a@b", "it's", GnomeExtensionUUID}); s != `['a@b', "it's", 'asm-chatmix-osd@loteran.github.com']` {
		t.Error(s)
	}
}
