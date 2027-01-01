package server

// Devices page (headset_page.py, headset_cards.py): which settings cards the
// device profile asks for and which status tiles its live status fills. The
// rest of the page (widgets, D-Bus writes) lives in web/pages/headset*.

import (
	"bytes"
	"encoding/json"
	"fmt"
	"math"
	"regexp"
	"strconv"
	"strings"
	"time"
)

// ── order-keeping JSON (the daemon's dicts are ordered, Go maps are not) ──

// hsObj is a JSON object with its keys in document order. A key seen twice
// keeps its first position and its last value, like a Python dict.
type hsObj struct {
	keys []string
	vals map[string]any
}

func (o *hsObj) get(k string) (any, bool) {
	if o == nil {
		return nil, false
	}
	v, ok := o.vals[k]
	return v, ok
}

func (o *hsObj) set(k string, v any) {
	if _, ok := o.vals[k]; !ok {
		o.keys = append(o.keys, k)
	}
	o.vals[k] = v
}

func (o *hsObj) MarshalJSON() ([]byte, error) {
	var b bytes.Buffer
	b.WriteByte('{')
	for i, k := range o.keys {
		if i > 0 {
			b.WriteByte(',')
		}
		kb, _ := json.Marshal(k)
		b.Write(kb)
		b.WriteByte(':')
		vb, err := json.Marshal(o.vals[k])
		if err != nil {
			return nil, err
		}
		b.Write(vb)
	}
	b.WriteByte('}')
	return b.Bytes(), nil
}

// hsDecode parses JSON keeping object key order (*hsObj) and numbers
// as json.Number.
func hsDecode(raw []byte) (any, error) {
	if len(bytes.TrimSpace(raw)) == 0 {
		return nil, nil
	}
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.UseNumber()
	return hsDecodeValue(dec)
}

func hsDecodeValue(dec *json.Decoder) (any, error) {
	tok, err := dec.Token()
	if err != nil {
		return nil, err
	}
	switch t := tok.(type) {
	case json.Delim:
		switch t {
		case '{':
			o := &hsObj{vals: map[string]any{}}
			for dec.More() {
				kt, err := dec.Token()
				if err != nil {
					return nil, err
				}
				k, _ := kt.(string)
				v, err := hsDecodeValue(dec)
				if err != nil {
					return nil, err
				}
				o.set(k, v)
			}
			_, err := dec.Token()
			return o, err
		case '[':
			l := []any{}
			for dec.More() {
				v, err := hsDecodeValue(dec)
				if err != nil {
					return nil, err
				}
				l = append(l, v)
			}
			_, err := dec.Token()
			return l, err
		}
		return nil, fmt.Errorf("unexpected %v", t)
	default:
		return tok, nil
	}
}

// ── Python semantics on decoded JSON ───────────────────────────────────────

// hsTruthy is bool(v) for a JSON value.
func hsTruthy(v any) bool {
	switch x := v.(type) {
	case nil:
		return false
	case bool:
		return x
	case json.Number:
		f, _ := x.Float64()
		return f != 0
	case string:
		return x != ""
	case []any:
		return len(x) > 0
	case *hsObj:
		return len(x.keys) > 0
	}
	return true
}

// hsInt is isinstance(v, int) (bools included, as in Python) and its value.
func hsInt(v any) (int, bool) {
	switch x := v.(type) {
	case bool:
		if x {
			return 1, true
		}
		return 0, true
	case json.Number:
		s := string(x)
		if strings.ContainsAny(s, ".eE") {
			return 0, false
		}
		n, err := strconv.Atoi(s)
		return n, err == nil
	}
	return 0, false
}

// hsStr is str(v) / f"{v}" for a JSON scalar.
func hsStr(v any) string {
	switch x := v.(type) {
	case nil:
		return "None"
	case bool:
		if x {
			return "True"
		}
		return "False"
	case string:
		return x
	case json.Number:
		s := string(x)
		if !strings.ContainsAny(s, ".eE") {
			if n, err := strconv.ParseInt(s, 10, 64); err == nil {
				return strconv.FormatInt(n, 10)
			}
			return s
		}
		f, err := x.Float64()
		if err != nil {
			return s
		}
		return hsFloat(f)
	}
	b, _ := json.Marshal(v)
	return string(b)
}

