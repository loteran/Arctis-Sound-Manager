package server

// "Help map your headset" (probe_dialog.py): the checks before a probe, the
// ProbeDevice call itself, and its result as text for GitHub.

import (
	"bytes"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
	"time"
	"unicode/utf8"
)

// HeadsetProbeIssueURL is probe_dialog.PROBE_ISSUE_URL.
const HeadsetProbeIssueURL = "https://github.com/loteran/Arctis-Sound-Manager/issues/331"

// HeadsetHidrawHolder is a process with a /dev/hidraw* node open.
type HeadsetHidrawHolder struct {
	PID  int    `json:"pid"`
	Name string `json:"name"`
	Node string `json:"node"`
}

// HeadsetScanHidrawHolders is probe_dialog.scan_hidraw_holders.
func HeadsetScanHidrawHolders(procRoot string, ownPIDs map[int]bool) []HeadsetHidrawHolder {
	if ownPIDs == nil {
		ownPIDs = map[int]bool{os.Getpid(): true}
	}
	found := []HeadsetHidrawHolder{}
	entries, err := os.ReadDir(procRoot)
	if err != nil {
		return found
	}
	// Path.iterdir order is the directory's; ReadDir sorts by name. Python
	// keeps the directory order, which for /proc is ascending pid; sort the
	// numbers so both agree.
	var pids []int
	for _, e := range entries {
		if n, err := strconv.Atoi(e.Name()); err == nil && hsIsDigits(e.Name()) {
			pids = append(pids, n)
		}
	}
	sort.Ints(pids)
	for _, pid := range pids {
		if ownPIDs[pid] {
			continue
		}
		dir := filepath.Join(procRoot, strconv.Itoa(pid))
		comm, err1 := os.ReadFile(filepath.Join(dir, "comm"))
		cmdRaw, err2 := os.ReadFile(filepath.Join(dir, "cmdline"))
		if err1 != nil || err2 != nil {
			continue
		}
		name := strings.TrimSpace(string(comm))
		cmdline := strings.ReplaceAll(strings.ToValidUTF8(string(cmdRaw), "�"), "\x00", " ")
		first := strings.SplitN(cmdline, " ", 2)[0]
		if strings.Contains(name, "asm-") || strings.Contains(strings.ToLower(name), "arctis") ||
			strings.Contains(first, "asm-") || strings.Contains(cmdline, "arctis_sound_manager") ||
			strings.Contains(cmdline, "arctis-sound-manager") {
			continue
		}
		fds, err := os.ReadDir(filepath.Join(dir, "fd"))
		if err != nil {
			continue
		}
		nodes := map[string]bool{}
		for _, fd := range fds {
			target, err := os.Readlink(filepath.Join(dir, "fd", fd.Name()))
			if err != nil {
				continue
			}
			if strings.HasPrefix(target, "/dev/hidraw") {
				nodes[target] = true
			}
		}
		var sorted []string
		for n := range nodes {
			sorted = append(sorted, n)
		}
		sort.Strings(sorted)
		for _, n := range sorted {
			found = append(found, HeadsetHidrawHolder{PID: pid, Name: name, Node: n})
		}
	}
	return found
}

func hsIsDigits(s string) bool {
	for _, r := range s {
		if r < '0' || r > '9' {
			return false
		}
	}
	return s != ""
}

// HeadsetHoldersText is the names list of probe_holders_found: sorted unique
// "name (pid N)".
func HeadsetHoldersText(h []HeadsetHidrawHolder) string {
	set := map[string]bool{}
	for _, x := range h {
		set[fmt.Sprintf("%s (pid %d)", x.Name, x.PID)] = true
	}
	var l []string
	for k := range set {
		l = append(l, k)
	}
	sort.Strings(l)
	return strings.Join(l, ", ")
}

// ── probe result ───────────────────────────────────────────────────────────

func hsProbeEntryAnswered(e *hsObj) bool {
	f, _ := e.get("frames")
	ft, _ := e.get("feature")
	return hsTruthy(f) || hsTruthy(ft)
}

func hsHexBytes(s string) ([]int, bool) {
	var out []int
	for _, f := range strings.Fields(s) {
		n, err := strconv.ParseInt(f, 16, 64)
		if err != nil {
			return nil, false
		}
		out = append(out, int(n))
	}
	return out, true
}

