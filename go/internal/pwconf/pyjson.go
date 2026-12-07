package pwconf

import (
	"errors"
	"fmt"
	"math"
	"strconv"
	"strings"
	"unicode/utf16"
	"unicode/utf8"
)

// A JSON value as Python's json module sees it, so state files round-trip
// byte-for-byte with what the Python wrote: objects keep key order, and
// integers stay distinct from floats.
//
//	nil, bool, string, float64 (Python float), Int (Python int),
//	[]any (list), *Object (dict)
type Int string // decimal digits, as written

// Object is an insertion-ordered dict.
type Object struct {
	Keys []string
	M    map[string]any
}

func NewObject() *Object { return &Object{M: map[string]any{}} }

// Set inserts or replaces (an existing key keeps its position, like dict).
func (o *Object) Set(k string, v any) *Object {
	if _, ok := o.M[k]; !ok {
		o.Keys = append(o.Keys, k)
	}
	o.M[k] = v
	return o
}

// Get is dict.get(k, def).
func (o *Object) Get(k string, def any) any {
	if o == nil {
		return def
	}
	if v, ok := o.M[k]; ok {
		return v
	}
	return def
}

func (o *Object) Len() int {
	if o == nil {
		return 0
	}
	return len(o.Keys)
}

// Truthy is Python's bool(v).
func Truthy(v any) bool {
	switch x := v.(type) {
	case nil:
		return false
	case bool:
		return x
	case Int:
		return strings.Trim(string(x), "-0") != ""
	case float64:
		return x != 0
	case string:
		return x != ""
	case []any:
		return len(x) > 0
	case *Object:
		return x.Len() > 0
	}
	return true
}

var errType = errors.New("TypeError")

// pyFloatOf is Python's float(v).
func pyFloatOf(v any) (float64, error) {
	switch x := v.(type) {
	case float64:
		return x, nil
	case Int:
		f, err := strconv.ParseFloat(string(x), 64)
		if err != nil && !errors.Is(err, strconv.ErrRange) {
			return 0, err
		}
		return f, nil
	case bool:
		if x {
			return 1, nil
		}
		return 0, nil
	case string:
		return pyParseFloatStr(x)
	}
	return 0, errType
}

func pyParseFloatStr(s string) (float64, error) {
	s = pyStrip(s)
	low := strings.ToLower(strings.TrimLeft(s, "+-"))
	switch low {
	case "inf", "infinity", "nan":
		f, _ := strconv.ParseFloat(s, 64)
		return f, nil
	}
	if strings.Contains(low, "0x") || s == "" {
		return 0, errType
	}
	if strings.Contains(s, "_") {
		for i := 0; i < len(s); i++ {
			if s[i] == '_' && (i == 0 || i == len(s)-1 || !isDigit(s[i-1]) || !isDigit(s[i+1])) {
				return 0, errType
			}
		}
		s = strings.ReplaceAll(s, "_", "")
	}
	for i := 0; i < len(s); i++ {
		c := s[i]
		if !(isDigit(c) || c == '.' || c == 'e' || c == 'E' || c == '+' || c == '-') {
			return 0, errType
		}
	}
	f, err := strconv.ParseFloat(s, 64)
	if err != nil && !errors.Is(err, strconv.ErrRange) {
		return 0, err
	}
	return f, nil
}

func isDigit(c byte) bool { return c >= '0' && c <= '9' }

// pyIntOf is Python's int(v) (saturating at int64 range).
func pyIntOf(v any) (int, error) {
	switch x := v.(type) {
	case Int:
		return parseIntSat(string(x))
	case bool:
		if x {
			return 1, nil
		}
		return 0, nil
	case float64:
		if math.IsNaN(x) || math.IsInf(x, 0) {
			return 0, errType
		}
		t := math.Trunc(x)
		if t > math.MaxInt64/2 {
			return math.MaxInt64 / 2, nil
		}
		if t < math.MinInt64/2 {
			return math.MinInt64 / 2, nil
		}
		return int(t), nil
	case string:
		s := pyStrip(x)
		if strings.Contains(s, "_") {
			s = strings.ReplaceAll(s, "_", "")
		}
		body := strings.TrimLeft(s, "+-")
		if body == "" || len(s)-len(body) > 1 {
			return 0, errType
		}
		for i := 0; i < len(body); i++ {
			if !isDigit(body[i]) {
				return 0, errType
			}
		}
		return parseIntSat(s)
	}
	return 0, errType
}

func parseIntSat(s string) (int, error) {
	n, err := strconv.ParseInt(s, 10, 64)
	if err != nil {
		if errors.Is(err, strconv.ErrRange) {
			if strings.HasPrefix(s, "-") {
				return math.MinInt64 / 2, nil
			}
			return math.MaxInt64 / 2, nil
		}
		return 0, err
	}
	return int(n), nil
}