// hsFloat is repr(float).
func hsFloat(f float64) string {
	switch {
	case math.IsInf(f, 1):
		return "inf"
	case math.IsInf(f, -1):
		return "-inf"
	case math.IsNaN(f):
		return "nan"
	}
	a := math.Abs(f)
	if a != 0 && (a >= 1e16 || a < 1e-4) {
		s := strconv.FormatFloat(f, 'e', -1, 64)
		// Go writes e+16 / e-05 like Python already; keep it.
		return s
	}
	s := strconv.FormatFloat(f, 'f', -1, 64)
	if !strings.Contains(s, ".") {
		s += ".0"
	}
	return s
}

func hsAsObj(v any) *hsObj {
	o, _ := v.(*hsObj)
	return o
}

// ── settings cards (HeadsetPage._sync_setting_cards) ───────────────────────

var (
	hsSectionsElsewhere = map[string]bool{"station": true}
	hsTransparencyKeys  = []string{"noise_level", "transparent_level", "transparent_noise_cancelling_level"}
	hsANCLevelKeys      = []string{"anc_level", "noise_cancelling_level"}
	hsANCCardKeys       = map[string]bool{"noise_cancelling": true, "noise_level": true, "transparent_level": true,
		"transparent_noise_cancelling_level": true, "anc_level": true, "noise_cancelling_level": true}
	hsSectionOverrides = map[string]string{"volume_limiter": "audio"}
	// events_section.EVENT_DEVICE_KEYS: shown in the Settings page's Events card.
	hsEventDeviceKeys = map[string]bool{"pm_shutdown": true, "auto_off_time_minutes": true, "wear_sense": true}
	hsButtonMapRe     = regexp.MustCompile(`^(left|right)_(1_tap|2_tap|3_tap|med_hold|hold)$`)
)

// HeadsetCardGroup is one settings card: the profile section (nil: none) and its
// settings in the profile's order.
type HeadsetCardGroup struct {
	Section   any      `json:"section"`
	Names     []string `json:"names"`
	ButtonMap bool     `json:"button_map"`
}

// HeadsetCardsResult is what the Devices page builds its cards from.
type HeadsetCardsResult struct {
	Groups []HeadsetCardGroup `json:"groups"`
	// The ANC widget's own transparency slider stands in (set_level_row_fallback).
	TransparencyFallback bool `json:"transparency_fallback"`
	// nil: no settings_config yet, leave the noise cancelling card as it is.
	ANCVisible *bool `json:"anc_visible"`
}

// HeadsetButtonMapFits is button_map_widget.fits.
func HeadsetButtonMapFits(names []string) bool {
	if len(names) == 0 {
		return false
	}
	for _, n := range names {
		if !hsButtonMapRe.MatchString(n) {
			return false
		}
	}
	return true
}

// HeadsetCards computes the cards for a GetSettings payload.
func HeadsetCards(settings any) HeadsetCardsResult {
	s := hsAsObj(settings)
	cfgV, _ := s.get("settings_config")
	configs := hsAsObj(cfgV)
	if !hsTruthy(cfgV) {
		configs = nil
	}
	out := HeadsetCardsResult{Groups: []HeadsetCardGroup{}}

	visibleTransparency := false
	for _, k := range hsTransparencyKeys {
		v, _ := configs.get(k)
		if c := hsAsObj(v); c != nil {
			h, _ := c.get("hidden")
			if !hsTruthy(h) {
				visibleTransparency = true
				break
			}
		}
	}
	out.TransparencyFallback = !visibleTransparency

	valV, _ := s.get("device")
	values := hsAsObj(valV)
	type grp struct {
		section any
		key     string
		names   []string
	}
	var groups []*grp
	index := map[string]*grp{}
	if configs != nil {
		for _, name := range configs.keys {
			if _, ok := values.get(name); !ok {
				continue
			}
			config := hsAsObj(configs.vals[name])
			if config == nil {
				continue
			}
			var section any
			if o, ok := hsSectionOverrides[name]; ok {
				section = o
			} else {
				section, _ = config.get("section")
			}
			if str, ok := section.(string); ok && hsSectionsElsewhere[str] {
				continue
			}
			h, _ := config.get("hidden")
			typ, _ := config.get("type")
			if hsTruthy(h) || !hsTruthy(typ) {
				continue
			}
			if hsEventDeviceKeys[name] || hsANCCardKeys[name] {
				continue
			}
			key := hsSectionKey(section)
			g := index[key]
			if g == nil {
				g = &grp{section: section, key: key}
				index[key] = g
				groups = append(groups, g)
			}
			g.names = append(g.names, name)
		}
	}
	for _, g := range groups {
		sec := g.section
		if n, ok := sec.(json.Number); ok {
			sec = n
		}
		out.Groups = append(out.Groups, HeadsetCardGroup{Section: sec, Names: g.names, ButtonMap: HeadsetButtonMapFits(g.names)})
	}

	if configs != nil {
		_, has := configs.get("noise_cancelling")
		out.ANCVisible = &has
	}
	return out
}

