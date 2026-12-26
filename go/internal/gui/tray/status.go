package tray

import (
	"bytes"
	"encoding/json"
	"math"
	"strconv"
	"strings"

	"github.com/loteran/arctis-sound-manager/go/internal/batterysummary"
)

// Status is a parsed GetStatus payload: {category: {variable: {value, type…}}}.
// Numbers are json.Number so int/float stay apart as in Python; Keys keeps
// the categories in the daemon's order (dict order in Python).
type Status struct {
	M    map[string]any
	Keys []string
	raw  []byte
}

// ParseStatus is json.loads(reply) or {}.
func ParseStatus(s string) Status {
	dec := json.NewDecoder(strings.NewReader(s))
	dec.UseNumber()
	var v any
	if dec.Decode(&v) != nil {
		return Status{M: map[string]any{}}
	}
	m, _ := v.(map[string]any)
	if m == nil {
		return Status{M: map[string]any{}}
	}
	st := Status{M: m}
	st.raw, _ = json.Marshal(m)
	// Top-level key order.
	d := json.NewDecoder(strings.NewReader(s))
	if t, err := d.Token(); err == nil && t == json.Delim('{') {
		for d.More() {
			t, err := d.Token()
			if err != nil {
				break
			}
			if k, ok := t.(string); ok {
				st.Keys = append(st.Keys, k)
			}
			var skip json.RawMessage
			if d.Decode(&skip) != nil {
				break
			}
		}
	}
	return st
}

// Empty is `not status`.
func (s Status) Empty() bool { return len(s.M) == 0 }

// Equal is ==.
func (s Status) Equal(o Status) bool {
	if s.raw == nil || o.raw == nil {
		return s.Empty() && o.Empty()
	}
	return bytes.Equal(s.raw, o.raw)
}

// Categories is status.items() order.
func (s Status) Categories() []string { return s.Keys }

// HeadsetPower is power_status.HeadsetPower.
type HeadsetPower int

const (
	PowerUnknown HeadsetPower = iota
	PowerOn
	PowerOff
)

// NormalizePower is normalize_power_value.
func NormalizePower(v any) HeadsetPower {
	s, ok := v.(string)
	if !ok {
		return PowerUnknown
	}
	switch strings.ToLower(strings.TrimSpace(s)) {
	case "off", "offline":
		return PowerOff
	case "on", "online", "cable_charging":
		return PowerOn
	}
	return PowerUnknown
}

// pyInt is int(x) for a status value (int, float truncated, numeric string).
func pyInt(v any) (int, bool) {
	switch x := v.(type) {
	case json.Number:
		if n, err := x.Int64(); err == nil {
			return int(n), true
		}
		if f, err := x.Float64(); err == nil && !math.IsInf(f, 0) && !math.IsNaN(f) {
			return int(f), true
		}
	case bool:
		if x {
			return 1, true
		}
		return 0, true
	case float64:
		return int(x), true
	case int:
		return x, true
	case string:
		n, err := strconv.Atoi(strings.TrimSpace(x))
		return n, err == nil
	}
	return 0, false
}

// ExtractBatteryPercent is QSystrayApp._extract_battery_percent: the first
// category with a percentage headset_battery_charge; nil while a reported
// power status is anything but ON.
func ExtractBatteryPercent(status Status) *int {
	for _, k := range status.Categories() {
		cat, ok := status.M[k].(map[string]any)
		if !ok {
			continue
		}
		bat, ok := cat["headset_battery_charge"].(map[string]any)
		if !ok || bat["type"] != "percentage" {
			continue
		}
		if power, ok := cat["headset_power_status"].(map[string]any); ok && NormalizePower(power["value"]) != PowerOn {
			return nil
		}
		v, ok := bat["value"]
		if !ok {
			return nil
		}
		n, ok := pyInt(v)
		if !ok {
			return nil
		}
		return &n
	}
	return nil
}

// TooltipText is QSystrayApp._tooltip_text.
func TooltipText(status Status, pct *int, showBattery bool, tr func(section, key string) string) string {
	text := AppName
	if pct != nil {
		if b, ok := batterysummary.BudsText(status.M, tr); ok {
			text = "Arctis — " + b
		} else {
			text = "Arctis — " + strconv.Itoa(*pct) + "%"
		}
	}
	if showBattery {
		if c, ok := batterysummary.CasePercent(status.M); ok {
			text += " · " + tr("ui", "headset_tile_case_battery_charge") + " " + strconv.Itoa(c) + "%"
		}
	}
	return text
}
