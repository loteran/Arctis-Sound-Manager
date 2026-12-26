package cli

import (
	"fmt"
	"strings"

	"github.com/loteran/arctis-sound-manager/go/internal/pyfmt"
)

// pyJSONError is the message of the json.JSONDecodeError json.loads(s) raises
// ("Expecting value: line 1 column 1 (char 0)"), or "" when Python's json
// accepts s. It follows CPython's C scanner (_json.c) only as far as needed to
// name the same error at the same position.
func pyJSONError(s string) string {
	rs := []rune(s)
	msg, pos := jsonCheck(rs)
	if msg == "" {
		return ""
	}
	line, last := 1, -1
	for i, r := range rs[:pos] {
		if r == '\n' {
			line++
			last = i
		}
	}
	col := pos - last
	return fmt.Sprintf("%s: line %d column %d (char %d)", msg, line, col, pos)
}

// pyJSONDecodeRepr is repr(json.JSONDecodeError) for s.
func pyJSONDecodeRepr(s string) string {
	m := pyJSONError(s)
	if m == "" {
		m = "Expecting value: line 1 column 1 (char 0)"
	}
	return "JSONDecodeError(" + pyfmt.ReprString(m) + ")"
}

type jsonErr struct {
	msg string
	pos int
}

// stopIter is the scanner's StopIteration: no value starts at pos.
type stopIter struct{ pos int }

func jsonCheck(rs []rune) (msg string, pos int) {
	if len(rs) > 0 && rs[0] == '\uFEFF' {
		return "Unexpected UTF-8 BOM (decode using utf-8-sig)", 0
	}
	defer func() {
		if v := recover(); v != nil {
			switch e := v.(type) {
			case jsonErr:
				msg, pos = e.msg, e.pos
			case stopIter:
				msg, pos = "Expecting value", e.pos
			default:
				panic(v)
			}
		}
	}()
	sc := &jscan{rs: rs}
	i := sc.ws(0)
	end := sc.value(i)
	end = sc.ws(end)
	if end != len(rs) {
		return "Extra data", end
	}
	return "", 0
}

type jscan struct{ rs []rune }

func (s *jscan) ws(i int) int {
	for i < len(s.rs) && (s.rs[i] == ' ' || s.rs[i] == '\t' || s.rs[i] == '\n' || s.rs[i] == '\r') {
		i++
	}
	return i
}

func (s *jscan) has(i int, lit string) bool {
	l := []rune(lit)
	if i+len(l) > len(s.rs) {
		return false
	}
	return string(s.rs[i:i+len(l)]) == lit
}

func isDigit(r rune) bool { return r >= '0' && r <= '9' }

func isHex(r rune) bool {
	return isDigit(r) || (r >= 'a' && r <= 'f') || (r >= 'A' && r <= 'F')
}

// value is scan_once: the index after the value starting at i.
func (s *jscan) value(i int) int {
	if i >= len(s.rs) {
		panic(stopIter{i})
	}
	switch c := s.rs[i]; {
	case c == '"':
		return s.str(i + 1)
	case c == '{':
		return s.object(i + 1)
	case c == '[':
		return s.array(i + 1)
	case c == 'n' && s.has(i, "null"):
		return i + 4
	case c == 't' && s.has(i, "true"):
		return i + 4
	case c == 'f' && s.has(i, "false"):
		return i + 5
	case c == 'N' && s.has(i, "NaN"):
		return i + 3
	case c == 'I' && s.has(i, "Infinity"):
		return i + 8
	case c == '-' && s.has(i, "-Infinity"):
		return i + 9
	}
	return s.number(i)
}

func (s *jscan) number(start int) int {
	i := start
	n := len(s.rs)
	if i < n && s.rs[i] == '-' {
		i++
	}
	switch {
	case i < n && s.rs[i] >= '1' && s.rs[i] <= '9':
		for i < n && isDigit(s.rs[i]) {
			i++
		}
	case i < n && s.rs[i] == '0':
		i++
	default:
		panic(stopIter{start})
	}
	if i+1 < n && s.rs[i] == '.' && isDigit(s.rs[i+1]) {
		i += 2
		for i < n && isDigit(s.rs[i]) {
			i++
		}
	}
	if i < n && (s.rs[i] == 'e' || s.rs[i] == 'E') {
		j := i + 1
		if j < n && (s.rs[j] == '+' || s.rs[j] == '-') {
			j++
		}
		if j < n && isDigit(s.rs[j]) {
			for j < n && isDigit(s.rs[j]) {
				j++
			}
			i = j
		}
	}
	return i
}

