package videorouter

import (
	"bytes"
	"compress/gzip"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"os"
	"path/filepath"
	"reflect"
	"strconv"
	"strings"
	"testing"

	"github.com/loteran/arctis-sound-manager/go/internal/pw"
	"github.com/loteran/arctis-sound-manager/go/internal/streamguard"
)

// Replays testdata/parity.json.gz, written by testdata/gen_parity.py from the
// Python video_router against the same fake world, and compares the full
// trace of every scenario.

type vObj struct {
	Index   int64             `json:"index"`
	Name    string            `json:"name"`
	Sink    int64             `json:"sink"`
	Source  int64             `json:"source"`
	Props   map[string]string `json:"props"`
	Profile []string          `json:"profiles"`
	Active  *string           `json:"active"`
}

type vState struct {
	Sinks   []vObj          `json:"sinks"`
	Inputs  []vObj          `json:"inputs"`
	Default *string         `json:"default"`
	Power   *string         `json:"power"`
	Sources []vObj          `json:"sources"`
	Outputs []vObj          `json:"outputs"`
	Cards   []vObj          `json:"cards"`
	Dump    json.RawMessage `json:"dump"`
	Fail    []string        `json:"fail"`
}

type vStep struct {
	DT      float64            `json:"dt"`
	State   *vState            `json:"state"`
	Files   map[string]*string `json:"files"`
	Environ map[string]string  `json:"environ"`
	Listen  string             `json:"listen"`
}

type vEv struct {
	Ev        string   `json:"ev"`
	Argv      []string `json:"argv,omitempty"`
	S         *float64 `json:"s,omitempty"`
	Timeout   *float64 `json:"timeout,omitempty"`
	Level     int      `json:"level,omitempty"`
	Msg       string   `json:"msg,omitempty"`
	Error     *bool    `json:"error,omitempty"`
	Overrides *string  `json:"overrides,omitempty"`
	HasOvr    bool     `json:"-"`
}

func (e *vEv) UnmarshalJSON(b []byte) error {
	type plain vEv
	if err := json.Unmarshal(b, (*plain)(e)); err != nil {
		return err
	}
	var m map[string]json.RawMessage
	_ = json.Unmarshal(b, &m)
	_, e.HasOvr = m["overrides"]
	return nil
}

type vParity struct {
	Home  string `json:"home"`
	Ticks []struct {
		Name  string  `json:"name"`
		Steps []vStep `json:"steps"`
		Trace []vEv   `json:"trace"`
	} `json:"ticks"`
	Loops []struct {
		Name  string  `json:"name"`
		Init  vStep   `json:"init"`
		Steps []vStep `json:"steps"`
		Trace []vEv   `json:"trace"`
	} `json:"loops"`
}

func loadVParity(t *testing.T) vParity {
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
	var p vParity
	if err := json.Unmarshal(b, &p); err != nil {
		t.Fatal(err)
	}
	return p
}

// ── the fake world ──────────────────────────────────────────────────────────

type vWorld struct {
	home    string
	state   vState
	trace   []vEv
	mono    float64
	wall    float64
	steps   []vStep
	cancel  context.CancelFunc
	stopped bool
}

func (w *vWorld) rec(e vEv) {
	if !w.stopped {
		w.trace = append(w.trace, e)
	}
}

func (w *vWorld) path(key string) string {
	cfg := filepath.Join(w.home, ".config", "arctis_manager")
	switch key {
	case "overrides":
		return filepath.Join(cfg, "routing_overrides.json")
	case "channels":
		return filepath.Join(cfg, "channel_output_devices.json")
	case "passthrough":
		return filepath.Join(cfg, "sonar_output_passthrough.json")
	case "settings":
		return filepath.Join(cfg, "settings", "general_settings.yaml")
	case "reconfig":
		return filepath.Join(w.home, "run", "arctis_manager", "audio_reconfig")
	}
	panic(key)
}

