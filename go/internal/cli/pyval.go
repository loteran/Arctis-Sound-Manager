package cli

import (
	"errors"
	"fmt"
	"io/fs"
	"math"
	"math/big"
	"os"
	"strconv"
	"strings"
	"syscall"

	"github.com/loteran/arctis-sound-manager/go/internal/pwconf"
	"github.com/loteran/arctis-sound-manager/go/internal/pyfmt"
)

// Python value helpers over pwconf's json.loads model (nil, bool, string,
// float64, pwconf.Int, []any, *pwconf.Object).

// pyRepr is repr(v).
func pyRepr(v any) string {
	switch x := v.(type) {
	case pwconf.Int:
		return intStr(x)
	case []any:
		parts := make([]string, len(x))
		for i, e := range x {
			parts[i] = pyRepr(e)
		}
		return "[" + strings.Join(parts, ", ") + "]"
	case *pwconf.Object:
		parts := make([]string, 0, x.Len())
		for _, k := range x.Keys {
			parts = append(parts, pyfmt.ReprString(k)+": "+pyRepr(x.M[k]))
		}
		return "{" + strings.Join(parts, ", ") + "}"
	}
	return pyfmt.Repr(v)
}

// pyStr is str(v).
func pyStr(v any) string {
	if s, ok := v.(string); ok {
		return s
	}
	return pyRepr(v)
}

func intStr(x pwconf.Int) string {
	s := string(x)
	if n, ok := new(big.Int).SetString(s, 10); ok {
		return n.String()
	}
	return s
}

// pyDumps is json.dumps(v) (", " / ": " separators, ensure_ascii).
func pyDumps(v any) string {
	var b strings.Builder
	dumpCompact(&b, v)
	return b.String()
}

func dumpCompact(b *strings.Builder, v any) {
	switch x := v.(type) {
	case nil:
		b.WriteString("null")
	case bool:
		if x {
			b.WriteString("true")
		} else {
			b.WriteString("false")
		}
	case pwconf.Int:
		b.WriteString(intStr(x))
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
			b.WriteString(pyfmt.Float(x))
		}
	case string:
		b.WriteString(pyfmt.JSONString(x))
	case []any:
		b.WriteByte('[')
		for i, e := range x {
			if i > 0 {
				b.WriteString(", ")
			}
			dumpCompact(b, e)
		}
		b.WriteByte(']')
	case *pwconf.Object:
		b.WriteByte('{')
		for i, k := range x.Keys {
			if i > 0 {
				b.WriteString(", ")
			}
			b.WriteString(pyfmt.JSONString(k))
			b.WriteString(": ")
			dumpCompact(b, x.M[k])
		}
		b.WriteByte('}')
	default:
		b.WriteString(pyfmt.Dumps(v))
	}
}

// pyTruthy is bool(v).
func pyTruthy(v any) bool { return pwconf.Truthy(v) }

func objGet(v any, k string) (any, bool) {
	o, ok := v.(*pwconf.Object)
	if !ok || o == nil {
		return nil, false
	}
	x, ok := o.M[k]
	return x, ok
}

func objGetDef(v any, k string, def any) any {
	if x, ok := objGet(v, k); ok {
		return x
	}
	return def
}

// pyInt returns v as a Python int (bool counts, as isinstance(v, int) does).
func pyIntOf(v any) (int64, bool) {
	switch x := v.(type) {
	case pwconf.Int:
		n, err := strconv.ParseInt(intStr(x), 10, 64)
		return n, err == nil
	case bool:
		if x {
			return 1, true
		}
		return 0, true
	case int:
		return int64(x), true
	}
	return 0, false
}

// pyFloatOf is float(v) for an int or float.
func pyFloatOf(v any) (float64, bool) {
	switch x := v.(type) {
	case float64:
		return x, true
	case pwconf.Int, bool, int:
		n, ok := pyIntOf(x)
		return float64(n), ok
	}
	return 0, false
}

// formatRight is format(v, '>N') for an int, float, str or bool.
func formatRight(v any, width int) string {
	s := pyStr(v)
	if b, ok := v.(bool); ok {
		s = "0"
		if b {
			s = "1"
		}
	}
	if l := rlen(s); l < width {
		return strings.Repeat(" ", width-l) + s
	}
	return s
}

// formatFixed is format(v, '>{sign}{width}.{prec}f').
func formatFixed(v any, width, prec int, sign bool) (string, error) {
	f, ok := pyFloatOf(v)
	if !ok {
		return "", fmt.Errorf("Unknown format code 'f' for object of type '%s'", pyTypeName(v))
	}
	var s string
	switch {
	case math.IsNaN(f):
		s = "nan"
		if sign {
			s = "+nan"
		}
	case math.IsInf(f, 0):
		s = "inf"
		if f < 0 {
			s = "-inf"
		} else if sign {
			s = "+inf"
		}
	default:
		if sign {
			s = strconv.FormatFloat(f, 'f', prec, 64)
			if !strings.HasPrefix(s, "-") {
				s = "+" + s
			}
		} else {
			s = strconv.FormatFloat(f, 'f', prec, 64)
		}
	}
	if l := rlen(s); l < width {
		s = strings.Repeat(" ", width-l) + s
	}
	return s, nil
}

