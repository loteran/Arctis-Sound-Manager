package streamguard

import (
	"compress/gzip"
	"context"
	"encoding/json"
	"errors"
	"io"
	"os"
	"path/filepath"
	"reflect"
	"sort"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/loteran/arctis-sound-manager/go/internal/pw"
)

// Replays testdata/parity.json.gz, written by testdata/gen_parity.py from
// the Python stream_guard modules, against the Go port.

type traceEv struct {
	Ev      string   `json:"ev"`
	Timeout *float64 `json:"timeout,omitempty"`
	S       *float64 `json:"s,omitempty"`
	OK      *bool    `json:"ok,omitempty"`
	Argv    []string `json:"argv,omitempty"`
	Level   int      `json:"level,omitempty"`
	Msg     string   `json:"msg,omitempty"`
}

type loopStep struct {
	T         string   `json:"t"`
	B         string   `json:"b"`
	DT        *float64 `json:"dt"`
	Config    *string  `json:"config"`
	HasConfig bool     `json:"-"`
	Mtime     int64    `json:"mtime"`
	Dump      *int     `json:"dump"`
	DumpRaise *bool    `json:"dump_raise"`
}

func (s *loopStep) UnmarshalJSON(b []byte) error {
	type plain loopStep
	if err := json.Unmarshal(b, (*plain)(s)); err != nil {
		return err
	}
	var m map[string]json.RawMessage
	_ = json.Unmarshal(b, &m)
	_, s.HasConfig = m["config"]
	return nil
}

type parityData struct {
	Home         string              `json:"home"`
	SelfPID      int                 `json:"self_pid"`
	ChannelSinks map[string][]string `json:"channel_sinks"`
	Levels       []struct {
		Env   string `json:"env"`
		Level int    `json:"level"`
	} `json:"levels"`
	Configs []struct {
		Enabled  bool     `json:"enabled"`
		Channels []string `json:"channels"`
		Kept     []string `json:"kept"`
		Allowed  []string `json:"allowed"`
		Repr     string   `json:"repr"`
		Saved    string   `json:"saved"`
		TmpLeft  bool     `json:"tmp_left"`
	} `json:"configs"`
	Loads []struct {
		Path   string  `json:"path"`
		Text   *string `json:"text"`
		Bytes  bool    `json:"bytes"`
		Result struct {
			Enabled  bool     `json:"enabled"`
			Channels []string `json:"channels"`
			Error    string   `json:"error"`
		} `json:"result"`
		Logs []traceEv `json:"logs"`
	} `json:"loads"`
	Decisions []struct {
		Dump     json.RawMessage `json:"dump"`
		Allowed  []string        `json:"allowed"`
		Cut      []int64         `json:"cut"`
		Error    *string         `json:"error"`
		IDs      []int64         `json:"ids"`
		Ports    [][2]int64      `json:"ports"`
		Describe []string        `json:"describe"`
		Present  bool            `json:"present"`
	} `json:"decisions"`
	Mentions []struct {
		Chunk string `json:"chunk"`
		Hit   bool   `json:"hit"`
	} `json:"mentions"`
	Singleton []struct {
		Content *string   `json:"content"`
		Cmdline *string   `json:"cmdline"`
		OK      bool      `json:"ok"`
		After   *string   `json:"after"`
		Logs    []traceEv `json:"logs"`
	} `json:"singleton"`
	Loops []struct {
		Name     string            `json:"name"`
		Dumps    []json.RawMessage `json:"dumps"`
		Steps    []loopStep        `json:"steps"`
		LinkFail []string          `json:"link_fail"`
		Trace    []traceEv         `json:"trace"`
	} `json:"loops"`
}

func loadParity(t *testing.T) parityData {
	t.Helper()
	f, err := os.Open("testdata/parity.json.gz")
	if err != nil {
		t.Skip("testdata/parity.json.gz missing; run gen_parity.py")
	}
	defer f.Close()
	r, err := gzip.NewReader(f)
	if err != nil {
		t.Fatal(err)
	}
	b, err := io.ReadAll(r)
	if err != nil {
		t.Fatal(err)
	}
	var p parityData
	if err := json.Unmarshal(b, &p); err != nil {
		t.Fatal(err)
	}
	return p
}

// normMsg blanks the exception text of messages that carry one: Python and
// Go word their errors differently.
func normMsg(msg, pyHome, goHome string) string {
	if pyHome != "" {
		msg = strings.ReplaceAll(msg, pyHome, "HOME")
	}
	if goHome != "" {
		msg = strings.ReplaceAll(msg, goHome, "HOME")
	}
	for _, p := range []string{"Error: ", "pw-dump failed: ", "Could not start pw-mon: "} {
		if strings.HasPrefix(msg, p) {
			return p + "…"
		}
	}
	if strings.HasPrefix(msg, "Unreadable ") {
		if i := strings.Index(msg, " ("); i >= 0 {
			return msg[:i] + " (…)"
		}
	}
	return msg
}