// hsSectionKey identifies a section value the way a dict key would.
func hsSectionKey(v any) string {
	if v == nil {
		return "\x00none"
	}
	b, _ := json.Marshal(v)
	return string(b)
}

// ── status tiles (headset_cards.StatusTiles) ───────────────────────────────

const hsTileMaxColumns = 6

// HeadsetTileColumns is headset_cards.tile_columns.
func HeadsetTileColumns(count int) int {
	if count <= hsTileMaxColumns {
		return max(count, 1)
	}
	rows := (count + hsTileMaxColumns - 1) / hsTileMaxColumns
	return (count + rows - 1) / rows
}

var (
	hsBarKeys = map[string]bool{"headset_battery_charge": true, "charge_slot_battery_charge": true,
		"left_bud_battery": true, "right_bud_battery": true, "case_battery_charge": true,
		"case_left_battery_charge": true, "case_right_battery_charge": true}
	hsChatmixKeys = []string{"media_mix", "chat_mix"}
)

// HeadsetTile is one status tile. The page translates: caption from Key, value
// from Type and Str (percentage → Str + "%", else status_values[Str]).
type HeadsetTile struct {
	Key  string `json:"key"`
	Type any    `json:"type"`
	Str  string `json:"str"`
	Icon string `json:"icon"`
	Bar  *int   `json:"bar"`
}

// HeadsetTilesResult is the status block of the Devices page.
type HeadsetTilesResult struct {
	HeadsetTilesResult []HeadsetTile `json:"tiles"`
	Columns            int           `json:"columns"`
	// ChatMix bar position (0-100), nil when the dial is not reported.
	ChatMix *int `json:"chatmix"`
	Visible bool `json:"visible"`
}

func hsTileIcon(key string) string {
	switch {
	case strings.Contains(key, "battery"):
		return "battery_icon.svg"
	case strings.Contains(key, "charging"):
		return "charging_icon.svg"
	case strings.HasPrefix(key, "bluetooth"):
		return "bluetooth_icon.svg"
	case strings.HasPrefix(key, "mic"):
		return "mic_icon.svg"
	case strings.HasSuffix(key, "power_status"):
		return "power_icon.svg"
	}
	return "headphone_icon.svg"
}

// HeadsetChatmixBarPosition is home_page.chatmix_percentages_to_bar_position.
func HeadsetChatmixBarPosition(channels, chat int) int {
	channels = min(max(channels, 0), 100)
	chat = min(max(chat, 0), 100)
	if chat <= channels {
		return int(math.RoundToEven(float64(chat) / 2))
	}
	return int(math.RoundToEven(100 - float64(channels)/2))
}

// HeadsetTiles computes the tiles for a GetStatus payload.
func HeadsetTiles(status any) HeadsetTilesResult {
	flat := &hsObj{vals: map[string]any{}}
	if st := hsAsObj(status); st != nil {
		for _, cat := range st.keys {
			c := hsAsObj(st.vals[cat])
			if c == nil {
				continue
			}
			for _, k := range c.keys {
				if e := hsAsObj(c.vals[k]); e != nil {
					flat.set(k, e)
				}
			}
		}
	}
	out := HeadsetTilesResult{HeadsetTilesResult: []HeadsetTile{}}
	var mix []int
	hasMix := true
	for _, k := range hsChatmixKeys {
		e, _ := flat.get(k)
		v, _ := hsAsObj(e).get("value")
		n, ok := hsInt(v)
		if !ok {
			hasMix = false
			break
		}
		mix = append(mix, n)
	}
	if hasMix {
		p := HeadsetChatmixBarPosition(mix[0], mix[1])
		out.ChatMix = &p
	}
	_, l := flat.get("left_bud_battery")
	_, r := flat.get("right_bud_battery")
	hasBuds := l || r
	for _, k := range flat.keys {
		if hasMix && (k == "media_mix" || k == "chat_mix") {
			continue
		}
		if hasBuds && k == "headset_battery_charge" {
			continue
		}
		e := hsAsObj(flat.vals[k])
		v, _ := e.get("value")
		typ, _ := e.get("type")
		t := HeadsetTile{Key: k, Type: typ, Str: hsStr(v), Icon: hsTileIcon(k)}
		if n, ok := hsInt(v); ok && hsBarKeys[k] {
			n = min(max(n, 0), 100)
			t.Bar = &n
		}
		out.HeadsetTilesResult = append(out.HeadsetTilesResult, t)
	}
	out.Columns = HeadsetTileColumns(len(out.HeadsetTilesResult))
	out.Visible = len(out.HeadsetTilesResult) > 0 || hasMix
	return out
}

