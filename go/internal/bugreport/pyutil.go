package bugreport

import (
	"errors"
	"fmt"
	"io/fs"
	"strconv"
	"strings"
	"syscall"
	"unicode/utf8"

	"github.com/loteran/arctis-sound-manager/go/internal/pwconf"
	"github.com/loteran/arctis-sound-manager/go/internal/pyfmt"
)

func itoa(n int) string { return strconv.Itoa(n) }

var strip = pyfmt.Strip
var splitlines = pyfmt.Splitlines

// pyStr is str(v) for a json.loads value (pwconf types).
func pyStr(v any) string {
	if s, ok := v.(string); ok {
		return s
	}
	return pyRepr(v)
}

// pyRepr is repr(v) for a json.loads value (pwconf types).
func pyRepr(v any) string {
	switch x := v.(type) {
	case nil:
		return "None"
	case bool:
		if x {
			return "True"
		}
		return "False"
	case pwconf.Int:
		s := strings.TrimLeft(string(x), "+")
		if strings.Trim(s, "-0") == "" {
			return "0"
		}
		return s
	case float64:
		return pyfmt.Float(x)
	case string:
		return pyfmt.ReprString(x)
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

// reprList is repr(list_of_str).
func reprList(xs []string) string {
	parts := make([]string, len(xs))
	for i, s := range xs {
		parts[i] = pyfmt.ReprString(s)
	}
	return "[" + strings.Join(parts, ", ") + "]"
}

// ljust / rjust are format(s, '<n') / format(s, '>n') (code points).
func ljust(s string, n int) string {
	if c := utf8.RuneCountInString(s); c < n {
		return s + strings.Repeat(" ", n-c)
	}
	return s
}

func rjust(s string, n int) string {
	if c := utf8.RuneCountInString(s); c < n {
		return strings.Repeat(" ", n-c) + s
	}
	return s
}

// head is s[:n] and tail is s[-n:] (code points).
func head(s string, n int) string {
	r := []rune(s)
	if len(r) <= n {
		return s
	}
	return string(r[:n])
}

func tail(s string, n int) string {
	r := []rune(s)
	if len(r) <= n {
		return s
	}
	return string(r[len(r)-n:])
}

func lastN[T any](xs []T, n int) []T {
	if len(xs) > n {
		return xs[len(xs)-n:]
	}
	return xs
}

// ── OSError text ───────────────────────────────────────────────────────────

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
	}
	return "OSError"
}

// strerror is C strerror (Go's errno strings are lower-cased).
func strerror(en syscall.Errno) string {
	s := en.Error()
	if s == "" {
		return s
	}
	return strings.ToUpper(s[:1]) + s[1:]
}

// errStr is str(OSError): "[Errno 2] No such file or directory: '/x'".
func errStr(err error) string {
	en, ok := errnoOf(err)
	if !ok {
		return err.Error()
	}
	s := fmt.Sprintf("[Errno %d] %s", int(en), strerror(en))
	var pe *fs.PathError
	if errors.As(err, &pe) {
		s += ": " + pyfmt.ReprString(pe.Path)
	}
	return s
}

// errRepr is repr(OSError): "FileNotFoundError(2, 'No such file or directory')".
func errRepr(err error) string {
	en, ok := errnoOf(err)
	if !ok {
		return "OSError(" + pyfmt.ReprString(err.Error()) + ")"
	}
	return fmt.Sprintf("%s(%d, %s)", pyErrClass(en), int(en), pyfmt.ReprString(strerror(en)))
}

// octMode is oct(mode & 0o777).
func octMode(m uint32) string {
	return "0o" + strconv.FormatUint(uint64(m&0o777), 8)
}

// filemode is stat.filemode(st_mode).
func filemode(m uint32) string {
	var b [10]byte
	switch m & syscall.S_IFMT {
	case syscall.S_IFLNK:
		b[0] = 'l'
	case syscall.S_IFSOCK:
		b[0] = 's'
	case syscall.S_IFREG:
		b[0] = '-'
	case syscall.S_IFBLK:
		b[0] = 'b'
	case syscall.S_IFDIR:
		b[0] = 'd'
	case syscall.S_IFCHR:
		b[0] = 'c'
	case syscall.S_IFIFO:
		b[0] = 'p'
	default:
		b[0] = '?'
	}
	bit := func(i int, mask uint32, c byte) {
		if m&mask != 0 {
			b[i] = c
		} else {
			b[i] = '-'
		}
	}
	bit(1, 0o400, 'r')
	bit(2, 0o200, 'w')
	bit(4, 0o040, 'r')
	bit(5, 0o020, 'w')
	bit(7, 0o004, 'r')
	bit(8, 0o002, 'w')
	x := func(i int, xmask, smask uint32, s, S byte) {
		switch {
		case m&smask != 0 && m&xmask != 0:
			b[i] = s
		case m&smask != 0:
			b[i] = S
		case m&xmask != 0:
			b[i] = 'x'
		default:
			b[i] = '-'
		}
	}
	x(3, 0o100, syscall.S_ISUID, 's', 'S')
	x(6, 0o010, syscall.S_ISGID, 's', 'S')
	x(9, 0o001, syscall.S_ISVTX, 't', 'T')
	return string(b[:])
}

// quote is urllib.parse.quote(s) (safe='/').
func quote(s string) string {
	var b strings.Builder
	for i := 0; i < len(s); i++ {
		c := s[i]
		if c >= 'A' && c <= 'Z' || c >= 'a' && c <= 'z' || c >= '0' && c <= '9' ||
			c == '_' || c == '.' || c == '-' || c == '~' || c == '/' {
			b.WriteByte(c)
		} else {
			fmt.Fprintf(&b, "%%%02X", c)
		}
	}
	return b.String()
}

// isDigits is str.isdigit() for the ASCII case sysfs writes.
func isDigits(s string) bool {
	if s == "" {
		return false
	}
	for _, r := range s {
		if r < '0' || r > '9' {
			return false
		}
	}
	return true
}

// pyInt is int(str) (base 10, whitespace allowed).
func pyInt(s string) (int, bool) { return pyfmt.Int(s) }