// pyStrOf is Python's str(v) for the scalar shapes a state file holds.
func pyStrOf(v any) string {
	switch x := v.(type) {
	case nil:
		return "None"
	case bool:
		if x {
			return "True"
		}
		return "False"
	case Int:
		return normInt(x)
	case float64:
		return pyRepr(x)
	case string:
		return x
	}
	return fmt.Sprint(v)
}

func normInt(x Int) string {
	s := string(x)
	if strings.Trim(s, "-0") == "" {
		return "0"
	}
	return s
}

// ── loads ────────────────────────────────────────────────────────────────

// JSONLoads is json.loads (NaN/Infinity accepted, strict strings).
func JSONLoads(s string) (any, error) {
	p := &jparser{s: s}
	p.ws()
	v, err := p.value()
	if err != nil {
		return nil, err
	}
	p.ws()
	if p.i != len(p.s) {
		return nil, errors.New("Extra data")
	}
	return v, nil
}

type jparser struct {
	s string
	i int
}

var errJSON = errors.New("invalid JSON")

func (p *jparser) ws() {
	for p.i < len(p.s) {
		switch p.s[p.i] {
		case ' ', '\t', '\n', '\r':
			p.i++
		default:
			return
		}
	}
}

func (p *jparser) lit(w string) bool {
	if strings.HasPrefix(p.s[p.i:], w) {
		p.i += len(w)
		return true
	}
	return false
}

func (p *jparser) value() (any, error) {
	if p.i >= len(p.s) {
		return nil, errJSON
	}
	switch c := p.s[p.i]; {
	case c == '{':
		p.i++
		o := NewObject()
		p.ws()
		if p.lit("}") {
			return o, nil
		}
		for {
			p.ws()
			if p.i >= len(p.s) || p.s[p.i] != '"' {
				return nil, errJSON
			}
			k, err := p.str()
			if err != nil {
				return nil, err
			}
			p.ws()
			if !p.lit(":") {
				return nil, errJSON
			}
			p.ws()
			v, err := p.value()
			if err != nil {
				return nil, err
			}
			o.Set(k, v)
			p.ws()
			if p.lit(",") {
				continue
			}
			if p.lit("}") {
				return o, nil
			}
			return nil, errJSON
		}
	case c == '[':
		p.i++
		l := []any{}
		p.ws()
		if p.lit("]") {
			return l, nil
		}
		for {
			p.ws()
			v, err := p.value()
			if err != nil {
				return nil, err
			}
			l = append(l, v)
			p.ws()
			if p.lit(",") {
				continue
			}
			if p.lit("]") {
				return l, nil
			}
			return nil, errJSON
		}
	case c == '"':
		return p.str()
	case p.lit("null"):
		return nil, nil
	case p.lit("true"):
		return true, nil
	case p.lit("false"):
		return false, nil
	case p.lit("NaN"):
		return math.NaN(), nil
	case p.lit("Infinity"):
		return math.Inf(1), nil
	case p.lit("-Infinity"):
		return math.Inf(-1), nil
	}
	return p.number()
}

func (p *jparser) number() (any, error) {
	start := p.i
	if p.i < len(p.s) && p.s[p.i] == '-' {
		p.i++
	}
	ds := p.i
	if p.i < len(p.s) && p.s[p.i] == '0' {
		p.i++
	} else {
		for p.i < len(p.s) && isDigit(p.s[p.i]) {
			p.i++
		}
	}
	if p.i == ds {
		return nil, errJSON
	}
	isFloat := false
	if p.i+1 < len(p.s) && p.s[p.i] == '.' && isDigit(p.s[p.i+1]) {
		isFloat = true
		p.i++
		for p.i < len(p.s) && isDigit(p.s[p.i]) {
			p.i++
		}
	}
	if p.i < len(p.s) && (p.s[p.i] == 'e' || p.s[p.i] == 'E') {
		j := p.i + 1
		if j < len(p.s) && (p.s[j] == '+' || p.s[j] == '-') {
			j++
		}
		if j < len(p.s) && isDigit(p.s[j]) {
			isFloat = true
			for j < len(p.s) && isDigit(p.s[j]) {
				j++
			}
			p.i = j
		}
	}
	text := p.s[start:p.i]
	if !isFloat {
		return Int(text), nil
	}
	f, err := strconv.ParseFloat(text, 64)
	if err != nil && !errors.Is(err, strconv.ErrRange) {
		return nil, err
	}
	return f, nil
}

