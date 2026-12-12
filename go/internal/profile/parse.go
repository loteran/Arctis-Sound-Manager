package profile

import "fmt"

// StatusValues extracts the mapped fields of one reply frame, or nil when no
// mapping claims it. Matching follows the Python daemon: starts_with is
// compared as a hex prefix, so 0xb0 matches b0 .. and 0x01b0 matches 01 b0 ..
// A value is an int (a byte) or a string (an if_connected label).
func (s *Status) StatusValues(frame []byte) map[string]any {
	var out map[string]any
	for _, m := range s.ResponseMapping {
		if !m.matches(frame) {
			continue
		}
		if out == nil {
			out = map[string]any{}
		}
		for name, off := range m.Fields {
			if off >= 0 && off < len(frame) {
				out[name] = int(frame[off])
			}
		}
		for name, d := range m.Derived {
			if d.Op == "if_connected" {
				if v, ok := ifConnected(d.Spec, frame); ok {
					out[name] = v
				}
				continue
			}
			var vals []int
			for _, o := range d.Offsets {
				if o >= 0 && o < len(frame) {
					vals = append(vals, int(frame[o]))
				}
			}
			if len(vals) == 0 {
				continue
			}
			v := vals[0]
			for _, x := range vals[1:] {
				if (d.Op == "max" && x > v) || (d.Op == "min" && x < v) {
					v = x
				}
			}
			out[name] = v
		}
	}
	return out
}

func ifConnected(spec map[string]any, raw []byte) (any, bool) {
	vs, ss := ints(spec["value"]), ints(spec["status"])
	conn := num(spec["connected"])
	n := len(raw)
	var vals []int
	for i := 0; i < len(vs) && i < len(ss); i++ {
		if vs[i] < n && ss[i] < n && int(raw[ss[i]]) == conn {
			vals = append(vals, int(raw[vs[i]]))
		}
	}
	if len(vals) == 0 {
		o, ok := spec["otherwise"]
		return o, ok && o != nil
	}
	r := vals[0]
	max := str(spec["reduce"]) == "max"
	for _, x := range vals[1:] {
		if (max && x > r) || (!max && x < r) {
			r = x
		}
	}
	return r, true
}

func (m ResponseMapping) matches(frame []byte) bool {
	if m.StartsWith == nil {
		return true
	}
	prefix := fmt.Sprintf("%02x", *m.StartsWith)
	if len(prefix)%2 != 0 {
		prefix = "0" + prefix
	}
	hex := fmt.Sprintf("%x", frame)
	return len(hex) >= len(prefix) && hex[:len(prefix)] == prefix
}

// Parse turns one raw status value into what the GUI shows, with the same
// rules as status_parser_fn.py.
func (p Parser) Parse(value int) any {
	switch p.Type {
	case "percentage":
		return percentage(p.PercMin, p.PercMax, value, p.RoundTo)
	case "signed_percentage":
		if value >= 128 {
			value -= 256
		}
		return percentage(p.PercMin, p.PercMax, value, 0)
	case "on_off":
		if value == p.On {
			return "on"
		}
		return "off"
	case "int_str_mapping", "int_int_mapping":
		if v, ok := p.Values[value]; ok {
			return v
		}
		return nil
	}
	return value
}

func percentage(min, max, value, roundTo int) int {
	if max == min {
		return 0
	}
	if max < min {
		value = min - value
		min, max = max, min
	}
	r := floorDiv((value-min)*100, max-min)
	if roundTo > 1 {
		r = floorDiv(r+roundTo/2, roundTo) * roundTo
	}
	if r < 0 {
		r = 0
	}
	if r > 100 {
		r = 100
	}
	return r
}

// floorDiv matches Python's //, which rounds towards negative infinity.
func floorDiv(a, b int) int {
	q := a / b
	if (a%b != 0) && ((a < 0) != (b < 0)) {
		q--
	}
	return q
}

// ParseAll applies the profile's status_parse to every raw value; values with
// no parser pass through unchanged.
func (p *Profile) ParseAll(raw map[string]any) map[string]any {
	out := make(map[string]any, len(raw))
	for k, v := range raw {
		n, isInt := v.(int)
		if pr, ok := p.StatusParse[k]; ok && isInt {
			out[k] = pr.Parse(n)
		} else {
			out[k] = v
		}
	}
	return out
}
