package health

import (
	"encoding/json"
	"errors"
	"io"
	"log/slog"
	"os"
	"reflect"
	"testing"
	"time"

	"github.com/loteran/arctis-sound-manager/go/internal/pyfmt"
)

func quiet() *slog.Logger { return slog.New(slog.NewTextHandler(io.Discard, nil)) }

type parity struct {
	AudioHealth [][]struct {
		Kind        string `json:"kind"`
		Mono        float64
		Wall        float64
		OK          bool  `json:"ok"`
		Auto        bool  `json:"auto"`
		ExplicitNow bool  `json:"explicit_now"`
		Run         bool  `json:"run"`
		Restart     []any `json:"restart"`
		Total       int   `json:"total"`
		What        string
		Ret         any            `json:"ret"`
		State       string         `json:"state"`
		Failures    int            `json:"failures"`
		LastRepair  map[string]any `json:"last_repair"`
	} `json:"audio_health"`
	HealthJSON []struct {
		Absent    bool    `json:"absent"`
		Online    any     `json:"online"`
		Transport *string `json:"transport"`
		FC        string  `json:"fc"`
		Findings  any     `json:"findings"`
		Failures  int     `json:"failures"`
		Wall      float64 `json:"wall"`
		Repair    *struct {
			What string `json:"what"`
			Auto bool   `json:"auto"`
		} `json:"repair"`
		JSON string `json:"json"`
	} `json:"health_json"`
	Ticks []struct {
		Auto bool `json:"auto"`
		Seq  []struct {
			Clock     float64          `json:"clock"`
			Pulse     int              `json:"pulse"`
			Active    bool             `json:"active"`
			RestartOK bool             `json:"restart_ok"`
			PwOK      bool             `json:"pw_ok"`
			Events    []map[string]any `json:"events"`
			FC        string           `json:"fc"`
			State     string           `json:"state"`
		} `json:"seq"`
	} `json:"ticks"`
	Xrun []struct {
		Iters []struct {
			Quantum int `json:"quantum"`
			Sample  any `json:"sample"`
		} `json:"iters"`
		NotifiedAt []int `json:"notified_at"`
	} `json:"xrun"`
	Notify struct {
		Argv    []string `json:"argv"`
		Timeout float64  `json:"timeout"`
	} `json:"notify"`
	StatusNotes []struct {
		DriverKnown bool    `json:"driver_known"`
		Driver      *string `json:"driver"`
		Events      []struct {
			Kind  string     `json:"kind"`
			Errno *int       `json:"errno"`
			Repr  string     `json:"repr"`
			Logs  [][]string `json:"logs"`
		} `json:"events"`
	} `json:"status_notes"`
}

func load(t *testing.T) parity {
	raw, err := os.ReadFile("testdata/parity.json")
	if err != nil {
		t.Skip("testdata/parity.json missing; run gen_parity.py")
	}
	var p parity
	if err := json.Unmarshal(raw, &p); err != nil {
		t.Fatal(err)
	}
	return p
}

func restartFn(queue *[]any) func(string) (bool, error) {
	return func(string) (bool, error) {
		r := any(true)
		if len(*queue) > 0 {
			r, *queue = (*queue)[0], (*queue)[1:]
		}
		if r == "raise" {
			return false, errors.New("boom")
		}
		return r.(bool), nil
	}
}

func asJSON(v any) string {
	b, _ := json.Marshal(v)
	var x any
	_ = json.Unmarshal(b, &x)
	b, _ = json.Marshal(x)
	return string(b)
}

func TestAudioHealthParity(t *testing.T) {
	p := load(t)
	n := 0
	for si, seq := range p.AudioHealth {
		var mono, wall float64
		var queue []any
		h := NewAudioHealth(func() float64 { return mono }, func() float64 { return wall }, restartFn(&queue), quiet())
		for oi, op := range seq {
			mono, wall = op.Mono, op.Wall
			var got any
			switch op.Kind {
			case "dump":
				var step string
				if op.ExplicitNow {
					step = h.RecordPwDumpAt(op.OK, op.Mono, op.Auto)
				} else {
					step = h.RecordPwDump(op.OK, op.Auto)
				}
				if step != "" {
					got = step
				}
				if op.Run {
					queue = append([]any(nil), op.Restart...)
					h.RunStep(step, true)
				}
			case "pulse":
				h.RecordPulseTimeouts(op.Total)
			case "step":
				queue = append([]any(nil), op.Restart...)
				got = h.RunStep(op.What, op.Auto)
			case "repair":
				queue = append([]any(nil), op.Restart...)
				got = h.RepairNow().JSON()
			}
			if !reflect.DeepEqual(got, op.Ret) {
				t.Fatalf("seq %d op %d %s: ret go %#v py %#v", si, oi, op.Kind, got, op.Ret)
			}
			if h.State() != op.State || h.ConsecutiveFailures() != op.Failures {
				t.Fatalf("seq %d op %d: state %s/%d py %s/%d", si, oi, h.State(), h.ConsecutiveFailures(), op.State, op.Failures)
			}
			lr := h.LastRepairJSON()
			var gotLR any
			if lr != nil {
				gotLR = lr
			}
			var wantLR any
			if op.LastRepair != nil {
				wantLR = op.LastRepair
			}
			if asJSON(gotLR) != asJSON(wantLR) {
				t.Fatalf("seq %d op %d: last_repair go %s py %s", si, oi, asJSON(gotLR), asJSON(wantLR))
			}
			n++
		}
	}
	t.Logf("%d sequences, %d ops", len(p.AudioHealth), n)
}

