package server

// Python-faithful JSON for the Equalizer page's state files: every file the
// Python GUI writes with json.dumps is written here byte-for-byte the same
// (key order kept, ints distinct from floats, ensure_ascii, indent).

import (
	"encoding/json"
	"math"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"unicode/utf8"

	"github.com/loteran/arctis-sound-manager/go/internal/device"
	"github.com/loteran/arctis-sound-manager/go/internal/pwconf"
	"github.com/loteran/arctis-sound-manager/go/internal/pyfmt"
)

// pyDumpOpts mirrors json.dumps' keyword arguments.
type pyDumpOpts struct {
	Indent  int  // 0 = None
	NoASCII bool // ensure_ascii=False
	Tight   bool // separators=(",", ":")
}

// pyDumps is json.dumps for the shapes a state file holds: nil, bool, int,
// pwconf.Int, float64, string, []any, []string, *pwconf.Object.
func pyDumps(v any, o pyDumpOpts) string {
	var b strings.Builder
	pyDump(&b, v, o, 0)
	return b.String()
}

func pyDump(b *strings.Builder, v any, o pyDumpOpts, level int) {
	itemSep, keySep := ", ", ": "
	if o.Tight {
		itemSep, keySep = ",", ":"
	}
	if o.Indent > 0 {
		itemSep = ","
	}
	nl := func(l int) {
		if o.Indent > 0 {
			b.WriteByte('\n')
			b.WriteString(strings.Repeat(" ", o.Indent*l))
		}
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
	case int:
		b.WriteString(strconv.Itoa(x))
	case int64:
		b.WriteString(strconv.FormatInt(x, 10))
	case pwconf.Int:
		b.WriteString(pyIntText(x))
	case float64:
		switch {
		case math.IsNaN(x):
			b.WriteString("NaN")
		case math.IsInf(x, 1):
			b.WriteString("Infinity")
		case math.IsInf(x, -1):
			b.WriteString("-Infinity")
		default:
			b.WriteString(pyfmt.Float(x))
		}
	case string:
		pyDumpString(b, x, !o.NoASCII)
	case []string:
		l := make([]any, len(x))
		for i, s := range x {
			l[i] = s
		}
		pyDump(b, l, o, level)
	case []any:
		if len(x) == 0 {
			b.WriteString("[]")
			return
		}
		b.WriteByte('[')
		for i, e := range x {
			if i > 0 {
				b.WriteString(itemSep)
			}
			nl(level + 1)
			pyDump(b, e, o, level+1)
		}
		nl(level)
		b.WriteByte(']')
	case *pwconf.Object:
		if x.Len() == 0 {
			b.WriteString("{}")
			return
		}
		b.WriteByte('{')
		for i, k := range x.Keys {
			if i > 0 {
				b.WriteString(itemSep)
			}
			nl(level + 1)
			pyDumpString(b, k, !o.NoASCII)
			b.WriteString(keySep)
			pyDump(b, x.M[k], o, level+1)
		}
		nl(level)
		b.WriteByte('}')
	default:
		raw, _ := json.Marshal(x)
		b.Write(raw)
	}
}

func pyIntText(x pwconf.Int) string {
	if n, err := strconv.ParseInt(string(x), 10, 64); err == nil {
		return strconv.FormatInt(n, 10)
	}
	return string(x)
}

func pyDumpString(b *strings.Builder, s string, ascii bool) {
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
			switch {
			case r < 0x20:
				b.WriteString(`\u00` + hex2(int(r)))
			case ascii && r > 0x7e:
				if r >= 0x10000 {
					r -= 0x10000
					b.WriteString(`\u` + hex4(0xd800+int(r>>10)) + `\u` + hex4(0xdc00+int(r&0x3ff)))
				} else {
					b.WriteString(`\u` + hex4(int(r)))
				}
			default:
				b.WriteRune(r)
			}
		}
	}
	b.WriteByte('"')
}

func hex2(n int) string {
	return strings.Repeat("0", 2-len(strconv.FormatInt(int64(n), 16))) + strconv.FormatInt(int64(n), 16)
}
func hex4(n int) string {
	h := strconv.FormatInt(int64(n), 16)
	return strings.Repeat("0", 4-len(h)) + h
}

// ── loading ─────────────────────────────────────────────────────────────────

// pyLoadFile is json.loads(path.read_text()); err on a missing file or bad JSON.
func pyLoadFile(path string) (any, error) {
	raw, err := os.ReadFile(path)
	if err != nil {
		return nil, err
	}
	return pwconf.JSONLoads(string(raw))
}

// pyLoadObject is pyLoadFile when the result must be a dict.
func pyLoadObject(path string) (*pwconf.Object, bool) {
	v, err := pyLoadFile(path)
	if err != nil {
		return nil, false
	}
	o, ok := v.(*pwconf.Object)
	return o, ok
}

func writeText(path, text string) error {
	return device.AtomicWrite(path, []byte(text)) // the daemon reads these files too
}

func mkdirFor(path string) { _ = os.MkdirAll(filepath.Dir(path), 0o755) }

// ── Python value helpers ───────────────────────────────────────────────────

