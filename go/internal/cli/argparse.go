package cli

// A port of the parts of Python 3.14's argparse that asm-cli uses: option
// and positional matching (the 'O'/'A' pattern machine, abbreviations,
// --opt=value, -oVALUE, '--'), sub-parsers, store / store_true / help
// actions, typed values, the HelpFormatter (wrapping, colour theme) and the
// exact error and usage messages. Kept as close to the Python source as Go
// allows, so its quirks come along.

import (
	"fmt"
	"regexp"
	"strings"
	"sync"

	"github.com/loteran/arctis-sound-manager/go/internal/pyfmt"
)

type suppressT struct{}

// suppress is argparse.SUPPRESS.
var suppress = suppressT{}

const (
	nargsOptional  = "?"
	nargsZeroMore  = "*"
	nargsOneMore   = "+"
	nargsParser    = "A..."
	nargsRemainder = "..."
)

const unrecognizedKey = "_unrecognized_args"

type actionKind int

const (
	kindStore actionKind = iota
	kindStoreTrue
	kindHelp
	kindParsers
	kindPseudo
)

// argType is an add_argument(type=...) callable; name is its __name__.
type argType struct {
	name string
	fn   func(string) (any, error)
}

type action struct {
	kind     actionKind
	opts     []string
	dest     string // "" with destSuppress
	destSupp bool
	nargs    any // nil (None), int, or one of the nargs* strings
	constV   any
	def      any // suppress for SUPPRESS
	typ      *argType
	required bool
	help     *string
	metavar  *string

	// parsers action
	progPrefix string
	subs       map[string]*argParser
	subNames   []string
	choiceActs []*action
}

func (a *action) hasChoices() bool { return a.kind == kindParsers }

type argGroup struct {
	title   string
	actions []*action
}

type argParser struct {
	prog        string
	description *string
	actions     []*action
	optMap      map[string]*action
	optOrder    []string
	positionals *argGroup
	optionals   *argGroup
	groups      []*argGroup
}

func strp(s string) *string { return &s }

func newArgParser(prog string, description *string) *argParser {
	p := &argParser{prog: prog, description: description, optMap: map[string]*action{}}
	p.positionals = &argGroup{title: "positional arguments"}
	p.optionals = &argGroup{title: "options"}
	p.groups = []*argGroup{p.positionals, p.optionals}
	p.addAction(&action{kind: kindHelp, opts: []string{"-h", "--help"}, destSupp: true,
		def: suppress, nargs: 0, help: strp("show this help message and exit")})
	return p
}

func (p *argParser) addAction(a *action) *action {
	p.actions = append(p.actions, a)
	for _, o := range a.opts {
		if _, ok := p.optMap[o]; !ok {
			p.optOrder = append(p.optOrder, o)
		}
		p.optMap[o] = a
	}
	if len(a.opts) > 0 {
		p.optionals.actions = append(p.optionals.actions, a)
	} else {
		p.positionals.actions = append(p.positionals.actions, a)
	}
	return a
}

// optDest is _get_optional_kwargs' dest inference.
func optDest(opts []string) string {
	src := opts[0]
	for _, o := range opts {
		if len(o) > 1 && o[1] == '-' {
			src = o
			break
		}
	}
	return strings.ReplaceAll(strings.TrimLeft(src, "-"), "-", "_")
}

// addOption is add_argument('-x', '--xx', ...) for a store action.
func (p *argParser) addOption(opts []string, typ *argType, def any, help *string) *action {
	return p.addAction(&action{kind: kindStore, opts: opts, dest: optDest(opts), def: def, typ: typ, help: help})
}

// addFlag is add_argument(..., action='store_true').
func (p *argParser) addFlag(opts []string, help *string) *action {
	return p.addAction(&action{kind: kindStoreTrue, opts: opts, dest: optDest(opts), nargs: 0,
		constV: true, def: false, help: help})
}

// addPositional is add_argument('name', nargs=..., metavar=..., help=...).
func (p *argParser) addPositional(dest string, nargs any, metavar, help *string) *action {
	req := true
	switch nargs {
	case nargsOptional, nargsZeroMore, nargsRemainder:
		req = false
	}
	return p.addAction(&action{kind: kindStore, dest: dest, nargs: nargs, required: req,
		metavar: metavar, help: help})
}

