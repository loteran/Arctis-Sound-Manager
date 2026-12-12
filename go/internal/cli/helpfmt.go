package cli

import (
	"regexp"
	"strings"

	"github.com/loteran/arctis-sound-manager/go/internal/pyfmt"
)

// argparse.HelpFormatter with _colorize's default Argparse theme.

type theme struct {
	usage, prog, progExtra, heading, sumLong, sumShort, sumLabel, sumAction,
	long, short, label, action, reset string
}

var colorTheme = theme{
	usage: "\x1b[1;34m", prog: "\x1b[1;35m", progExtra: "\x1b[35m", heading: "\x1b[1;34m",
	sumLong: "\x1b[36m", sumShort: "\x1b[32m", sumLabel: "\x1b[33m", sumAction: "\x1b[32m",
	long: "\x1b[1;36m", short: "\x1b[1;32m", label: "\x1b[1;33m", action: "\x1b[1;32m",
	reset: "\x1b[0m",
}

var ansiRE = regexp.MustCompile("\x1b\\[[0-9;]*m")

type fmtSection struct {
	parent  *fmtSection
	heading *string
	items   []func() string
}

type helpFormatter struct {
	prog          string
	indentInc     int
	maxHelpPos    int
	width         int
	curIndent     int
	actionMaxLen  int
	root, current *fmtSection
	t             theme
	color         bool
}

func newHelpFormatter(prog string, width int, color bool) *helpFormatter {
	f := &helpFormatter{prog: prog, indentInc: 2, width: width, color: color}
	f.maxHelpPos = min(24, max(width-20, f.indentInc*2))
	f.root = &fmtSection{}
	f.current = f.root
	if color {
		f.t = colorTheme
	}
	return f
}

func rlen(s string) int { return len([]rune(s)) }

func (f *helpFormatter) decolor(s string) string {
	if !f.color {
		return s
	}
	return ansiRE.ReplaceAllString(s, "")
}

func (f *helpFormatter) indent() { f.curIndent += f.indentInc }
func (f *helpFormatter) dedent() { f.curIndent -= f.indentInc }

func (f *helpFormatter) sectionHelp(s *fmtSection) string {
	if s.parent != nil {
		f.indent()
	}
	var parts []string
	for _, it := range s.items {
		parts = append(parts, it())
	}
	itemHelp := strings.Join(parts, "")
	if s.parent != nil {
		f.dedent()
	}
	if itemHelp == "" {
		return ""
	}
	heading := ""
	if s.heading != nil {
		heading = strings.Repeat(" ", f.curIndent) + f.t.heading + *s.heading + ":" + f.t.reset + "\n"
	}
	return "\n" + heading + itemHelp + "\n"
}

func (f *helpFormatter) startSection(heading string) {
	f.indent()
	s := &fmtSection{parent: f.current, heading: &heading}
	f.current.items = append(f.current.items, func() string { return f.sectionHelp(s) })
	f.current = s
}

func (f *helpFormatter) endSection() {
	f.current = f.current.parent
	f.dedent()
}

func (f *helpFormatter) addText(text *string) {
	if text != nil {
		t := *text
		f.current.items = append(f.current.items, func() string { return f.formatText(t) })
	}
}

func (f *helpFormatter) addUsage(actions []*action, prefix string) {
	f.current.items = append(f.current.items, func() string { return f.formatUsage(actions, prefix) })
}

func (f *helpFormatter) addArgument(a *action) {
	inv := []int{rlen(f.decolor(f.invocation(a))) + f.curIndent}
	if a.kind == kindParsers {
		f.indent()
		for _, sa := range a.choiceActs {
			inv = append(inv, rlen(f.decolor(f.invocation(sa)))+f.curIndent)
		}
		f.dedent()
	}
	for _, l := range inv {
		f.actionMaxLen = max(f.actionMaxLen, l)
	}
	f.current.items = append(f.current.items, func() string { return f.formatAction(a) })
}