func (p *jparser) str() (string, error) {
	p.i++ // opening quote
	var b strings.Builder
	for {
		if p.i >= len(p.s) {
			return "", errJSON
		}
		c := p.s[p.i]
		switch {
		case c == '"':
			p.i++
			return b.String(), nil
		case c < 0x20:
			return "", errJSON
		case c == '\\':
			if p.i+1 >= len(p.s) {
				return "", errJSON
			}
			e := p.s[p.i+1]
			p.i += 2
			switch e {
			case '"', '\\', '/':
				b.WriteByte(e)
			case 'b':
				b.WriteByte('\b')
			case 'f':
				b.WriteByte('\f')
			case 'n':
				b.WriteByte('\n')
			case 'r':
				b.WriteByte('\r')
			case 't':
				b.WriteByte('\t')
			case 'u':
				r, ok := p.hex4()
				if !ok {
					return "", errJSON
				}
				if utf16.IsSurrogate(r) && r < 0xdc00 && strings.HasPrefix(p.s[p.i:], "\\u") {
					save := p.i
					p.i += 2
					if r2, ok := p.hex4(); ok && r2 >= 0xdc00 && r2 <= 0xdfff {
						r = utf16.DecodeRune(r, r2)
					} else {
						p.i = save
					}
				}
				b.WriteRune(r)
			default:
				return "", errJSON
			}
		default:
			b.WriteByte(c)
			p.i++
		}
	}
}

func (p *jparser) hex4() (rune, bool) {
	if p.i+4 > len(p.s) {
		return 0, false
	}
	n, err := strconv.ParseUint(p.s[p.i:p.i+4], 16, 32)
	if err != nil {
		return 0, false
	}
	p.i += 4
	return rune(n), true
}

// ── dumps ────────────────────────────────────────────────────────────────

// JSONDumpsIndent2 is json.dumps(v, indent=2) (ensure_ascii, allow_nan).
func JSONDumpsIndent2(v any) string {
	var b strings.Builder
	dumpJSON(&b, v, 0)
	return b.String()
}

func dumpJSON(b *strings.Builder, v any, level int) {
	nl := func(l int) {
		b.WriteByte('\n')
		b.WriteString(strings.Repeat("  ", l))
	}
	switch x := v.(type) {
	case nil:
		b.WriteString("null")
	case bool:
		if x {
			b.WriteString("true")
		} else {
			b.WriteString("false")
		}
	case Int:
		b.WriteString(normInt(x))
	case int:
		b.WriteString(strconv.Itoa(x))
	case float64:
		switch {
		case math.IsNaN(x):
			b.WriteString("NaN")
		case math.IsInf(x, 1):
			b.WriteString("Infinity")
		case math.IsInf(x, -1):
			b.WriteString("-Infinity")
		default:
			b.WriteString(pyRepr(x))
		}
	case string:
		dumpJSONString(b, x)
	case []string:
		l := make([]any, len(x))
		for i, s := range x {
			l[i] = s
		}
		dumpJSON(b, l, level)
	case []any:
		if len(x) == 0 {
			b.WriteString("[]")
			return
		}
		b.WriteByte('[')
		for i, e := range x {
			if i > 0 {
				b.WriteByte(',')
			}
			nl(level + 1)
			dumpJSON(b, e, level+1)
		}
		nl(level)
		b.WriteByte(']')
	case *Object:
		if x.Len() == 0 {
			b.WriteString("{}")
			return
		}
		b.WriteByte('{')
		for i, k := range x.Keys {
			if i > 0 {
				b.WriteByte(',')
			}
			nl(level + 1)
			dumpJSONString(b, k)
			b.WriteString(": ")
			dumpJSON(b, x.M[k], level+1)
		}
		nl(level)
		b.WriteByte('}')
	default:
		panic(fmt.Sprintf("pyjson: cannot dump %T", v))
	}
}

func dumpJSONString(b *strings.Builder, s string) {
	b.WriteByte('"')
	for i := 0; i < len(s); {
		r, size := utf8.DecodeRuneInString(s[i:])
		i += size
		switch r {
		case '"':
			b.WriteString(`\"`)
		case '\\':
			b.WriteString(`\\`)
		case '\n':
			b.WriteString(`\n`)
		case '\r':
			b.WriteString(`\r`)
		case '\t':
			b.WriteString(`\t`)
		case '\b':
			b.WriteString(`\b`)
		case '\f':
			b.WriteString(`\f`)
		default:
			if r < 0x20 || r > 0x7e {
				if r > 0xffff {
					r1, r2 := utf16.EncodeRune(r)
					fmt.Fprintf(b, `\u%04x\u%04x`, r1, r2)
				} else {
					fmt.Fprintf(b, `\u%04x`, r)
				}
			} else {
				b.WriteRune(r)
			}
		}
	}
	b.WriteByte('"')
}