func TestHealthJSONParity(t *testing.T) {
	p := load(t)
	for i, c := range p.HealthJSON {
		h := NewAudioHealth(func() float64 { return 0 }, func() float64 { return c.Wall }, func(string) (bool, error) { return true, nil }, quiet())
		for k := range c.Failures {
			h.RecordPwDumpAt(false, float64(k), true)
		}
		if c.Repair != nil {
			h.RunStep(c.Repair.What, c.Repair.Auto)
		}
		s := Snapshot{DeviceAbsent: c.Absent, IsOnline: func() (bool, error) {
			if c.Online == "raise" {
				return false, errors.New("x")
			}
			return c.Online.(bool), nil
		}}
		if c.Transport != nil && *c.Transport != "missing" {
			s.Transport = *c.Transport
		}
		if c.FC != "missing" {
			s.FilterChainState = c.FC
		}
		if l, ok := c.Findings.([]any); ok {
			for _, x := range l {
				s.SettingsFindings = append(s.SettingsFindings, x.(string))
			}
		}
		if got := HealthJSON(h, s); got != c.JSON {
			t.Errorf("case %d:\n go %s\n py %s", i, got, c.JSON)
		}
	}
	t.Logf("%d cases", len(p.HealthJSON))
}

func TestTickParity(t *testing.T) {
	p := load(t)
	n := 0
	for ti, tc := range p.Ticks {
		var clock float64
		var events []map[string]any
		pulse, active, restartOK := 0, true, true
		h := NewAudioHealth(func() float64 { return clock }, func() float64 { return 1.7e9 }, func(w string) (bool, error) {
			events = append(events, map[string]any{"ev": "restart", "what": w})
			return restartOK, nil
		}, quiet())
		tk := &Ticker{Health: h, Log: quiet(), Clock: func() float64 { return clock },
			PulseTimeouts: func() int { return pulse }, AutoRepair: func() bool { return tc.Auto },
			IsActive: func(s string) bool {
				events = append(events, map[string]any{"ev": "is_active", "svc": s})
				return active
			}}
		for si, s := range tc.Seq {
			clock, pulse, active, restartOK = s.Clock, s.Pulse, s.Active, s.RestartOK
			events = nil
			tk.Tick(s.PwOK)
			if asJSON(events) != asJSON(s.Events) && len(events)+len(s.Events) > 0 {
				t.Fatalf("tick %d.%d events go %v py %v", ti, si, events, s.Events)
			}
			if tk.FilterChainState() != s.FC || h.State() != s.State {
				t.Fatalf("tick %d.%d fc %s state %s, py %s %s", ti, si, tk.FilterChainState(), h.State(), s.FC, s.State)
			}
			n++
		}
	}
	t.Logf("%d tick sequences, %d ticks", len(p.Ticks), n)
}

func TestXrunParity(t *testing.T) {
	p := load(t)
	notified := 0
	for xi, x := range p.Xrun {
		var w XrunWatch
		got := []int{}
		for i, it := range x.Iters {
			sample := func() (map[string]int, error) {
				if it.Sample == "raise" {
					return nil, errors.New("pw-top")
				}
				m := map[string]int{}
				for k, v := range it.Sample.(map[string]any) {
					m[k] = int(v.(float64))
				}
				return m, nil
			}
			if fire, _ := w.Step(it.Quantum != 0, sample, quiet()); fire {
				got = append(got, i)
			}
		}
		want := x.NotifiedAt
		if want == nil {
			want = []int{}
		}
		if !reflect.DeepEqual(got, want) {
			t.Errorf("xrun %d: notified at %v, py %v", xi, got, want)
		}
		notified += len(want)
	}
	t.Logf("%d xrun runs (%d notifying)", len(p.Xrun), notified)
	if !reflect.DeepEqual(p.Notify.Argv, NotifyXrunsArgv) || p.Notify.Timeout != NotifyXrunTimeout.Seconds() {
		t.Errorf("notify argv %q py %q", NotifyXrunsArgv, p.Notify.Argv)
	}
	var argv []string
	var to time.Duration
	NotifyXruns(func(a []string, d time.Duration) error { argv, to = a, d; return nil }, quiet())
	if len(argv) != 5 || to != 5*time.Second {
		t.Error("NotifyXruns")
	}
}

func TestStatusNotesParity(t *testing.T) {
	p := load(t)
	n := 0
	for ci, c := range p.StatusNotes {
		var notes StatusPollNotes
		var driver func() string
		if c.DriverKnown {
			d := "None"
			if c.Driver != nil {
				d = *c.Driver
			}
			driver = func() string { return d }
		}
		for ei, e := range c.Events {
			var msg string
			var logged bool
			level := "warning"
			if e.Kind == "error" {
				errno := -1
				if e.Errno != nil {
					errno = *e.Errno
				}
				msg, logged = notes.Error(errno, e.Repr, driver)
			} else {
				level = "info"
				msg, logged = notes.OK()
			}
			var got [][]string
			if logged {
				got = [][]string{{level, msg}}
			}
			if len(got)+len(e.Logs) > 0 && !reflect.DeepEqual(got, e.Logs) {
				t.Fatalf("notes %d.%d: go %q py %q", ci, ei, got, e.Logs)
			}
			n++
		}
	}
	t.Logf("%d note sequences, %d events", len(p.StatusNotes), n)
}

func TestIsoUTC(t *testing.T) {
	for in, want := range map[float64]string{1.7e9: "2023-11-14T22:13:20+00:00", 1700000000.5: "2023-11-14T22:13:20.500000+00:00"} {
		if got := IsoUTC(in); got != want {
			t.Errorf("%v: %s", in, got)
		}
	}
	_ = pyfmt.Obj{}
}