// addSubparsers is add_subparsers(dest=..., required=True).
func (p *argParser) addSubparsers(dest string, required bool) *action {
	// prog: the usage of this parser's positionals so far, without "usage:".
	f := newHelpFormatter(p.prog, 80, false)
	var pos []*action
	for _, a := range p.actions {
		if len(a.opts) == 0 {
			pos = append(pos, a)
		}
	}
	f.addUsage(pos, "")
	prog := strings.TrimSpace(f.formatHelp())
	a := &action{kind: kindParsers, dest: dest, nargs: nargsParser, required: required,
		progPrefix: prog, subs: map[string]*argParser{}}
	return p.addAction(a)
}

// addParser is _SubParsersAction.add_parser(name, help=...).
func (a *action) addParser(name string, help *string, description *string) *argParser {
	sub := newArgParser(a.progPrefix+" "+name, description)
	if help != nil {
		a.choiceActs = append(a.choiceActs, &action{kind: kindPseudo, dest: name, metavar: strp(name), help: help})
	}
	a.subs[name] = sub
	a.subNames = append(a.subNames, name)
	return sub
}

// ── errors / exiting ─────────────────────────────────────────────────────────

type exitPanic struct{ code int }

type argError struct {
	name *string
	msg  string
}

func (e argError) String() string {
	if e.name == nil {
		return e.msg
	}
	return "argument " + *e.name + ": " + e.msg
}

func actionName(a *action) *string {
	if a == nil {
		return nil
	}
	if len(a.opts) > 0 {
		return strp(strings.Join(a.opts, "/"))
	}
	if a.metavar != nil {
		return strp(*a.metavar)
	}
	if !a.destSupp {
		return strp(a.dest)
	}
	if a.hasChoices() {
		return strp("{" + strings.Join(a.subNames, ",") + "}")
	}
	return nil
}

func throw(a *action, msg string) { panic(argError{name: actionName(a), msg: msg}) }

func (p *argParser) error(r *runCtx, msg string) {
	p.printUsage(r, r.env.Stderr)
	fmt.Fprintf(r.env.Stderr, "%s: error: %s\n", p.prog, msg)
	panic(exitPanic{2})
}

// ── parsing ─────────────────────────────────────────────────────────────────

func (p *argParser) parseArgs(r *runCtx, args []string) map[string]any {
	ns, extras := p.parseKnownArgs(r, args, map[string]any{})
	if len(extras) > 0 {
		p.error(r, "unrecognized arguments: "+strings.Join(extras, " "))
	}
	return ns
}

func (p *argParser) parseKnownArgs(r *runCtx, args []string, ns map[string]any) (map[string]any, []string) {
	for _, a := range p.actions {
		if !a.destSupp {
			if _, ok := ns[a.dest]; !ok && a.def != suppress {
				ns[a.dest] = a.def
			}
		}
	}
	var extras []string
	func() {
		defer func() {
			if v := recover(); v != nil {
				if ae, ok := v.(argError); ok {
					p.error(r, ae.String())
				}
				panic(v)
			}
		}()
		extras = p.parseKnown(r, args, ns)
	}()
	if u, ok := ns[unrecognizedKey]; ok {
		extras = append(extras, u.([]string)...)
		delete(ns, unrecognizedKey)
	}
	return ns, extras
}

type optTuple struct {
	act         *action
	optStr      string
	sep         *string
	explicitArg *string
}

var negNumRE = regexp.MustCompile(`^-\.?\d`)

func (p *argParser) parseOptional(s string) []optTuple {
	if s == "" || s[0] != '-' {
		return nil
	}
	if a, ok := p.optMap[s]; ok {
		return []optTuple{{a, s, nil, nil}}
	}
	if len([]rune(s)) == 1 {
		return nil
	}
	if o, arg, found := strings.Cut(s, "="); found {
		if a, ok := p.optMap[o]; ok {
			return []optTuple{{a, o, strp("="), strp(arg)}}
		}
	}
	if t := p.getOptionTuples(s); len(t) > 0 {
		return t
	}
	if negNumRE.MatchString(s) {
		// no option of ours looks like a negative number
		return nil
	}
	if strings.Contains(s, " ") {
		return nil
	}
	return []optTuple{{nil, s, nil, nil}}
}

