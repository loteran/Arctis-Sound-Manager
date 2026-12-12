package clips

// The pure helpers of the Clips page and the editor (gui/clips_page.py,
// gui/clip_editor.py): what a card says, the export rate choices, the fader
// taper. Translatable words are left to the page; these return the parts.

import (
	"math"
	"path/filepath"
	"regexp"
	"sort"
	"strings"
	"time"
)

var asmName = regexp.MustCompile(`^clip_\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}(?:_(.+))?$`)

// ClipTitle is clip_title: the card's title, and untitled=true when the
// page should write its "Clip" word instead.
func ClipTitle(path string) (string, bool) {
	stem := stemOf(filepath.Base(path))
	m := asmName.FindStringSubmatch(stem)
	if m == nil {
		return stem, false
	}
	game := pyStripStr(strings.ReplaceAll(m[1], "_", " "))
	if game == "" {
		return "", true
	}
	return game, false
}

func pyStripStr(s string) string { return strings.TrimFunc(s, isPySpace) }

func isPySpace(r rune) bool {
	switch r {
	case ' ', '\t', '\n', '\r', '\v', '\f', 0x1c, 0x1d, 0x1e, 0x1f, 0x85:
		return true
	}
	return r > 0x7f && (r == 0xa0 || r == 0x1680 || (r >= 0x2000 && r <= 0x200a) || r == 0x2028 || r == 0x2029 || r == 0x202f || r == 0x205f || r == 0x3000)
}

// ClipSize is clip_size.
func ClipSize(size int64) string {
	mb := float64(size) / (1024 * 1024)
	switch {
	case mb < 1:
		return pyFixed(float64(size)/1024, 0) + " KB"
	case mb < 10:
		return pyFixed(mb, 1) + " MB"
	}
	return pyFixed(mb, 0) + " MB"
}

// FormatTime is _format_time: "%Y-%m-%d %H:%M" in local time.
func FormatTime(mtime float64) string {
	sec := math.Floor(mtime)
	return time.Unix(int64(sec), int64((mtime-sec)*1e9)).Local().Format("2006-01-02 15:04")
}

// ClipCaption is the second line of a card.
func ClipCaption(mtime float64, size int64) string {
	return FormatTime(mtime) + "   ·   " + ClipSize(size)
}

// FPSOption is one export frame-rate choice; Value 0 is "as recorded".
// Label is the literal label, or "" when the page translates Key (with N).
type FPSOption struct {
	Label string `json:"label"`
	Key   string `json:"key,omitempty"`
	N     string `json:"n,omitempty"`
	Value int    `json:"value"`
}

// FPSOptions is fps_options(recorded): ok=false for an unknown rate.
func FPSOptions(recorded float64, ok bool) []FPSOption {
	if !ok {
		out := []FPSOption{{Key: "clip_fps_source", Value: 0}}
		for _, n := range ExportFPSChoices {
			out = append(out, FPSOption{Label: itoa(n) + " fps", Value: n})
		}
		return out
	}
	type opt struct {
		rate float64
		o    FPSOption
	}
	opts := []opt{{recorded, FPSOption{Key: "clip_fps_original", N: pyFixed(recorded, 0), Value: 0}}}
	for _, n := range ExportFPSChoices {
		if pyRoundInt(recorded) != n {
			opts = append(opts, opt{float64(n), FPSOption{Label: itoa(n) + " fps", Value: n}})
		}
	}
	sort.SliceStable(opts, func(i, j int) bool { return opts[i].rate < opts[j].rate })
	out := make([]FPSOption, len(opts))
	for i, o := range opts {
		out[i] = o.o
	}
	return out
}

func itoa(n int) string { return pyFixed(float64(n), 0) }

// pyRoundInt is round(x) (ties to even).
func pyRoundInt(x float64) int { return int(math.RoundToEven(x)) }

// SliderGain is the linear gain for a fader position 0–100.
func SliderGain(position int) float64 {
	p := float64(min(100, max(0, position))) / 100.0
	return pyRound(p*p, 4)
}

// SliderPosition is the fader position for a gain (inverse of SliderGain).
func SliderPosition(gain float64) int {
	return pyRoundInt(100 * math.Pow(math.Max(0, math.Min(1, gain)), 0.5))
}

// ContextAction is one right-click entry: ("", "", true) is a separator.
type ContextAction struct {
	Name    string `json:"name"`
	Key     string `json:"key"`
	N       int    `json:"n,omitempty"`
	Enabled bool   `json:"enabled"`
}

// ContextActions is ClipsPage.context_actions(selected).
func ContextActions(selected int) []ContextAction {
	if selected == 0 {
		return []ContextAction{{"folder", "clips_open_folder", 0, true}}
	}
	one := selected == 1
	del := ContextAction{"delete", "clips_delete_one_menu", 0, true}
	if !one {
		del = ContextAction{"delete", "clips_delete_many_menu", selected, true}
	}
	return []ContextAction{
		{"open", "clips_open", 0, one},
		{"rename", "clips_rename_menu", 0, one},
		{"", "", 0, true},
		del,
		{"", "", 0, true},
		{"folder", "clips_open_folder", 0, true},
	}
}
