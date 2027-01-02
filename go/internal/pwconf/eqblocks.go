package pwconf

import (
	"fmt"
	"math"
	"os"
	"path/filepath"
	"sort"
	"strings"
)

// ConfVersion is _CONF_VERSION (see sonar_pw_eq_blocks.py for the history).
const ConfVersion = 6

func confVersionHeader() string { return fmt.Sprintf("# ASM-CONF-VERSION: %d", ConfVersion) }

// EqBand is eq_types.EqBand. Values are Python floats.
type EqBand struct {
	Freq    float64
	Gain    float64
	Q       float64
	Type    string
	Enabled bool
}

// PWLabel is eq_types.PW_LABEL.
var PWLabel = map[string]string{
	"peakingEQ":       "bq_peaking",
	"lowPass":         "bq_lowpass",
	"highPass":        "bq_highpass",
	"lowShelving":     "bq_lowshelf",
	"highShelving":    "bq_highshelf",
	"notchFilter":     "bq_notch",
	"allPass":         "bq_allpass",
	"bandPassPeak0dB": "bq_bandpass",
	"bandPassPeakQ":   "bq_bandpass",
}

const (
	bandSlots    = 16
	bandSlotStep = 8
	gainStage    = "gainStage"
)

var rackTypes = []string{"peakingEQ", "lowShelving", "highShelving", "highPass", "lowPass"}

// parkedFreq is _PARKED_FREQ: where an unused pass filter lets everything
// through.
var parkedFreq = map[string]float64{"highPass": 0, "lowPass": 192000}


type smartPreset struct{ threshold, ratio, makeup, attack, release, knee float64 }

var smartPresets = map[string]smartPreset{
	"quiet":    {-27.0, 6.0, 4.0, 5.0, 200.0, 8.0},
	"balanced": {-18.0, 4.0, 8.0, 10.0, 200.0, 6.0},
	"loud":     {-9.0, 3.0, 12.0, 15.0, 300.0, 4.0},
}

var macroOrder = []string{"basses", "voix", "aigus"}

var macroParams = map[string][2]float64{
	"basses": {80.0, 0.50},
	"voix":   {2000.0, 0.60},
	"aigus":  {9000.0, 0.80},
}

// ladspaAudioPorts is _LADSPA_AUDIO_PORTS.
var ladspaAudioPorts = map[string][2]string{"dfn": {"Audio In", "Audio Out"}}

func isActive(b EqBand) bool { return b.Enabled && b.Type != "byPass" }

func unityBand(t string) EqBand {
	freq := 1000.0
	if f, ok := parkedFreq[t]; ok {
		freq = f
	}
	return EqBand{freq, 0.0, 0.7071, t, true}
}

// BandSlotRack is _band_slot_rack.
func BandSlotRack(active []EqBand) []EqBand {
	var rack []EqBand
	for _, bt := range rackTypes {
		var used []EqBand
		for _, b := range active {
			if b.Type == bt {
				used = append(used, b)
			}
		}
		size := 0
		if bt == "peakingEQ" {
			size = bandSlots
			for size < len(used) {
				size += bandSlotStep
			}
		} else if bt == "highShelving" {
			size = max(2, len(used))
		} else {
			size = max(1, len(used))
		}
		rack = append(rack, used...)
		for range size - len(used) {
			rack = append(rack, unityBand(bt))
		}
	}
	for _, b := range active {
		if contains(rackTypes, b.Type) {
			continue
		}
		rack = append(rack, b)
		if b.Type == "bandPassPeakQ" {
			rack = append(rack, EqBand{b.Freq, 0.0, b.Q, gainStage, true})
		}
	}
	return rack
}

func contains(l []string, s string) bool {
	for _, x := range l {
		if x == s {
			return true
		}
	}
	return false
}

func label(b EqBand) string {
	if b.Type == gainStage {
		return "linear"
	}
	if l, ok := PWLabel[b.Type]; ok {
		return l
	}
	return "bq_peaking"
}

func clampFinite(v, lo, hi, def float64) float64 {
	if math.IsNaN(v) || math.IsInf(v, 0) {
		return def
	}
	return pyMax(lo, pyMin(hi, v))
}