// str is scanstring: begin is just past the opening quote.
func (s *jscan) str(begin int) int {
	n := len(s.rs)
	i := begin
	for {
		for i < n && s.rs[i] != '"' && s.rs[i] != '\\' {
			if s.rs[i] < 0x20 {
				panic(jsonErr{"Invalid control character at", i})
			}
			i++
		}
		if i >= n {
			panic(jsonErr{"Unterminated string starting at", begin - 1})
		}
		if s.rs[i] == '"' {
			return i + 1
		}
		i++ // the backslash
		if i >= n {
			panic(jsonErr{"Unterminated string starting at", begin - 1})
		}
		if s.rs[i] != 'u' {
			if !strings.ContainsRune(`"\/bfnrt`, s.rs[i]) {
				panic(jsonErr{`Invalid \escape`, i - 1})
			}
			i++
			continue
		}
		u := i
		i++
		if i+4 > n {
			panic(jsonErr{`Invalid \uXXXX escape`, u})
		}
		var c rune
		for k := 0; k < 4; k++ {
			if !isHex(s.rs[i+k]) {
				panic(jsonErr{`Invalid \uXXXX escape`, u})
			}
			c = c<<4 | hexVal(s.rs[i+k])
		}
		i += 4
		if c >= 0xd800 && c <= 0xdbff && i+6 <= n && s.rs[i] == '\\' && s.rs[i+1] == 'u' {
			u2 := i + 1
			for k := 0; k < 4; k++ {
				if !isHex(s.rs[i+2+k]) {
					panic(jsonErr{`Invalid \uXXXX escape`, u2})
				}
			}
			var c2 rune
			for k := 0; k < 4; k++ {
				c2 = c2<<4 | hexVal(s.rs[i+2+k])
			}
			if c2 >= 0xdc00 && c2 <= 0xdfff {
				i += 6
			}
		}
	}
}

func hexVal(r rune) rune {
	switch {
	case isDigit(r):
		return r - '0'
	case r >= 'a' && r <= 'f':
		return r - 'a' + 10
	}
	return r - 'A' + 10
}

func (s *jscan) object(i int) int {
	n := len(s.rs)
	i = s.ws(i)
	if i < n && s.rs[i] == '}' {
		return i + 1
	}
	for {
		if i >= n || s.rs[i] != '"' {
			panic(jsonErr{"Expecting property name enclosed in double quotes", i})
		}
		i = s.ws(s.str(i + 1))
		if i >= n || s.rs[i] != ':' {
			panic(jsonErr{"Expecting ':' delimiter", i})
		}
		i = s.ws(s.value(s.ws(i + 1)))
		if i < n && s.rs[i] == '}' {
			return i + 1
		}
		if i >= n || s.rs[i] != ',' {
			panic(jsonErr{"Expecting ',' delimiter", i})
		}
		comma := i
		i = s.ws(i + 1)
		if i < n && s.rs[i] == '}' {
			panic(jsonErr{"Illegal trailing comma before end of object", comma})
		}
	}
}

func (s *jscan) array(i int) int {
	n := len(s.rs)
	i = s.ws(i)
	if i < n && s.rs[i] == ']' {
		return i + 1
	}
	for {
		i = s.ws(s.value(i))
		if i < n && s.rs[i] == ']' {
			return i + 1
		}
		if i >= n || s.rs[i] != ',' {
			panic(jsonErr{"Expecting ',' delimiter", i})
		}
		comma := i
		i = s.ws(i + 1)
		if i < n && s.rs[i] == ']' {
			panic(jsonErr{"Illegal trailing comma before end of array", comma})
		}
	}
}