func normTrace(evs []traceEv, pyHome, goHome string) []traceEv {
	out := make([]traceEv, len(evs))
	for i, e := range evs {
		e.Msg = normMsg(e.Msg, pyHome, goHome)
		out[i] = e
	}
	return out
}

func recorder(trace *[]traceEv) *Logger {
	return &Logger{Min: 0, Out: io.Discard, Hook: func(r Record) {
		*trace = append(*trace, traceEv{Ev: "log", Level: int(r.Level), Msg: r.Msg})
	}}
}

func TestChannelSinksMatchPython(t *testing.T) {
	p := loadParity(t)
	if !reflect.DeepEqual(map[string][]string(ChannelSinks), p.ChannelSinks) {
		t.Fatalf("CHANNEL_SINKS drifted: go %v python %v", ChannelSinks, p.ChannelSinks)
	}
}

func TestLevelsParity(t *testing.T) {
	p := loadParity(t)
	for _, c := range p.Levels {
		if got := ResolveLevel(c.Env, INFO); int(got) != c.Level {
			t.Errorf("ResolveLevel(%q) = %d, want %d", c.Env, got, c.Level)
		}
	}
}

func TestConfigParity(t *testing.T) {
	p := loadParity(t)
	dir := t.TempDir()
	for i, c := range p.Configs {
		cfg := NewGuardConfig(c.Enabled, c.Channels)
		if !reflect.DeepEqual(cfg.Channels, append([]string{}, c.Kept...)) {
			t.Errorf("config %d: kept %v, want %v", i, cfg.Channels, c.Kept)
		}
		var allowed []string
		for n := range cfg.AllowedSinks() {
			allowed = append(allowed, n)
		}
		sort.Strings(allowed)
		if strings.Join(allowed, ",") != strings.Join(c.Allowed, ",") {
			t.Errorf("config %d: allowed %v, want %v", i, allowed, c.Allowed)
		}
		if cfg.String() != c.Repr {
			t.Errorf("config %d: repr %q, want %q", i, cfg.String(), c.Repr)
		}
		path := filepath.Join(dir, "cfgdir", "sub", "stream_guard.json")
		if err := SaveConfig(cfg, path); err != nil {
			t.Fatal(err)
		}
		b, _ := os.ReadFile(path)
		if string(b) != c.Saved {
			t.Errorf("config %d: saved %q, want %q", i, b, c.Saved)
		}
		if _, err := os.Stat(filepath.Join(dir, "cfgdir", "sub", "stream_guard.tmp")); (err == nil) != c.TmpLeft {
			t.Errorf("config %d: tmp left", i)
		}
	}
}

func TestLoadConfigParity(t *testing.T) {
	p := loadParity(t)
	home := t.TempDir()
	for i, c := range p.Loads {
		path := strings.Replace(c.Path, p.Home, home, 1)
		_ = os.MkdirAll(filepath.Dir(path), 0o755)
		if c.Text != nil {
			switch {
			case *c.Text == "DIR":
				_ = os.Mkdir(path, 0o755)
			case c.Bytes:
				raw := make([]byte, 0, len(*c.Text))
				for _, r := range *c.Text {
					raw = append(raw, byte(r)) // latin-1 back to bytes
				}
				_ = os.WriteFile(path, raw, 0o644)
			default:
				_ = os.WriteFile(path, []byte(*c.Text), 0o644)
			}
		}
		var trace []traceEv
		cfg, err := LoadConfig(path, recorder(&trace))
		if c.Result.Error != "" {
			if err == nil {
				t.Errorf("load %d (%v): no error, want %s", i, c.Text, c.Result.Error)
			}
		} else if err != nil || cfg.Enabled != c.Result.Enabled || !reflect.DeepEqual(cfg.Channels, append([]string{}, c.Result.Channels...)) {
			t.Errorf("load %d (%v): got %v %v, want %+v", i, *c.Text, cfg, err, c.Result)
		}
		got, want := normTrace(trace, "", home), normTrace(c.Logs, p.Home, "")
		if !reflect.DeepEqual(nilIfEmpty(got), nilIfEmpty(want)) {
			t.Errorf("load %d (%v): logs %v, want %v", i, c.Text, got, want)
		}
	}
}