func (w *vWorld) apply(st vStep) {
	w.mono += st.DT
	w.wall += st.DT
	if st.State != nil {
		b, _ := json.Marshal(st.State)
		w.state = vState{}
		_ = json.Unmarshal(b, &w.state)
	}
	for k, v := range st.Files {
		p := w.path(k)
		if v == nil {
			_ = os.RemoveAll(p)
			continue
		}
		_ = os.MkdirAll(filepath.Dir(p), 0o755)
		if fi, err := os.Stat(p); err == nil && fi.IsDir() {
			_ = os.RemoveAll(p)
		}
		text := *v
		if text == "DIR" {
			_ = os.Remove(p)
			_ = os.Mkdir(p, 0o755)
			continue
		}
		if k == "reconfig" && strings.HasPrefix(text, "+") {
			n, _ := strconv.ParseFloat(text[1:], 64)
			text = fmt.Sprintf("%.3f\n", w.wall+n)
		}
		_ = os.WriteFile(p, []byte(text), 0o644)
	}
	for pid, env := range st.Environ {
		d := filepath.Join(w.home, "proc", pid)
		_ = os.MkdirAll(d, 0o755)
		_ = os.WriteFile(filepath.Join(d, "environ"), []byte(env), 0o644)
	}
}

// pw.Clock
func (w *vWorld) Monotonic() float64 { return w.mono }
func (w *vWorld) Wall() float64      { return w.wall }
func (w *vWorld) Sleep(s float64) {
	w.rec(vEv{Ev: "sleep", S: &s})
	w.mono += s
	w.wall += s
}

func props(m map[string]string) map[string]string {
	if m == nil {
		return map[string]string{}
	}
	return m
}

func sinksJSON(list []vObj) []byte {
	type j struct {
		Index      int64             `json:"index"`
		Name       string            `json:"name"`
		Desc       string            `json:"description"`
		ChannelMap string            `json:"channel_map"`
		Volume     map[string]any    `json:"volume"`
		Properties map[string]string `json:"properties"`
	}
	out := []j{}
	for _, s := range list {
		out = append(out, j{s.Index, s.Name, "", "front-left,front-right", map[string]any{}, props(s.Props)})
	}
	b, _ := json.Marshal(out)
	return b
}

func (w *vWorld) pactlJSON(what string) []byte {
	switch what {
	case "sinks":
		return sinksJSON(w.state.Sinks)
	case "sources":
		return sinksJSON(w.state.Sources)
	case "sink-inputs", "source-outputs":
		var out []map[string]any
		list := w.state.Inputs
		field := "sink"
		if what == "source-outputs" {
			list, field = w.state.Outputs, "source"
		}
		for _, i := range list {
			v := i.Sink
			if field == "source" {
				v = i.Source
			}
			out = append(out, map[string]any{"index": i.Index, field: v, "properties": props(i.Props)})
		}
		if out == nil {
			return []byte("[]")
		}
		b, _ := json.Marshal(out)
		return b
	case "cards":
		var buf bytes.Buffer
		buf.WriteByte('[')
		for n, c := range w.state.Cards {
			if n > 0 {
				buf.WriteByte(',')
			}
			name, _ := json.Marshal(c.Name)
			fmt.Fprintf(&buf, `{"index":%d,"name":%s,"properties":{},"profiles":{`, c.Index, name)
			for k, p := range c.Profile {
				if k > 0 {
					buf.WriteByte(',')
				}
				pn, _ := json.Marshal(p)
				fmt.Fprintf(&buf, `%s:{"available":true}`, pn)
			}
			buf.WriteString("}")
			if c.Active != nil {
				a, _ := json.Marshal(*c.Active)
				fmt.Fprintf(&buf, `,"active_profile":%s`, a)
			}
			buf.WriteString("}")
		}
		buf.WriteByte(']')
		return buf.Bytes()
	}
	panic(what)
}