// hsStatusKeyNames is settings_widget.status_key_names (sorted for stability).
func hsStatusKeyNames(status any) []string {
	seen := map[string]bool{}
	var out []string
	if st := hsAsObj(status); st != nil {
		for _, cat := range st.keys {
			if c := hsAsObj(st.vals[cat]); c != nil {
				for _, k := range c.keys {
					if !seen[k] {
						seen[k] = true
						out = append(out, k)
					}
				}
			}
		}
	}
	return out
}

// ── power (power_status.extract_power_status) ──────────────────────────────

// HeadsetPower is "on", "off" or "unknown".
func HeadsetPower(status any) string {
	st := hsAsObj(status)
	if st == nil {
		return "unknown"
	}
	for _, cat := range st.keys {
		c := hsAsObj(st.vals[cat])
		if c == nil {
			continue
		}
		p, ok := c.get("headset_power_status")
		if !ok {
			continue
		}
		po := hsAsObj(p)
		if po == nil {
			continue
		}
		v, _ := po.get("value")
		s, ok := v.(string)
		if !ok {
			return "unknown"
		}
		switch strings.ToLower(strings.TrimSpace(s)) {
		case "off", "offline":
			return "off"
		case "on", "online", "cable_charging":
			return "on"
		}
		return "unknown"
	}
	return "unknown"
}

// hsMarkMappingOrder adds "_values_mapping_order" (the keys of
// values_mapping as the profile lists them) to every setting config, since a
// JS object puts integer-like keys first in ascending order.
func hsMarkMappingOrder(settings *hsObj) {
	for _, sec := range []string{"settings_config", "dac_settings_config", "station_settings_config"} {
		v, _ := settings.get(sec)
		cfgs := hsAsObj(v)
		if cfgs == nil {
			continue
		}
		for _, name := range cfgs.keys {
			c := hsAsObj(cfgs.vals[name])
			if c == nil {
				continue
			}
			if m := hsAsObj(func() any { x, _ := c.get("values_mapping"); return x }()); m != nil {
				c.set("_values_mapping_order", append([]string{}, m.keys...))
			}
		}
	}
}

func init() {
	// headset.settings → GetSettings, with "_values_mapping_order" added to
	// each setting config (see hsMarkMappingOrder).
	Handle("headset.settings", func(s *Server, _ json.RawMessage) (any, error) {
		v, err := CallDaemon("Settings", "GetSettings", 5*time.Second)
		if err != nil {
			return nil, err
		}
		str, _ := v.(string)
		d, err := hsDecode([]byte(str))
		if err != nil {
			return nil, err
		}
		o := hsAsObj(d)
		if o == nil {
			return map[string]any{}, nil
		}
		hsMarkMappingOrder(o)
		return o, nil
	})
	// headset.cards {settings} → HeadsetCardsResult.
	Handle("headset.cards", func(s *Server, raw json.RawMessage) (any, error) {
		v, err := hsDecode(raw)
		if err != nil {
			return nil, err
		}
		set, _ := hsAsObj(v).get("settings")
		return HeadsetCards(set), nil
	})
	// headset.tiles {status} → HeadsetTilesResult + the status key names
	// (set_available_status_keys).
	Handle("headset.tiles", func(s *Server, raw json.RawMessage) (any, error) {
		v, err := hsDecode(raw)
		if err != nil {
			return nil, err
		}
		st, _ := hsAsObj(v).get("status")
		return map[string]any{"tiles": HeadsetTiles(st), "keys": hsStatusKeyNames(st)}, nil
	})
}