func (p *argParser) getOptionTuples(s string) []optTuple {
	var out []optTuple
	rs := []rune(s)
	if rs[0] == '-' && rs[1] == '-' {
		prefix, arg, found := strings.Cut(s, "=")
		var sep, ea *string
		if found {
			sep, ea = strp("="), strp(arg)
		}
		for _, o := range p.optOrder {
			if strings.HasPrefix(o, prefix) {
				out = append(out, optTuple{p.optMap[o], o, sep, ea})
			}
		}
	} else {
		prefix, arg, found := strings.Cut(s, "=")
		var sep, ea *string
		if found {
			sep, ea = strp("="), strp(arg)
		}
		short := string(rs[:2])
		shortArg := string(rs[2:])
		for _, o := range p.optOrder {
			if o == short {
				out = append(out, optTuple{p.optMap[o], o, strp(""), strp(shortArg)})
			} else if strings.HasPrefix(o, prefix) {
				out = append(out, optTuple{p.optMap[o], o, sep, ea})
			}
		}
	}
	return out
}

var reCache sync.Map

func reMatch(pattern, s string) []int {
	v, ok := reCache.Load(pattern)
	if !ok {
		v = regexp.MustCompile(`^(?:` + pattern + `)`)
		reCache.Store(pattern, v)
	}
	return v.(*regexp.Regexp).FindStringSubmatchIndex(s)
}

func nargsPattern(a *action) string {
	opt := len(a.opts) > 0
	pick := func(o, p string) string {
		if opt {
			return o
		}
		return p
	}
	switch n := a.nargs.(type) {
	case nil:
		return pick(`([A])`, `(-*A-*)`)
	case int:
		if opt {
			return fmt.Sprintf(`([AO]{%d})`, n)
		}
		return fmt.Sprintf(`((?:-*A){%d}-*)`, n)
	case string:
		switch n {
		case nargsOptional:
			return pick(`(A?)`, `(-*A?-*)`)
		case nargsZeroMore:
			return pick(`(A*)`, `(-*[A-]*)`)
		case nargsOneMore:
			return pick(`(A+)`, `(-*A[A-]*)`)
		case nargsRemainder:
			return pick(`([AO]*)`, `(.*)`)
		case nargsParser:
			return pick(`(A[AO]*)`, `(-*A[-AO]*)`)
		}
	}
	panic("bad nargs")
}

func (p *argParser) matchArgument(a *action, pattern string) int {
	m := reMatch(nargsPattern(a), pattern)
	if m == nil {
		var msg string
		switch n := a.nargs.(type) {
		case nil:
			msg = "expected one argument"
		case int:
			if n == 1 {
				msg = "expected 1 argument"
			} else {
				msg = fmt.Sprintf("expected %d arguments", n)
			}
		case string:
			switch n {
			case nargsOptional:
				msg = "expected at most one argument"
			case nargsOneMore:
				msg = "expected at least one argument"
			default:
				msg = fmt.Sprintf("expected %s arguments", n)
			}
		}
		throw(a, msg)
	}
	return m[3] - m[2]
}

func (p *argParser) matchArgumentsPartial(acts []*action, pattern string) []int {
	for i := len(acts); i > 0; i-- {
		var pat strings.Builder
		for _, a := range acts[:i] {
			pat.WriteString(nargsPattern(a))
		}
		m := reMatch(pat.String(), pattern)
		if m != nil {
			var res []int
			for g := 1; g <= i; g++ {
				res = append(res, m[2*g+1]-m[2*g])
			}
			if m[1] < len(pattern) && pattern[m[1]] == 'O' {
				for len(res) > 0 && res[len(res)-1] == 0 {
					res = res[:len(res)-1]
				}
			}
			return res
		}
	}
	return nil
}

func (p *argParser) getValue(a *action, s string) any {
	if a.typ == nil {
		return s
	}
	v, err := a.typ.fn(s)
	if err != nil {
		throw(a, fmt.Sprintf("invalid %s value: %s", a.typ.name, pyfmt.ReprString(s)))
	}
	return v
}

func (p *argParser) checkValue(a *action, v any) {
	if !a.hasChoices() {
		return
	}
	s, _ := v.(string)
	if _, ok := a.subs[s]; ok {
		return
	}
	var ch []string
	for _, n := range a.subNames {
		ch = append(ch, pyfmt.ReprString(n))
	}
	throw(a, fmt.Sprintf("invalid choice: %s (choose from %s)", pyfmt.ReprString(s), strings.Join(ch, ", ")))
}

