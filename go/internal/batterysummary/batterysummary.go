// Package batterysummary is battery_summary.py: the short per-part battery
// text for multi-battery headsets (GameBuds: two buds and a charging case),
// read off a GetStatus payload.
package batterysummary

import (
	"strconv"

	"github.com/loteran/arctis-sound-manager/go/internal/pyfmt"
)

// Translator is I18n.translate(section, key).
type Translator func(section, key string) string

// get is dict.get for the map shapes a status payload comes in.
func get(v any, k string) (any, bool) {
	switch m := v.(type) {
	case map[string]any:
		x, ok := m[k]
		return x, ok
	case pyfmt.Obj:
		return m.Get(k)
	}
	return nil, false
}

func isDict(v any) bool {
	switch v.(type) {
	case map[string]any, pyfmt.Obj:
		return true
	}
	return false
}

// reading is _reading: "95%", a translated label, or ("", false).
func reading(entry any, tr Translator) (string, bool) {
	if !isDict(entry) {
		return "", false
	}
	value, _ := get(entry, "value")
	typ, _ := get(entry, "type")
	if typ == "percentage" {
		if b, ok := value.(bool); ok { // isinstance(True, int)
			if b {
				return "True%", true
			}
			return "False%", true
		}
		if n, ok := pyfmt.AsInt(value, false); ok {
			return strconv.Itoa(n) + "%", true
		}
	}
	if s, ok := value.(string); ok {
		return tr("status_values", s), true
	}
	return "", false
}

var buds = [][3]string{{"L", "left", "left_bud_battery"}, {"R", "right", "right_bud_battery"}}

// BudsText is buds_text: "L 95% · R 100%", or ("", false) for None.
func BudsText(status any, tr Translator) (string, bool) {
	headset, _ := get(status, "headset")
	if !isDict(headset) {
		return "", false
	}
	text := ""
	for _, b := range buds {
		e, _ := get(headset, b[2])
		if r, ok := reading(e, tr); ok {
			if text != "" {
				text += " · "
			}
			text += b[0] + " " + r
		}
	}
	return text, text != ""
}

// Level is one entry of BudsLevels: ("left", "95%").
type Level struct {
	Side    string
	Reading string
}

// BudsLevels is buds_levels.
func BudsLevels(status any, tr Translator) []Level {
	headset, _ := get(status, "headset")
	if !isDict(headset) {
		return []Level{}
	}
	out := []Level{}
	for _, b := range buds {
		e, _ := get(headset, b[2])
		if r, ok := reading(e, tr); ok {
			out = append(out, Level{b[1], r})
		}
	}
	return out
}

// CasePercent is case_percent: the case level while it is plugged in
// (a bool value counts as 0/1, as isinstance(True, int) does in Python).
func CasePercent(status any) (int, bool) {
	c, _ := get(status, "charging_case")
	if !isDict(c) {
		return 0, false
	}
	e, _ := get(c, "case_battery_charge")
	if !isDict(e) {
		return 0, false
	}
	v, _ := get(e, "value")
	return pyfmt.AsInt(v, true)
}