// pw.Runner
func (w *vWorld) LookPath(string) bool { return true }
func (w *vWorld) Run(c pw.Cmd) (pw.Result, error) {
	w.rec(vEv{Ev: "run", Argv: append([]string(nil), c.Argv...)})
	line := strings.Join(c.Argv, " ")
	for _, f := range w.state.Fail {
		if strings.HasPrefix(line, f) {
			return pw.Result{Code: 1, Stderr: []byte("failed")}, nil
		}
	}
	a := c.Argv
	switch {
	case a[0] == "pw-dump":
		d := w.state.Dump
		if len(d) == 0 || string(d) == "null" {
			d = []byte("[]")
		}
		return pw.Result{Stdout: d}, nil
	case a[0] == "pw-metadata":
		return pw.Result{}, nil
	case a[0] == "pactl" && a[1] == "--format=json" && a[2] == "list":
		return pw.Result{Stdout: w.pactlJSON(a[3])}, nil
	case a[0] == "pactl" && a[1] == "--format=json" && a[2] == "info":
		b, _ := json.Marshal(map[string]any{"default_sink_name": w.state.Default})
		return pw.Result{Stdout: b}, nil
	case a[0] == "pactl" && (a[1] == "move-sink-input" || a[1] == "move-source-output"):
		idx, _ := strconv.ParseInt(a[2], 10, 64)
		to, _ := strconv.ParseInt(a[3], 10, 64)
		list := w.state.Inputs
		if a[1] == "move-source-output" {
			list = w.state.Outputs
		}
		for i := range list {
			if list[i].Index == idx {
				if a[1] == "move-sink-input" {
					list[i].Sink = to
				} else {
					list[i].Source = to
				}
			}
		}
		return pw.Result{}, nil
	case a[0] == "pactl" && a[1] == "set-card-profile":
		idx, _ := strconv.ParseInt(a[2], 10, 64)
		for i := range w.state.Cards {
			if w.state.Cards[i].Index == idx {
				p := a[3]
				w.state.Cards[i].Active = &p
			}
		}
		return pw.Result{}, nil
	}
	panic(line)
}

func (w *vWorld) power() (HeadsetPower, error) {
	w.rec(vEv{Ev: "power"})
	p := "on"
	if w.state.Power != nil {
		p = *w.state.Power
	}
	switch p {
	case "raise":
		return PowerUnknown, errors.New("no daemon")
	case "on":
		return PowerOn, nil
	case "off":
		return PowerOff, nil
	}
	return PowerUnknown, nil
}

func (w *vWorld) overrides() *string {
	p := w.path("overrides")
	fi, err := os.Stat(p)
	if err != nil {
		return nil
	}
	s := "DIR"
	if !fi.IsDir() {
		b, _ := os.ReadFile(p)
		s = string(b)
	}
	return &s
}

func newWorldRouter(t *testing.T) (*vWorld, *Router) {
	home := t.TempDir()
	w := &vWorld{home: home, mono: 1000.0, wall: 1.8e9}
	_ = os.MkdirAll(filepath.Join(home, ".config", "arctis_manager"), 0o755)
	r := &Router{
		Tools: &pw.Tools{Run: w, Clock: w, ConfigDir: filepath.Join(home, ".config", "arctis_manager"),
			Log: slog.New(slog.NewTextHandler(io.Discard, nil))},
		Log: &streamguard.Logger{Min: 0, Out: io.Discard, Hook: func(rec streamguard.Record) {
			w.rec(vEv{Ev: "log", Level: int(rec.Level), Msg: rec.Msg})
		}},
		Power:          w.power,
		ProcRoot:       filepath.Join(home, "proc"),
		ReconfigMarker: filepath.Join(home, "run", "arctis_manager", "audio_reconfig"),
	}
	return w, r
}

// normV blanks exception texts, which Python and Go word differently.
func normV(evs []vEv, from, to string) []vEv {
	out := make([]vEv, len(evs))
	for i, e := range evs {
		e.HasOvr = false
		if from != "" {
			e.Msg = strings.ReplaceAll(e.Msg, from, to)
		}
		m := e.Msg
		for _, p := range []string{"Error: ", "Could not query headset power status: ", "Capture pass skipped: ",
			"pw-metadata failed: "} {
			if strings.HasPrefix(m, p) {
				m = p + "…"
			}
		}
		if strings.HasPrefix(m, "Steam launch detection: ") {
			if i := strings.Index(m, "/environ: "); i >= 0 {
				m = m[:i] + "/environ: …"
			}
		}
		if strings.HasPrefix(m, "Could not move capture stream '") {
			if i := strings.Index(m, "': "); i >= 0 {
				m = m[:i] + "': …"
			}
		}
		e.Msg = m
		out[i] = e
	}
	return out
}