func (f *helpFormatter) addArguments(actions []*action) {
	for _, a := range actions {
		f.addArgument(a)
	}
}

var longBreakRE = regexp.MustCompile(`\n\n\n+`)

func (f *helpFormatter) formatHelp() string {
	h := f.sectionHelp(f.root)
	if h != "" {
		h = longBreakRE.ReplaceAllString(h, "\n\n")
		h = strings.Trim(h, "\n") + "\n"
	}
	return h
}

func (f *helpFormatter) formatUsage(actions []*action, prefix string) string {
	t := f.t
	var usage string
	if len(actions) == 0 {
		usage = t.prog + f.prog + t.reset
	} else {
		prog := f.prog
		parts, posStart := f.usageParts(actions)
		all := []string{}
		for _, s := range append([]string{prog}, parts...) {
			if s != "" {
				all = append(all, s)
			}
		}
		usage = strings.Join(all, " ")
		textWidth := f.width - f.curIndent
		if rlen(prefix)+rlen(f.decolor(usage)) > textWidth {
			optParts := parts[:posStart]
			posParts := parts[posStart:]
			getLines := func(parts []string, indent string, prefix *string) []string {
				var lines, line []string
				indentLen := rlen(indent)
				lineLen := indentLen - 1
				if prefix != nil {
					lineLen = rlen(*prefix) - 1
				}
				for _, part := range parts {
					pl := rlen(f.decolor(part))
					if lineLen+1+pl > textWidth && len(line) > 0 {
						lines = append(lines, indent+strings.Join(line, " "))
						line = nil
						lineLen = indentLen - 1
					}
					line = append(line, part)
					lineLen += pl + 1
				}
				if len(line) > 0 {
					lines = append(lines, indent+strings.Join(line, " "))
				}
				if prefix != nil {
					lines[0] = string([]rune(lines[0])[indentLen:])
				}
				return lines
			}
			var lines []string
			progLen := rlen(f.decolor(prog))
			if float64(rlen(prefix)+progLen) <= 0.75*float64(textWidth) {
				indent := strings.Repeat(" ", rlen(prefix)+progLen+1)
				switch {
				case len(optParts) > 0:
					lines = getLines(append([]string{prog}, optParts...), indent, &prefix)
					lines = append(lines, getLines(posParts, indent, nil)...)
				case len(posParts) > 0:
					lines = getLines(append([]string{prog}, posParts...), indent, &prefix)
				default:
					lines = []string{prog}
				}
			} else {
				indent := strings.Repeat(" ", rlen(prefix))
				ps := append(append([]string{}, optParts...), posParts...)
				lines = getLines(ps, indent, nil)
				if len(lines) > 1 {
					lines = nil
					lines = append(lines, getLines(optParts, indent, nil)...)
					lines = append(lines, getLines(posParts, indent, nil)...)
				}
				lines = append([]string{prog}, lines...)
			}
			usage = strings.Join(lines, "\n")
		}
		usage = strings.TrimPrefix(usage, prog)
		usage = t.prog + prog + t.reset + usage
	}
	return t.usage + prefix + t.reset + usage + "\n\n"
}

func (f *helpFormatter) usageParts(actions []*action) ([]string, int) {
	t := f.t
	var opts, pos []*action
	for _, a := range actions {
		if len(a.opts) > 0 {
			opts = append(opts, a)
		} else {
			pos = append(pos, a)
		}
	}
	var parts []string
	for _, a := range opts {
		opt := a.opts[0]
		color := t.sumShort
		if rlen(opt) > 2 {
			color = t.sumLong
		}
		var part string
		if n, ok := a.nargs.(int); ok && n == 0 {
			part = color + opt + t.reset
		} else {
			part = color + opt + " " + t.sumLabel + f.formatArgs(a, strings.ToUpper(a.dest)) + t.reset
		}
		if !a.required {
			part = "[" + part + "]"
		}
		parts = append(parts, part)
	}
	posStart := len(parts)
	for _, a := range pos {
		parts = append(parts, t.sumAction+f.formatArgs(a, a.dest)+t.reset)
	}
	return parts, posStart
}

