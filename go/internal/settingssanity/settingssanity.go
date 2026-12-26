// Package settingssanity is settings_sanity.py: the once-per-start
// consistency check of GeneralSettings (#444). Pure: everything it needs
// from the live system is passed in.
package settingssanity

import (
	"fmt"
	"math"
	"regexp"
	"sort"
	"strings"
	"unicode"

	"github.com/loteran/arctis-sound-manager/go/internal/general"
	"github.com/loteran/arctis-sound-manager/go/internal/pyfmt"
)

// Settings reads a GeneralSettings field (file over default); nil is None.
// *general.Settings satisfies it.
type Settings interface {
	Get(name string) any
}

// Finding is one inconsistency. Action is "cleared", "reset" or "kept";
// NewValue is what Apply writes back for cleared/reset.
type Finding struct {
	Key      string
	Problem  string
	Action   string
	Message  string
	NewValue any
}

var outputKeys = []string{"external_output_device", "redirect_audio_on_disconnect_device"}

// Python's `$` also matches before a final newline; `.` never matches one.
var asmSinkRE = regexp.MustCompile(`(?i)^(Arctis_(Game|Chat|Media|Aux)|effect_input\.sonar-.*)\n?\z`)

// casefold approximates str.casefold(): full lower-casing plus the
// multi-rune folds that matter for device names (ß -> ss).
func casefold(s string) string {
	var b strings.Builder
	for _, r := range s {
		switch r {
		case 'ß', 'ẞ':
			b.WriteString("ss")
		case 'ς':
			b.WriteRune('σ')
		default:
			b.WriteRune(unicode.ToLower(unicode.ToUpper(r)))
		}
	}
	return b.String()
}

func isHeadsetItself(value string, headsetNames []string) bool {
	if asmSinkRE.MatchString(value) {
		return true
	}
	folded := casefold(pyfmt.Strip(value))
	for _, n := range headsetNames {
		if n != "" && folded == casefold(pyfmt.Strip(n)) {
			return true
		}
	}
	return false
}

// Check is check(): the findings, no mutation. availableSinks is accepted
// for parity with Python (no rule uses it).
func Check(s Settings, headsetNames, connectedDeviceIDs, availableSinks []string) []Finding {
	_ = availableSinks
	findings := []Finding{}
	for _, key := range outputKeys {
		if v, ok := s.Get(key).(string); ok && v != "" && isHeadsetItself(v, headsetNames) {
			findings = append(findings, Finding{key, "names the headset itself", "cleared",
				fmt.Sprintf("%s=%s is the headset itself (or one of ASM's own sinks); "+
					"redirecting away from the headset to the headset does nothing — cleared", key, pyfmt.ReprString(v)), ""})
		}
	}
	if pref, ok := s.Get("preferred_device").(string); ok && pref != "" {
		connected := false
		for _, id := range connectedDeviceIDs {
			if id == pref {
				connected = true
			}
		}
		if !connected {
			ids := uniqSorted(connectedDeviceIDs)
			findings = append(findings, Finding{"preferred_device", "not connected", "kept",
				fmt.Sprintf("preferred_device=%s is not among the connected devices %s; kept in case it is plugged in later",
					pyfmt.ReprString(pref), pyfmt.Repr(ids)), nil})
		}
	}
	idle := s.Get("headset_idle_off_minutes")
	if n, ok := pyfmt.AsInt(idle, false); !ok || n < 0 {
		findings = append(findings, Finding{"headset_idle_off_minutes", "negative or not a number", "reset",
			fmt.Sprintf("headset_idle_off_minutes=%s is not a number of minutes >= 0 — reset to 0", pyfmt.Repr(idle)), 0})
	}
	for _, list := range [][]general.Config{general.SettingsConfig, general.DacSettingsConfig} {
		for _, c := range list {
			if c.Name == "headset_idle_off_minutes" || (c.Type != "slider" && c.Type != "button_group") {
				continue
			}
			v := s.Get(c.Name)
			if v == nil || c.Valid(v) {
				continue
			}
			findings = append(findings, Finding{c.Name, "outside its allowed range", "reset",
				fmt.Sprintf("%s=%s is outside its allowed range — reset to %s", c.Name, pyfmt.Repr(v), pyfmt.Repr(c.Default)),
				c.Default})
		}
	}
	return findings
}

func uniqSorted(ids []string) []string {
	seen := map[string]bool{}
	out := []string{}
	for _, id := range ids {
		if !seen[id] {
			seen[id] = true
			out = append(out, id)
		}
	}
	sort.Strings(out)
	return out
}

// Apply is apply(): writes each cleared/reset finding through set when the
// current value differs; true when something changed. The caller persists
// once afterwards (Python: write_to_file()).
func Apply(s Settings, findings []Finding, set func(key string, value any)) bool {
	changed := false
	for _, f := range findings {
		if f.Action != "cleared" && f.Action != "reset" {
			continue
		}
		if !pyEqual(s.Get(f.Key), f.NewValue) {
			set(f.Key, f.NewValue)
			changed = true
		}
	}
	return changed
}

// Messages is [f.message for f in findings] (_settings_findings).
func Messages(findings []Finding) []string {
	out := make([]string, len(findings))
	for i, f := range findings {
		out[i] = f.Message
	}
	return out
}

// pyEqual is == for settings scalars (bools compare as 0/1 with numbers).
func pyEqual(a, b any) bool {
	if a == nil || b == nil {
		return a == nil && b == nil
	}
	fa, oka := num(a)
	fb, okb := num(b)
	if oka || okb {
		return oka && okb && fa == fb
	}
	sa, oka := a.(string)
	sb, okb := b.(string)
	if oka && okb {
		return sa == sb
	}
	return pyfmt.Repr(a) == pyfmt.Repr(b)
}

func num(v any) (float64, bool) {
	if n, ok := pyfmt.AsInt(v, true); ok {
		return float64(n), true
	}
	switch x := v.(type) {
	case float64:
		return x, true
	case general.PyFloat:
		return float64(x), true
	}
	if f, ok := v.(interface{ Float64() (float64, error) }); ok {
		if x, err := f.Float64(); err == nil && !math.IsNaN(x) {
			return x, true
		}
	}
	return 0, false
}