// hsProbeFieldsAnswered is "probe_field_values(entry) is not None": a frame
// carries the query's opcode first or right after the report id.
func hsProbeFieldsAnswered(e *hsObj) bool {
	sent, _ := e.get("sent")
	ss, _ := sent.(string)
	f := strings.Fields(ss)
	if len(f) == 0 {
		return false
	}
	op, err := strconv.ParseInt(f[len(f)-1], 16, 64)
	if err != nil {
		return false
	}
	var frames []string
	if ft, _ := e.get("feature"); hsTruthy(ft) {
		s, _ := ft.(string)
		frames = append(frames, s)
	}
	fr, _ := e.get("frames")
	if l, ok := fr.([]any); ok {
		for _, x := range l {
			s, _ := x.(string)
			frames = append(frames, s)
		}
	}
	for _, s := range frames {
		b, ok := hsHexBytes(s)
		if !ok {
			continue
		}
		for _, p := range []int{0, 1} {
			if len(b) > p && b[p] == int(op) {
				return true
			}
		}
	}
	return false
}

// HeadsetProbeSummaryEntry is one query: its name and whether it was answered.
type HeadsetProbeSummaryEntry struct {
	Name     string `json:"name"`
	Answered bool   `json:"answered"`
}

// HeadsetSummarizeProbe is probe_dialog.summarize_probe.
func HeadsetSummarizeProbe(result any) []HeadsetProbeSummaryEntry {
	out := []HeadsetProbeSummaryEntry{}
	r := hsAsObj(result)
	rv, _ := r.get("replies")
	l, _ := rv.([]any)
	for _, x := range l {
		e := hsAsObj(x)
		if e == nil {
			continue
		}
		var answered bool
		if f, _ := e.get("fields"); hsTruthy(f) {
			answered = hsProbeFieldsAnswered(e)
		} else {
			answered = hsProbeEntryAnswered(e)
		}
		name := "?"
		if n, ok := e.get("name"); ok {
			name = hsStr(n)
		}
		out = append(out, HeadsetProbeSummaryEntry{name, answered})
	}
	return out
}

// HeadsetProbeHintKey is probe_dialog.probe_hint_key ("" for none).
func HeadsetProbeHintKey(result any) string {
	r := hsAsObj(result)
	ok := true
	if v, has := r.get("ok"); has {
		ok = hsTruthy(v)
	}
	rv, _ := r.get("replies")
	if !ok && !hsTruthy(rv) {
		return "probe_failed"
	}
	l, _ := rv.([]any)
	if len(l) > 0 {
		any := false
		for _, x := range l {
			if e := hsAsObj(x); e != nil && hsProbeEntryAnswered(e) {
				any = true
				break
			}
		}
		if !any {
			return "probe_none_answered"
		}
	}
	return ""
}

// HeadsetProbeMarkdown is probe_dialog.probe_markdown; raw is the result's JSON.
func HeadsetProbeMarkdown(result any, raw []byte) string {
	lines := []string{"### Probe result", "", "| Query | Answered |", "|---|---|"}
	for _, e := range HeadsetSummarizeProbe(result) {
		a := "no answer"
		if e.Answered {
			a = "yes"
		}
		lines = append(lines, fmt.Sprintf("| %s | %s |", e.Name, a))
	}
	lines = append(lines, "", "```json", hsIndentJSON(raw), "```")
	return strings.Join(lines, "\n")
}

// hsIndentJSON is json.dumps(json.loads(raw), indent=2, ensure_ascii=False).
func hsIndentJSON(raw []byte) string {
	var b bytes.Buffer
	if err := json.Indent(&b, bytes.TrimSpace(raw), "", "  "); err != nil {
		return string(raw)
	}
	return hsUnescapeJSONStrings(b.String())
}