func (f *helpFormatter) metavar(a *action, def string) string {
	if a.metavar != nil {
		return *a.metavar
	}
	if a.hasChoices() {
		return "{" + strings.Join(a.subNames, ",") + "}"
	}
	return def
}

func (f *helpFormatter) formatArgs(a *action, def string) string {
	m := f.metavar(a, def)
	switch n := a.nargs.(type) {
	case nil:
		return m
	case int:
		return strings.TrimSuffix(strings.Repeat(m+" ", n), " ")
	case string:
		switch n {
		case nargsOptional:
			return "[" + m + "]"
		case nargsZeroMore:
			return "[" + m + " ...]"
		case nargsOneMore:
			return m + " [" + m + " ...]"
		case nargsRemainder:
			return "..."
		case nargsParser:
			return m + " ..."
		}
	}
	return m
}

func (f *helpFormatter) invocation(a *action) string {
	t := f.t
	if len(a.opts) == 0 {
		return t.action + f.metavar(a, a.dest) + t.reset
	}
	var os []string
	for _, s := range a.opts {
		if rlen(s) > 2 {
			os = append(os, t.long+s+t.reset)
		} else {
			os = append(os, t.short+s+t.reset)
		}
	}
	if n, ok := a.nargs.(int); ok && n == 0 {
		return strings.Join(os, ", ")
	}
	return strings.Join(os, ", ") + " " + t.label + f.formatArgs(a, strings.ToUpper(a.dest)) + t.reset
}

var asciiWSRE = regexp.MustCompile(`[ \t\n\r\f\v]+`)

func (f *helpFormatter) formatText(text string) string {
	textWidth := max(f.width-f.curIndent, 11)
	indent := strings.Repeat(" ", f.curIndent)
	text = pyfmt.Strip(asciiWSRE.ReplaceAllString(text, " "))
	return strings.Join(twWrap(text, textWidth, indent, indent), "\n") + "\n\n"
}

func padRight(s string, n int) string {
	if l := rlen(s); l < n {
		return s + strings.Repeat(" ", n-l)
	}
	return s
}

func (f *helpFormatter) formatAction(a *action) string {
	helpPos := min(f.actionMaxLen+2, f.maxHelpPos)
	helpWidth := max(f.width-helpPos, 11)
	actionWidth := helpPos - f.curIndent - 2
	header := f.invocation(a)
	headerNoColor := f.decolor(header)
	indentFirst := 0
	ind := strings.Repeat(" ", f.curIndent)
	hasHelp := a.help != nil && *a.help != ""
	switch {
	case !hasHelp:
		header = ind + header + "\n"
	case rlen(headerNoColor) <= actionWidth:
		h := ind + padRight(headerNoColor, actionWidth) + "  "
		header = strings.Replace(h, headerNoColor, header, 1)
	default:
		header = ind + header + "\n"
		indentFirst = helpPos
	}
	parts := []string{header}
	if hasHelp && pyfmt.Strip(*a.help) != "" {
		text := pyfmt.Strip(asciiWSRE.ReplaceAllString(*a.help, " "))
		lines := twWrap(text, helpWidth, "", "")
		if len(lines) > 0 {
			parts = append(parts, strings.Repeat(" ", indentFirst)+lines[0]+"\n")
			for _, l := range lines[1:] {
				parts = append(parts, strings.Repeat(" ", helpPos)+l+"\n")
			}
		}
	} else if !strings.HasSuffix(header, "\n") {
		parts = append(parts, "\n")
	}
	if a.kind == kindParsers {
		f.indent()
		for _, sa := range a.choiceActs {
			parts = append(parts, f.formatAction(sa))
		}
		f.dedent()
	}
	return strings.Join(parts, "")
}