func diffTrace(t *testing.T, name string, got, want []vEv) {
	t.Helper()
	if reflect.DeepEqual(got, want) {
		return
	}
	n := min(len(got), len(want))
	at := n
	for k := 0; k < n; k++ {
		if !reflect.DeepEqual(got[k], want[k]) {
			at = k
			break
		}
	}
	show := func(e []vEv, from int) string {
		var b strings.Builder
		for k := max(0, from-6); k < min(len(e), from+3); k++ {
			j, _ := json.Marshal(e[k])
			mark := "  "
			if k == from {
				mark = "> "
			}
			b.WriteString(mark + string(j) + "\n")
		}
		return b.String()
	}
	t.Errorf("%s: traces diverge at event %d (go %d events, py %d)\n--- go:\n%s--- py:\n%s",
		name, at, len(got), len(want), show(got, at), show(want, at))
}

func TestTickParity(t *testing.T) {
	p := loadVParity(t)
	for _, sc := range p.Ticks {
		w, r := newWorldRouter(t)
		for _, st := range sc.Steps {
			w.apply(st)
			err := r.ProcessTick()
			e := err != nil
			w.rec(vEv{Ev: "tick_end", Error: &e, Overrides: w.overrides()})
		}
		diffTrace(t, sc.Name, normV(w.trace, w.home, "HOME"), normV(sc.Trace, p.Home, "HOME"))
	}
}

type fakeEvents struct{ w *vWorld }

func (f fakeEvents) Listen(ctx context.Context, timeout float64) bool {
	w := f.w
	w.rec(vEv{Ev: "listen", Timeout: &timeout})
	if len(w.steps) == 0 {
		w.stopped = true
		w.cancel()
		return false
	}
	st := w.steps[0]
	w.steps = w.steps[1:]
	w.apply(st)
	return st.Listen == "disconnect"
}

func (f fakeEvents) Close() { f.w.rec(vEv{Ev: "close"}) }

func TestMainLoopParity(t *testing.T) {
	p := loadVParity(t)
	for _, sc := range p.Loops {
		w, r := newWorldRouter(t)
		w.apply(sc.Init)
		w.steps = sc.Steps
		ctx, cancel := context.WithCancel(context.Background())
		w.cancel = cancel
		err := r.Run(ctx, func() (Events, error) {
			w.rec(vEv{Ev: "connect"})
			return fakeEvents{w}, nil
		})
		cancel()
		if err != nil {
			t.Errorf("%s: %v", sc.Name, err)
		}
		w.stopped = false
		w.rec(vEv{Ev: "end", Overrides: w.overrides()})
		diffTrace(t, sc.Name, normV(w.trace, w.home, "HOME"), normV(sc.Trace, p.Home, "HOME"))
	}
}

func TestIsSinkEvent(t *testing.T) {
	for line, want := range map[string]bool{
		"Event 'new' on sink-input #12":      true,
		"Event 'change' on sink #3":          true,
		"Event 'remove' on source-output #4": false,
		"Event 'change' on client #39892":    false,
		"Event 'change' on server -1":        false,
		"garbage":                            false,
	} {
		if isSinkEvent(line) != want {
			t.Errorf("isSinkEvent(%q) != %v", line, want)
		}
	}
}

func TestPowerStatusParity(t *testing.T) {
	f, err := os.Open("testdata/parity.json.gz")
	if err != nil {
		t.Skip("testdata/parity.json.gz missing")
	}
	defer f.Close()
	r, _ := gzip.NewReader(f)
	var p struct {
		Power []struct {
			Body  string `json:"body"`
			Power string `json:"power"`
		} `json:"power"`
	}
	if err := json.NewDecoder(r).Decode(&p); err != nil {
		t.Fatal(err)
	}
	if len(p.Power) == 0 {
		t.Fatal("no power cases")
	}
	for _, c := range p.Power {
		got, err := PowerFromStatusJSON(c.Body)
		want := c.Power
		if want == "error" {
			if err == nil {
				t.Errorf("%s: no error", c.Body)
			}
			continue
		}
		if err != nil || string(got) != want {
			t.Errorf("%s: %v %v, want %s", c.Body, got, err, want)
		}
	}
}