func (p *argParser) getValues(a *action, strs []string) any {
	if len(strs) == 0 && a.nargs == nargsOptional {
		var v any
		if len(a.opts) > 0 {
			v = a.constV
		} else {
			v = a.def
		}
		if s, ok := v.(string); ok {
			v = p.getValue(a, s)
		}
		return v
	}
	if len(strs) == 0 && a.nargs == nargsZeroMore && len(a.opts) == 0 {
		if a.def != nil {
			return a.def
		}
		return []string{}
	}
	if len(strs) == 1 && (a.nargs == nil || a.nargs == nargsOptional) {
		v := p.getValue(a, strs[0])
		p.checkValue(a, v)
		return v
	}
	if a.nargs == nargsRemainder {
		return p.convertAll(a, strs)
	}
	if a.nargs == nargsParser {
		v := p.convertAll(a, strs)
		p.checkValue(a, v[0])
		return v
	}
	v := p.convertAll(a, strs)
	for _, x := range v {
		p.checkValue(a, x)
	}
	return v
}

func (p *argParser) convertAll(a *action, strs []string) []any {
	out := make([]any, len(strs))
	for i, s := range strs {
		out[i] = p.getValue(a, s)
	}
	return out
}

func (p *argParser) takeAction(r *runCtx, ns map[string]any, a *action, strs []string) {
	vals := p.getValues(a, strs)
	switch a.kind {
	case kindStore:
		if l, ok := vals.([]any); ok {
			ss := make([]string, len(l))
			for i, x := range l {
				ss[i], _ = x.(string)
			}
			ns[a.dest] = ss
		} else {
			ns[a.dest] = vals
		}
	case kindStoreTrue:
		ns[a.dest] = a.constV
	case kindHelp:
		p.printHelp(r, r.env.Stdout)
		panic(exitPanic{0})
	case kindParsers:
		l := vals.([]any)
		name := l[0].(string)
		if !a.destSupp {
			ns[a.dest] = name
		}
		sub := a.subs[name]
		rest := make([]string, 0, len(l)-1)
		for _, x := range l[1:] {
			rest = append(rest, x.(string))
		}
		subns, extra := sub.parseKnownArgs(r, rest, map[string]any{})
		for k, v := range subns {
			ns[k] = v
		}
		if len(extra) > 0 {
			u, _ := ns[unrecognizedKey].([]string)
			ns[unrecognizedKey] = append(u, extra...)
		}
	}
}

func removeFirst(xs []string, s string) []string {
	for i, x := range xs {
		if x == s {
			return append(xs[:i:i], xs[i+1:]...)
		}
	}
	return xs
}

