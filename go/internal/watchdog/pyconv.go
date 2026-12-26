package watchdog

import (
	"encoding/json"
	"math"
	"strconv"
	"strings"
	"unicode"
)

// pyTruthy is Python's bool() of a settings / pw-dump value.
func pyTruthy(v any) bool {
	switch x := v.(type) {
	case nil:
		return false
	case bool:
		return x
	case string:
		return x != ""
	case int:
		return x != 0
	case int64:
		return x != 0
	case float64:
		return x != 0
	case json.Number:
		f, err := x.Float64()
		return err != nil || f != 0
	case []any:
		return len(x) > 0
	case map[string]any:
		return len(x) > 0
	}
	return true
}

// pyIntOf is `int(v or 0)`; ok is false where Python raises TypeError or
// ValueError (an int(inf) OverflowError is treated the same way).
func pyIntOf(v any) (int64, bool) {
	if !pyTruthy(v) {
		return 0, true
	}
	switch x := v.(type) {
	case bool:
		return 1, true // truthy
	case int:
		return int64(x), true
	case int64:
		return x, true
	case float64:
		if math.IsNaN(x) || math.IsInf(x, 0) {
			return 0, false
		}
		return int64(x), true
	case json.Number:
		if n, err := x.Int64(); err == nil {
			return n, true
		}
		f, err := x.Float64()
		if err != nil || math.IsInf(f, 0) {
			return 0, false
		}
		return int64(f), true
	case string:
		return pyParseInt(x, 10)
	}
	return 0, false
}

// pyNum is a numeric view of a scalar for Python == between ints/floats/bools.
func pyNum(v any) (float64, bool) {
	switch x := v.(type) {
	case bool:
		if x {
			return 1, true
		}
		return 0, true
	case int:
		return float64(x), true
	case int64:
		return float64(x), true
	case float64:
		return x, true
	case json.Number:
		f, err := x.Float64()
		return f, err == nil
	}
	return 0, false
}

// pyEq is Python's == for the scalar node ids the watchdog compares.
func pyEq(a, b any) bool {
	if a == nil || b == nil {
		return a == nil && b == nil
	}
	if fa, ok := pyNum(a); ok {
		fb, ok := pyNum(b)
		return ok && fa == fb
	}
	sa, oka := a.(string)
	sb, okb := b.(string)
	return oka && okb && sa == sb
}

// pyParseInt is int(s, base) for base 10 or 16: surrounding whitespace, a
// sign, single underscores between digits and (base 16) a 0x prefix.
func pyParseInt(s string, base int) (int64, bool) {
	s = strings.TrimFunc(s, unicode.IsSpace)
	neg := false
	if s != "" && (s[0] == '+' || s[0] == '-') {
		neg = s[0] == '-'
		s = s[1:]
	}
	if base == 16 && len(s) > 2 && s[0] == '0' && (s[1] == 'x' || s[1] == 'X') {
		s = s[2:]
		if s != "" && s[0] == '_' {
			s = s[1:]
		}
	}
	if s == "" || s[0] == '_' || s[len(s)-1] == '_' || strings.Contains(s, "__") {
		return 0, false
	}
	s = strings.ReplaceAll(s, "_", "")
	for _, r := range s {
		if !(r >= '0' && r <= '9' || base == 16 && (r >= 'a' && r <= 'f' || r >= 'A' && r <= 'F')) {
			return 0, false
		}
	}
	n, err := strconv.ParseInt(s, base, 64)
	if err != nil {
		return 0, false
	}
	if neg {
		n = -n
	}
	return n, true
}