func nilIfEmpty(e []traceEv) []traceEv {
	if len(e) == 0 {
		return nil
	}
	return e
}

func TestDecisionsParity(t *testing.T) {
	p := loadParity(t)
	for i, c := range p.Decisions {
		dump, ok := pw.ParseDump(c.Dump)
		if !ok {
			t.Fatalf("decision %d: dump does not parse", i)
		}
		allowed := map[string]bool{}
		for _, a := range c.Allowed {
			allowed[a] = true
		}
		cut, err := LinksToCut(dump, allowed, nil)
		if c.Error != nil {
			if err == nil {
				t.Errorf("decision %d: no error, want %s (cut %v)", i, *c.Error, cut)
			}
		} else if err != nil || !reflect.DeepEqual(cut, append([]int64{}, c.Cut...)) {
			t.Errorf("decision %d: cut %v %v, want %v\n%s", i, cut, err, c.Cut, c.Dump)
		}
		if got := LinkPorts(dump, c.IDs); !reflect.DeepEqual(got, append([][2]int64{}, c.Ports...)) {
			t.Errorf("decision %d: ports %v, want %v", i, got, c.Ports)
		}
		if got := DescribeCut(dump, c.IDs); !reflect.DeepEqual(got, append([]string{}, c.Describe...)) {
			t.Errorf("decision %d: describe %v, want %v", i, got, c.Describe)
		}
		if got := CaptureNodePresent(dump); got != c.Present {
			t.Errorf("decision %d: present %v, want %v", i, got, c.Present)
		}
	}
	for _, m := range p.Mentions {
		if MentionsCaptureNode([]byte(m.Chunk)) != m.Hit {
			t.Errorf("mentions %q", m.Chunk)
		}
	}
}

func TestSingletonParity(t *testing.T) {
	p := loadParity(t)
	tmp := t.TempDir()
	proc := filepath.Join(tmp, "proc")
	for i, c := range p.Singleton {
		pidFile := filepath.Join(tmp, "single", "p"+itoa(i), "x.pid")
		if c.Content != nil {
			_ = os.MkdirAll(filepath.Dir(pidFile), 0o755)
			_ = os.WriteFile(pidFile, []byte(*c.Content), 0o644)
		}
		_ = os.RemoveAll(proc)
		if c.Cmdline != nil {
			for _, pid := range []string{"4242", "4_242", "-1"} {
				_ = os.MkdirAll(filepath.Join(proc, pid), 0o755)
				_ = os.WriteFile(filepath.Join(proc, pid, "cmdline"), []byte(*c.Cmdline), 0o644)
			}
		}
		var trace []traceEv
		ok, err := AcquireSingleton(pidFile, []string{ExeName}, proc, p.SelfPID, recorder(&trace))
		if err != nil || ok != c.OK {
			t.Errorf("singleton %d: %v %v, want %v", i, ok, err, c.OK)
		}
		var after *string
		if b, err := os.ReadFile(pidFile); err == nil {
			s := strings.ReplaceAll(string(b), itoa(p.SelfPID), "SELF")
			after = &s
		}
		if (after == nil) != (c.After == nil) || (after != nil && *after != *c.After) {
			t.Errorf("singleton %d: file %v, want %v", i, after, c.After)
		}
		if !reflect.DeepEqual(nilIfEmpty(trace), nilIfEmpty(c.Logs)) {
			t.Errorf("singleton %d: logs %v, want %v", i, trace, c.Logs)
		}
	}
}

func itoa(i int) string          { return strconv.Itoa(i) }
func unixTime(s int64) time.Time { return time.Unix(s, 0) }

// ── main loop ───────────────────────────────────────────────────────────────

type loopWorld struct {
	t          *testing.T
	steps      []loopStep
	trace      []traceEv
	mono       float64
	dumps      []json.RawMessage
	dumpIdx    int
	dumpRaise  bool
	linkFail   map[string]bool
	configPath string
	cancel     context.CancelFunc
	stopped    bool
	pending    *loopStep
}

func (w *loopWorld) rec(e traceEv) {
	if !w.stopped {
		w.trace = append(w.trace, e)
	}
}

func (w *loopWorld) apply(st loopStep) {
	if st.HasConfig {
		if st.Config == nil {
			_ = os.Remove(w.configPath)
		} else {
			_ = os.MkdirAll(filepath.Dir(w.configPath), 0o755)
			_ = os.WriteFile(w.configPath, []byte(*st.Config), 0o644)
			mt := unixTime(st.Mtime)
			_ = os.Chtimes(w.configPath, mt, mt)
		}
	}
	if st.Dump != nil {
		w.dumpIdx = *st.Dump
	}
	if st.DumpRaise != nil {
		w.dumpRaise = *st.DumpRaise
	}
}