func (p *argParser) parseKnown(r *runCtx, argStrings []string, ns map[string]any) []string {
	optIdx := map[int][]optTuple{}
	var pat strings.Builder
	for i := 0; i < len(argStrings); i++ {
		s := argStrings[i]
		if s == "--" {
			pat.WriteByte('-')
			for i++; i < len(argStrings); i++ {
				pat.WriteByte('A')
			}
			break
		}
		if t := p.parseOptional(s); t == nil {
			pat.WriteByte('A')
		} else {
			optIdx[i] = t
			pat.WriteByte('O')
		}
	}
	pattern := pat.String()

	seen := map[*action]bool{}
	take := func(a *action, strs []string) {
		seen[a] = true
		p.takeAction(r, ns, a, strs)
	}

	var extras []string

	consumeOptional := func(start int) int {
		tuples := optIdx[start]
		if len(tuples) > 1 {
			var names []string
			for _, t := range tuples {
				names = append(names, t.optStr)
			}
			panic(argError{msg: fmt.Sprintf("ambiguous option: %s could match %s", argStrings[start], strings.Join(names, ", "))})
		}
		t := tuples[0]
		a, optStr, sep, explicit := t.act, t.optStr, t.sep, t.explicitArg
		type pending struct {
			a    *action
			args []string
		}
		var todo []pending
		var stop int
		for {
			if a == nil {
				extras = append(extras, argStrings[start])
				return start + 1
			}
			if explicit != nil {
				count := p.matchArgument(a, "A")
				ors := []rune(optStr)
				if count == 0 && ors[1] != '-' && *explicit != "" {
					if (sep != nil && *sep != "") || []rune(*explicit)[0] == '-' {
						throw(a, "ignored explicit argument "+pyfmt.ReprString(*explicit))
					}
					todo = append(todo, pending{a, nil})
					er := []rune(*explicit)
					optStr = string(ors[0]) + string(er[0])
					if na, ok := p.optMap[optStr]; ok {
						a = na
						rest := string(er[1:])
						switch {
						case rest == "":
							sep, explicit = nil, nil
						case rest[0] == '=':
							sep, explicit = strp("="), strp(rest[1:])
						default:
							sep, explicit = strp(""), strp(rest)
						}
					} else {
						extras = append(extras, string(ors[0])+*explicit)
						stop = start + 1
						break
					}
				} else if count == 1 {
					stop = start + 1
					todo = append(todo, pending{a, []string{*explicit}})
					break
				} else {
					throw(a, "ignored explicit argument "+pyfmt.ReprString(*explicit))
				}
			} else {
				s := start + 1
				count := p.matchArgument(a, pattern[s:])
				stop = s + count
				todo = append(todo, pending{a, append([]string(nil), argStrings[s:stop]...)})
				break
			}
		}
		for _, t := range todo {
			take(t.a, t.args)
		}
		return stop
	}

	var positionals []*action
	for _, a := range p.actions {
		if len(a.opts) == 0 {
			positionals = append(positionals, a)
		}
	}

	consumePositionals := func(start int) int {
		counts := p.matchArgumentsPartial(positionals, pattern[start:])
		for i, count := range counts {
			a := positionals[i]
			args := append([]string(nil), argStrings[start:start+count]...)
			if a.nargs == nargsParser {
				if pattern[start] == '-' {
					args = removeFirst(args, "--")
				}
			} else if a.nargs != nargsRemainder {
				if strings.Contains(pattern[start:start+count], "-") {
					args = removeFirst(args, "--")
				}
			}
			start += count
			take(a, args)
		}
		positionals = positionals[len(counts):]
		return start
	}

	start := 0
	maxOpt := -1
	for i := range optIdx {
		if i > maxOpt {
			maxOpt = i
		}
	}
	for start <= maxOpt {
		next := start
		for next <= maxOpt {
			if _, ok := optIdx[next]; ok {
				break
			}
			next++
		}
		if start != next {
			end := consumePositionals(start)
			if end > start {
				start = end
				continue
			}
			start = end
		}
		if _, ok := optIdx[start]; !ok {
			extras = append(extras, argStrings[start:next]...)
			start = next
		}
		start = consumeOptional(start)
	}
	stop := consumePositionals(start)
	extras = append(extras, argStrings[stop:]...)

	var required []string
	for _, a := range p.actions {
		if seen[a] {
			continue
		}
		if a.required {
			required = append(required, *actionName(a))
		}
	}
	if len(required) > 0 {
		panic(argError{msg: "the following arguments are required: " + strings.Join(required, ", ")})
	}
	return extras
}

// ── help ────────────────────────────────────────────────────────────────────

func (p *argParser) formatter(r *runCtx) *helpFormatter {
	return newHelpFormatter(p.prog, r.termWidth(), r.canColorize())
}

func (p *argParser) formatUsage(r *runCtx) string {
	f := p.formatter(r)
	f.addUsage(p.actions, "usage: ")
	return f.formatHelp()
}

func (p *argParser) formatHelp(r *runCtx) string {
	f := p.formatter(r)
	f.addUsage(p.actions, "usage: ")
	f.addText(p.description)
	for _, g := range p.groups {
		f.startSection(g.title)
		f.addArguments(g.actions)
		f.endSection()
	}
	return f.formatHelp()
}

func (p *argParser) printUsage(r *runCtx, w interface{ Write([]byte) (int, error) }) {
	if s := p.formatUsage(r); s != "" {
		_, _ = w.Write([]byte(s))
	}
}

func (p *argParser) printHelp(r *runCtx, w interface{ Write([]byte) (int, error) }) {
	if s := p.formatHelp(r); s != "" {
		_, _ = w.Write([]byte(s))
	}
}