func nodeBlock(name, lbl string, freq, q, gain float64) string {
	if lbl == "linear" {
		mult := clampFinite(q, 0.1, 10.0, 1.0)
		return "                    { type = builtin  name = " + name + "  label = linear\n" +
			"                      control = { Mult = " + pyRepr(mult) + "  Add = 0.0 } }"
	}
	if !(lbl == "bq_highpass" && freq == parkedFreq["highPass"]) && !(lbl == "bq_lowpass" && freq == parkedFreq["lowPass"]) {
		freq = clampFinite(freq, 20.0, 20000.0, 1000.0)
	}
	q = clampFinite(q, 0.1, 10.0, 0.7071)
	gain = clampFinite(gain, -12.0, 12.0, 0.0)
	return "                    { type = builtin  name = " + name + "  label = " + lbl + "\n" +
		"                      control = { Freq = " + pyRepr(freq) + "  Q = " + pyRepr(q) + "  Gain = " + pyRepr(gain) + " } }"
}

func link(out, in string) string {
	return `                    { output = "` + out + `:Out"  input = "` + in + `:In" }`
}

func linkToLadspa(out, in string) string {
	return `                    { output = "` + out + `:Out"  input = "` + in + `:Input" }`
}

// EQHeadroomDB is eq_headroom_db: the largest positive enabled band/macro
// gain, rounded to 2 decimals.
func EQHeadroomDB(bands []EqBand, macros []float64) float64 {
	var gains []float64
	for _, b := range bands {
		if b.Enabled {
			gains = append(gains, b.Gain)
		}
	}
	gains = append(gains, macros...)
	peak := 0.0
	for _, g := range gains {
		if !math.IsNaN(g) && !math.IsInf(g, 0) && g > peak {
			peak = g
		}
	}
	return pyRound(peak, 2)
}

func sc4mNode(name string, p smartPreset, level float64, ref string) string {
	t := pyMax(0.0, pyMin(100.0, level)) / 100.0
	ratio := 1.0 + (p.ratio-1.0)*t
	makeup := p.makeup * t
	return `                    { type = ladspa  name = ` + name + `  plugin = ` + ref + `  label = sc4m` + "\n" +
		`                      control = { "RMS/peak" = 0  "Attack time (ms)" = ` + pyRepr(p.attack) +
		`  "Release time (ms)" = ` + pyRepr(p.release) +
		`  "Threshold level (dB)" = ` + pyRepr(p.threshold) +
		`  "Ratio (1:n)" = ` + pyFixed(ratio, 1) +
		`  "Knee radius (dB)" = ` + pyRepr(p.knee) +
		`  "Makeup gain (dB)" = ` + pyFixed(makeup, 1) + ` } }`
}

// ── link-permission fallback (issue #203) ────────────────────────────────

// LinkPermissionFallbackChannels is link_permission_fallback_channels().
func (e *Env) LinkPermissionFallbackChannels() map[string]bool {
	out := map[string]bool{}
	s, err := readText(e.linkFallbackPath())
	if err != nil {
		return out
	}
	v, err := JSONLoads(s)
	if err != nil {
		return out
	}
	if l, ok := v.([]any); ok {
		for _, c := range l {
			if s, ok := c.(string); ok {
				out[s] = true
			}
		}
	}
	return out
}

// MarkLinkPermissionFallback is mark_link_permission_fallback: true if
// *channel* was newly recorded.
func (e *Env) MarkLinkPermissionFallback(channel string) bool {
	chs := e.LinkPermissionFallbackChannels()
	if chs[channel] {
		return false
	}
	chs[channel] = true
	var l []string
	for c := range chs {
		l = append(l, c)
	}
	sort.Strings(l)
	if err := writeAtomic(e.linkFallbackPath(), JSONDumpsIndent2(l), true); err != nil {
		e.log().Warn("could not record the link-permission fallback", "err", err)
		return false
	}
	e.log().Warn("channel needs a pickable Audio/Sink after repeated link-permission refusals", "channel", channel)
	return true
}

func (e *Env) mediaClassFor(channel string) string {
	if channel == "output" || e.LinkPermissionFallbackChannels()[channel] {
		return "Audio/Sink"
	}
	return "Audio/Sink/Internal"
}