// pyFloat is float(v); ok=false on TypeError/ValueError.
func pyFloat(v any) (float64, bool) {
	switch x := v.(type) {
	case float64:
		return x, true
	case pwconf.Int:
		f, err := strconv.ParseFloat(string(x), 64)
		if err != nil {
			if ne, ok := err.(*strconv.NumError); ok && ne.Err == strconv.ErrRange {
				return f, true
			}
			return 0, false
		}
		return f, true
	case int:
		return float64(x), true
	case bool:
		if x {
			return 1, true
		}
		return 0, true
	case string:
		return pyfmt.ParseFloat(x)
	}
	return 0, false
}

// pyIntOf is int(v) for the numeric shapes (floats truncated).
func pyIntOf(v any) (int, bool) {
	switch x := v.(type) {
	case pwconf.Int:
		n, err := strconv.Atoi(string(x))
		return n, err == nil
	case float64:
		if math.IsNaN(x) || math.IsInf(x, 0) {
			return 0, false
		}
		return int(x), true
	case int:
		return x, true
	case bool:
		if x {
			return 1, true
		}
		return 0, true
	case string:
		n, ok := pyfmt.Int(x)
		return n, ok
	}
	return 0, false
}

// pyRound is round(x, nd) (correctly rounded, like CPython).
func pyRound(x float64, nd int) float64 {
	if math.IsNaN(x) || math.IsInf(x, 0) {
		return x
	}
	f, _ := strconv.ParseFloat(strconv.FormatFloat(x, 'f', nd, 64), 64)
	return f
}

// pyRound0 is round(x) → int (banker's rounding).
func pyRound0(x float64) int { return int(math.RoundToEven(x)) }

// jsVal turns a decoded JSON value (pwconf types) into what encoding/json
// sends to the page.
func jsVal(v any) any {
	switch x := v.(type) {
	case pwconf.Int:
		if n, err := strconv.ParseInt(string(x), 10, 64); err == nil {
			return n
		}
		f, _ := strconv.ParseFloat(string(x), 64)
		return f
	case float64:
		if math.IsNaN(x) || math.IsInf(x, 0) {
			return nil
		}
		return x
	case []any:
		out := make([]any, len(x))
		for i, e := range x {
			out[i] = jsVal(e)
		}
		return out
	case *pwconf.Object:
		return jsObj(x)
	}
	return v
}

// jsObject keeps key order when marshalled.
type jsObject struct{ o *pwconf.Object }

func jsObj(o *pwconf.Object) jsObject { return jsObject{o} }

func (j jsObject) MarshalJSON() ([]byte, error) {
	var b strings.Builder
	b.WriteByte('{')
	if j.o != nil {
		for i, k := range j.o.Keys {
			if i > 0 {
				b.WriteByte(',')
			}
			kb, _ := json.Marshal(k)
			b.Write(kb)
			b.WriteByte(':')
			vb, err := json.Marshal(jsVal(j.o.M[k]))
			if err != nil {
				return nil, err
			}
			b.Write(vb)
		}
	}
	b.WriteByte('}')
	return []byte(b.String()), nil
}

// objDelete is dict.pop(k, None).
func objDelete(o *pwconf.Object, k string) {
	if o == nil {
		return
	}
	if _, ok := o.M[k]; !ok {
		return
	}
	delete(o.M, k)
	for i, x := range o.Keys {
		if x == k {
			o.Keys = append(o.Keys[:i:i], o.Keys[i+1:]...)
			break
		}
	}
}

// objCopy is dict(o) (shallow).
func objCopy(o *pwconf.Object) *pwconf.Object {
	n := pwconf.NewObject()
	if o != nil {
		for _, k := range o.Keys {
			n.Set(k, o.M[k])
		}
	}
	return n
}

// objMerge is {**a, **b}.
func objMerge(a, b *pwconf.Object) *pwconf.Object {
	n := objCopy(a)
	if b != nil {
		for _, k := range b.Keys {
			n.Set(k, b.M[k])
		}
	}
	return n
}

// pyEqual is Python == for decoded JSON values (1 == 1.0, dict order-free).
func pyEqual(a, b any) bool {
	fa, aNum := numVal(a)
	fb, bNum := numVal(b)
	if aNum && bNum {
		return fa == fb
	}
	switch x := a.(type) {
	case nil:
		return b == nil
	case string:
		y, ok := b.(string)
		return ok && x == y
	case []any:
		y, ok := b.([]any)
		if !ok || len(x) != len(y) {
			return false
		}
		for i := range x {
			if !pyEqual(x[i], y[i]) {
				return false
			}
		}
		return true
	case *pwconf.Object:
		y, ok := b.(*pwconf.Object)
		if !ok || x.Len() != y.Len() {
			return false
		}
		for _, k := range x.Keys {
			yv, ok := y.M[k]
			if !ok || !pyEqual(x.M[k], yv) {
				return false
			}
		}
		return true
	}
	return false
}

func numVal(v any) (float64, bool) {
	switch v.(type) {
	case float64, pwconf.Int, int, bool:
		return pyFloat(v)
	}
	return 0, false
}

// fromJS converts a value decoded by encoding/json (page → server) into the
// pwconf shapes; integral numbers become float64 unless asInt.
func fromJS(v any) any {
	switch x := v.(type) {
	case []any:
		out := make([]any, len(x))
		for i, e := range x {
			out[i] = fromJS(e)
		}
		return out
	case map[string]any:
		o := pwconf.NewObject()
		for k, e := range x {
			o.Set(k, fromJS(e))
		}
		return o
	}
	return v
}