func pyTypeName(v any) string {
	switch v.(type) {
	case nil:
		return "NoneType"
	case string:
		return "str"
	case []any:
		return "list"
	case *pwconf.Object:
		return "dict"
	case bool:
		return "bool"
	case pwconf.Int:
		return "int"
	case float64:
		return "float"
	}
	return "object"
}

// ── OSError text ────────────────────────────────────────────────────────────

func errnoOf(err error) (syscall.Errno, bool) {
	var en syscall.Errno
	if errors.As(err, &en) {
		return en, true
	}
	return 0, false
}

func pyErrClass(en syscall.Errno) string {
	switch en {
	case syscall.ENOENT:
		return "FileNotFoundError"
	case syscall.EACCES, syscall.EPERM:
		return "PermissionError"
	case syscall.EISDIR:
		return "IsADirectoryError"
	case syscall.ENOTDIR:
		return "NotADirectoryError"
	case syscall.EEXIST:
		return "FileExistsError"
	case syscall.ETIMEDOUT:
		return "TimeoutError"
	case syscall.ECONNREFUSED:
		return "ConnectionRefusedError"
	}
	return "OSError"
}

func strerror(en syscall.Errno) string {
	s := en.Error()
	if s == "" {
		return s
	}
	return strings.ToUpper(s[:1]) + s[1:]
}

// osErrRepr is repr(OSError).
func osErrRepr(err error) string {
	en, ok := errnoOf(err)
	if !ok {
		return "OSError(" + pyfmt.ReprString(err.Error()) + ")"
	}
	return fmt.Sprintf("%s(%d, %s)", pyErrClass(en), int(en), pyfmt.ReprString(strerror(en)))
}

// osErrStr is "ClassName: str(OSError)" — a traceback's last line.
func osErrLine(err error) string {
	en, ok := errnoOf(err)
	if !ok {
		return "Exception: " + err.Error()
	}
	s := fmt.Sprintf("%s: [Errno %d] %s", pyErrClass(en), int(en), strerror(en))
	var pe *fs.PathError
	if errors.As(err, &pe) {
		s += ": " + pyfmt.ReprString(pe.Path)
	}
	var le *os.LinkError
	if errors.As(err, &le) {
		s += ": " + pyfmt.ReprString(le.Old) + " -> " + pyfmt.ReprString(le.New)
	}
	return s
}

// ── pathlib ─────────────────────────────────────────────────────────────────

// pyPath is str(Path(s)): duplicate and trailing slashes and "." parts
// dropped ("" is ".", a leading "//" is kept).
func pyPath(s string) string {
	if s == "" {
		return "."
	}
	root := ""
	switch {
	case strings.HasPrefix(s, "//") && !strings.HasPrefix(s, "///"):
		root = "//"
	case strings.HasPrefix(s, "/"):
		root = "/"
	}
	var parts []string
	for _, p := range strings.Split(s, "/") {
		if p == "" || p == "." {
			continue
		}
		parts = append(parts, p)
	}
	out := root + strings.Join(parts, "/")
	if out == "" {
		return "."
	}
	return out
}

// pyIntBase0 is int(s, 0).
func pyIntBase0(s string) (int, bool) {
	s = pyfmt.Strip(s)
	neg := false
	if s != "" && (s[0] == '+' || s[0] == '-') {
		neg = s[0] == '-'
		s = s[1:]
	}
	base := 10
	if len(s) >= 2 && s[0] == '0' {
		switch s[1] {
		case 'x', 'X':
			base = 16
		case 'o', 'O':
			base = 8
		case 'b', 'B':
			base = 2
		}
		if base != 10 {
			s = s[2:]
			if strings.HasPrefix(s, "_") {
				s = s[1:]
			}
		}
	}
	if s == "" || s[0] == '_' || s[len(s)-1] == '_' || strings.Contains(s, "__") {
		return 0, false
	}
	digits := strings.ReplaceAll(s, "_", "")
	if strings.ContainsAny(digits, "+- ") {
		return 0, false
	}
	if base == 10 && len(digits) > 1 && digits[0] == '0' && strings.Trim(digits, "0") != "" {
		return 0, false // leading zeros are not allowed in base 0
	}
	n, err := strconv.ParseInt(digits, base, 64)
	if err != nil {
		return 0, false
	}
	if neg {
		n = -n
	}
	return int(n), true
}