func (e *Env) channelNodeDescription(channel string) string {
	if channel != "output" {
		return "Sonar " + pyCapitalize(channel) + " EQ"
	}
	if e.DeviceName != "" {
		return e.DeviceName + " Output"
	}
	return "Arctis Output"
}

func targetLines(target string) string {
	if target == "" {
		return ""
	}
	return `        node.target         = "` + target + `"` + "\n" +
		`        target.object       = "` + target + `"` + "\n"
}

func autoconnectLines(owns bool) string {
	if !owns {
		return ""
	}
	return "        node.autoconnect     = false\n        state.restore-target = false\n"
}

// BypassConf is _bypass_conf.
func (e *Env) BypassConf(sinkName, target string, channels int, position, channel string, ownsLink bool) string {
	mediaClass := e.mediaClassFor(channel)
	priority := "1000"
	if channel == "output" {
		priority = "1"
	}
	desc := "Sonar EQ (bypass)"
	if channel != "" {
		desc = e.channelNodeDescription(channel)
	}
	outName := strings.ReplaceAll(sinkName, "effect_input.", "effect_output.")
	tl, al := targetLines(target), autoconnectLines(ownsLink)
	var b strings.Builder
	b.WriteString("# Auto-generated by Arctis Sound Manager — passthrough (all gains = 0)\n")
	b.WriteString(confVersionHeader() + "\n")
	b.WriteString("context.modules = [\n  { name = libpipewire-module-filter-chain\n    flags = [ nofail ]\n    args = {\n")
	b.WriteString(`      node.description = "` + desc + `"` + "\n")
	b.WriteString("      filter.graph = {\n        nodes = [\n")
	chs := fmt.Sprint(channels)
	if channels != 2 {
		b.WriteString("                    { type = builtin  name = copy  label = copy }\n        ]\n      }\n")
	} else {
		chs = "2"
		b.WriteString("                    { type = builtin  name = copy_L  label = copy }\n")
		b.WriteString("                    { type = builtin  name = copy_R  label = copy }\n        ]\n")
		b.WriteString(`        inputs  = [ "copy_L:In"  "copy_R:In" ]` + "\n")
		b.WriteString(`        outputs = [ "copy_L:Out" "copy_R:Out" ]` + "\n      }\n")
	}
	b.WriteString("      capture.props = {\n")
	b.WriteString(`        node.name         = "` + sinkName + `"` + "\n")
	b.WriteString("        media.class       = " + mediaClass + "\n")
	b.WriteString("        priority.session  = " + priority + "\n")
	b.WriteString("        audio.channels = " + chs + "\n")
	b.WriteString("        audio.position = [ " + position + " ]\n      }\n")
	b.WriteString("      playback.props = {\n")
	b.WriteString(`        node.name           = "` + outName + `"` + "\n")
	b.WriteString(tl + al + "        node.dont-fallback  = true\n        node.linger         = true\n")
	b.WriteString("        audio.channels      = " + chs + "\n")
	b.WriteString("        audio.position      = [ " + position + " ]\n      }\n    }\n  }\n]\n")
	return b.String()
}

// ── file I/O ─────────────────────────────────────────────────────────────

// WriteConf is _write_conf: atomic tmp+fsync+rename (os.DevNull written
// straight through).
func WriteConf(path, text string) error {
	if path == os.DevNull {
		return os.WriteFile(path, []byte(text), 0o644)
	}
	return writeAtomic(path, text, false)
}

// writeAtomic writes path+".tmp" (sibling suffix as Python's
// with_suffix/with_name) then renames over *path*.
func writeAtomic(path, text string, _ bool) error {
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		return err
	}
	tmp := path + ".tmp"
	f, err := os.OpenFile(tmp, os.O_WRONLY|os.O_CREATE|os.O_TRUNC, 0o644)
	if err != nil {
		return err
	}
	_, werr := f.WriteString(text)
	_ = f.Sync()
	cerr := f.Close()
	if werr == nil {
		werr = cerr
	}
	if werr == nil {
		werr = os.Rename(tmp, path)
	}
	if werr != nil {
		_ = os.Remove(tmp)
	}
	return werr
}