// hsUnescapeJSONStrings rewrites \uXXXX escapes (surrogate pairs included) as
// the characters, except those json.dumps keeps escaped (", \ and controls),
// and writes those controls the way Python does.
func hsUnescapeJSONStrings(s string) string {
	var out strings.Builder
	for i := 0; i < len(s); {
		if s[i] != '\\' || i+1 >= len(s) {
			out.WriteByte(s[i])
			i++
			continue
		}
		if s[i+1] != 'u' || i+6 > len(s) {
			out.WriteString(s[i : i+2])
			i += 2
			continue
		}
		cp, err := strconv.ParseUint(s[i+2:i+6], 16, 32)
		if err != nil {
			out.WriteString(s[i : i+2])
			i += 2
			continue
		}
		r := rune(cp)
		n := 6
		if r >= 0xD800 && r < 0xDC00 && i+12 <= len(s) && s[i+6] == '\\' && s[i+7] == 'u' {
			if lo, err := strconv.ParseUint(s[i+8:i+12], 16, 32); err == nil && lo >= 0xDC00 && lo < 0xE000 {
				r = 0x10000 + (r-0xD800)<<10 + (rune(lo) - 0xDC00)
				n = 12
			}
		}
		switch {
		case r == '"':
			out.WriteString(`\"`)
		case r == '\\':
			out.WriteString(`\\`)
		case r == '\n':
			out.WriteString(`\n`)
		case r == '\r':
			out.WriteString(`\r`)
		case r == '\t':
			out.WriteString(`\t`)
		case r == '\b':
			out.WriteString(`\b`)
		case r == '\f':
			out.WriteString(`\f`)
		case r < 0x20 || (r >= 0xD800 && r < 0xE000):
			out.WriteString(s[i : i+n])
		default:
			var buf [4]byte
			out.Write(buf[:utf8.EncodeRune(buf[:], r)])
		}
		i += n
	}
	return out.String()
}

// hsProbeErrorResult is the {'ok': False, 'error': …} shape _call_json_method
// answers every failure with.
func hsProbeErrorResult(msg string) []byte {
	eb, _ := json.Marshal(msg)
	return []byte(`{"ok": false, "error": ` + string(eb) + `}`)
}

// hsProbeReport is what the dialog shows for a probe result.
func hsProbeReport(raw []byte) (map[string]any, error) {
	v, err := hsDecode(raw)
	if err != nil || hsAsObj(v) == nil {
		raw = []byte(`{"ok": false, "error": "invalid_reply"}`)
		v, _ = hsDecode(raw)
	}
	r := hsAsObj(v)
	errText := ""
	if e, ok := r.get("error"); ok && hsTruthy(e) {
		errText = hsStr(e)
	}
	rv, _ := r.get("replies")
	return map[string]any{
		"result":      json.RawMessage(hsCompact(raw)),
		"summary":     HeadsetSummarizeProbe(v),
		"hint":        HeadsetProbeHintKey(v),
		"markdown":    HeadsetProbeMarkdown(v, raw),
		"error":       errText,
		"has_replies": hsTruthy(rv),
	}, nil
}

func hsCompact(raw []byte) []byte {
	var b bytes.Buffer
	if json.Compact(&b, raw) != nil {
		return []byte("null")
	}
	return b.Bytes()
}

func init() {
	// headset.probe_holders → {holders, names} (scan_hidraw_holders).
	Handle("headset.probe_holders", func(s *Server, _ json.RawMessage) (any, error) {
		h := HeadsetScanHidrawHolders("/proc", nil)
		return map[string]any{"holders": h, "names": HeadsetHoldersText(h)}, nil
	})
	// headset.probe_power {status} → "on" | "off" | "unknown".
	Handle("headset.probe_power", func(s *Server, raw json.RawMessage) (any, error) {
		v, err := hsDecode(raw)
		if err != nil {
			return nil, err
		}
		st, _ := hsAsObj(v).get("status")
		return HeadsetPower(st), nil
	})
	// headset.probe → runs ProbeDevice (probe_device_via_dbus, 65 s) and
	// returns {result, summary, hint, markdown, error, has_replies}.
	Handle("headset.probe", func(s *Server, _ json.RawMessage) (any, error) {
		v, err := CallDaemon("Settings", "ProbeDevice", 65*time.Second)
		var raw []byte
		switch {
		case err != nil && strings.Contains(err.Error(), "timed out"):
			raw = hsProbeErrorResult("dbus_timeout (is asm-daemon running?)")
		case err != nil:
			raw = hsProbeErrorResult("dbus_error: " + err.Error())
		default:
			str, _ := v.(string)
			raw = []byte(str)
		}
		return hsProbeReport(raw)
	})
}