func (w *loopWorld) peek(kind string) bool {
	if len(w.steps) > 0 && w.steps[0].T == kind {
		st := w.steps[0]
		w.steps = w.steps[1:]
		w.apply(st)
		return true
	}
	return false
}

func f64(f float64) *float64 { return &f }
func bp(b bool) *bool        { return &b }

// pw.Clock
func (w *loopWorld) Monotonic() float64 { return w.mono }
func (w *loopWorld) Wall() float64      { return 1.8e9 }
func (w *loopWorld) Sleep(s float64) {
	w.rec(traceEv{Ev: "sleep", S: f64(s)})
	w.mono += s
}

// pw.Runner
func (w *loopWorld) LookPath(string) bool { return true }
func (w *loopWorld) Run(c pw.Cmd) (pw.Result, error) {
	w.rec(traceEv{Ev: "run", Argv: c.Argv})
	if c.Argv[0] == "pw-dump" {
		if w.dumpRaise {
			return pw.Result{}, errors.New("timed out")
		}
		raw := w.dumps[w.dumpIdx]
		var s string
		if json.Unmarshal(raw, &s) == nil {
			return pw.Result{Stdout: []byte(s)}, nil
		}
		return pw.Result{Stdout: raw}, nil
	}
	if w.linkFail[c.Argv[2]+":"+c.Argv[3]] {
		return pw.Result{Code: 1, Stderr: []byte("failed to unlink ports\n")}, nil
	}
	return pw.Result{}, nil
}

type fakeMon struct{ w *loopWorld }

func (m fakeMon) Exited() bool {
	m.w.rec(traceEv{Ev: "poll"})
	return m.w.peek("exit")
}

func (m fakeMon) Terminate() { m.w.rec(traceEv{Ev: "terminate"}) }

func (m fakeMon) Wait(ctx context.Context, timeout float64) ([]byte, bool) {
	w := m.w
	w.rec(traceEv{Ev: "select", Timeout: f64(timeout)})
	if len(w.steps) == 0 {
		w.stopped = true
		w.cancel()
		return nil, false
	}
	st := w.steps[0]
	w.steps = w.steps[1:]
	w.apply(st)
	if st.T == "timeout" {
		w.mono += timeout
		return nil, false
	}
	dt := 0.01
	if st.DT != nil {
		dt = *st.DT
	}
	w.mono += dt
	switch st.T {
	case "data":
		return []byte(st.B), true
	case "again":
		return []byte{}, true
	}
	return nil, true // eof / read error
}

func TestMainLoopParity(t *testing.T) {
	filterClientNoise = false
	defer func() { filterClientNoise = true }()
	p := loadParity(t)
	for i, sc := range p.Loops {
		home := t.TempDir()
		w := &loopWorld{t: t, steps: sc.Steps, mono: 1000.0, dumps: sc.Dumps,
			linkFail: map[string]bool{}, configPath: ConfigFile(home)}
		for _, k := range sc.LinkFail {
			w.linkFail[k] = true
		}
		ctx, cancel := context.WithCancel(context.Background())
		w.cancel = cancel
		g := &Guard{
			Tools:      &pw.Tools{Run: w, Clock: w},
			ConfigPath: w.configPath,
			Spawn: func() (Monitor, error) {
				if w.peek("spawnfail") {
					w.rec(traceEv{Ev: "spawn", OK: bp(false)})
					return nil, errors.New("no such file")
				}
				w.rec(traceEv{Ev: "spawn", OK: bp(true)})
				return fakeMon{w}, nil
			},
		}
		g.Log = &Logger{Min: 0, Out: io.Discard, Hook: func(r Record) {
			w.rec(traceEv{Ev: "log", Level: int(r.Level), Msg: r.Msg})
		}}
		g.Run(ctx)
		cancel()
		got, want := normTrace(w.trace, "", home), normTrace(sc.Trace, p.Home, "")
		if !reflect.DeepEqual(got, want) {
			n := len(got)
			if len(want) < n {
				n = len(want)
			}
			at := n
			for k := 0; k < n; k++ {
				if !reflect.DeepEqual(got[k], want[k]) {
					at = k
					break
				}
			}
			t.Errorf("loop %d (%s): traces diverge at event %d:\n go: %s\n py: %s", i, sc.Name, at, evAt(got, at), evAt(want, at))
		}
	}
}

func evAt(e []traceEv, i int) string {
	if i >= len(e) {
		return "<end>"
	}
	b, _ := json.Marshal(e[i])
	return string(b)
}
