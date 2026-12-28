package session

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"log/slog"
	"os"
	"reflect"
	"testing"
)

type world struct {
	Names       any                       `json:"names"`
	Players     map[string]map[string]any `json:"players"`
	Display     any                       `json:"display"`
	Hints       map[string]map[string]any `json:"hints"`
	Screensaver any                       `json:"screensaver"`
}

type parity struct {
	ActiveChannels []struct {
		Dump   json.RawMessage `json:"dump"`
		Active []string        `json:"active"`
	} `json:"active_channels"`
	IdleTracker []struct {
		Args []float64 `json:"args"`
		Seq  []struct {
			Op       string  `json:"op"`
			Now      float64 `json:"now"`
			Active   bool    `json:"active"`
			Ret      any     `json:"ret"`
			State    string  `json:"state"`
			Disarmed bool    `json:"disarmed"`
		} `json:"seq"`
	} `json:"idle_tracker"`
	FormatNowPlaying []struct {
		MD   json.RawMessage `json:"md"`
		Text string          `json:"text"`
	} `json:"format_now_playing"`
	DesktopSession []struct {
		World world `json:"world"`
		Ops   []struct {
			Op    string           `json:"op"`
			World *world           `json:"world"`
			Ret   any              `json:"ret"`
			Calls []map[string]any `json:"calls"`
		} `json:"ops"`
	} `json:"desktop_session"`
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

func TestActiveChannelsParity(t *testing.T) {
	p := load(t)
	for i, c := range p.ActiveChannels {
		for _, useNumber := range []bool{true, false} {
			dec := json.NewDecoder(bytes.NewReader(c.Dump))
			if useNumber {
				dec.UseNumber()
			}
			var dump []any
			if err := dec.Decode(&dump); err != nil {
				t.Fatal(err)
			}
			got := ActiveChannels(dump)
			want := c.Active
			if want == nil {
				want = []string{}
			}
			// Without UseNumber a float id (5.0) is indistinguishable from
			// an int one; only the UseNumber decode must match exactly.
			if useNumber && !reflect.DeepEqual(got, want) {
				t.Errorf("dump %d: go %v py %v", i, got, want)
			}
		}
	}
	t.Logf("%d dumps", len(p.ActiveChannels))
}

func TestIdleTrackerParity(t *testing.T) {
	p := load(t)
	n := 0
	for ti, tc := range p.IdleTracker {
		tr := DefaultIdleTracker()
		if len(tc.Args) == 3 {
			tr = NewIdleTracker(tc.Args[0], tc.Args[1], int(tc.Args[2]))
		}
		for si, s := range tc.Seq {
			var got any
			if s.Op == "wake" {
				got = tr.Wake(s.Now)
			} else {
				got = tr.Feed(s.Now, s.Active)
			}
			if got != s.Ret || tr.State != s.State || tr.Disarmed != s.Disarmed {
				t.Fatalf("tracker %d step %d: go %v/%s/%v py %v/%s/%v", ti, si, got, tr.State, tr.Disarmed, s.Ret, s.State, s.Disarmed)
			}
			n++
		}
	}
	t.Logf("%d trackers, %d steps", len(p.IdleTracker), n)
}

func TestFormatNowPlayingParity(t *testing.T) {
	p := load(t)
	for i, c := range p.FormatNowPlaying {
		dec := json.NewDecoder(bytes.NewReader(c.MD))
		dec.UseNumber()
		var md map[string]any
		if err := dec.Decode(&md); err != nil {
			t.Fatal(err)
		}
		if got := FormatNowPlaying(md); got != c.Text {
			t.Errorf("case %d %v: go %q py %q", i, c.MD, got, c.Text)
		}
	}
	t.Logf("%d cases", len(p.FormatNowPlaying))
}

type fakeBus struct {
	w     *world
	calls []map[string]any
}

var errFake = errors.New("timeout")

func (f *fakeBus) Call(_ context.Context, bus Bus, dest, path, iface, member string, args ...any) ([]any, error) {
	body := make([]any, len(args))
	copy(body, args)
	f.calls = append(f.calls, map[string]any{"bus": bus.String(), "dest": dest, "path": path,
		"iface": iface, "member": member, "body": body})
	w := f.w
	switch member {
	case "ListNames":
		if w.Names == "raise" {
			return nil, errFake
		}
		if w.Names == nil {
			return nil, nil
		}
		return []any{w.Names}, nil
	case "GetActive":
		if w.Screensaver == "raise" {
			return nil, errFake
		}
		if w.Screensaver == nil {
			return nil, nil
		}
		return w.Screensaver.([]any), nil
	case "Get":
		prop := args[1].(string)
		if pl, ok := w.Players[dest]; ok {
			if v, ok := pl[prop]; ok {
				return []any{v}, nil
			}
			return nil, nil
		}
		switch prop {
		case "Display":
			if w.Display == "raise" {
				return nil, errFake
			}
			if w.Display == nil {
				return nil, nil
			}
			return []any{w.Display}, nil
		case "LockedHint", "IdleHint":
			if h, ok := w.Hints[path]; ok {
				return []any{h[prop]}, nil
			}
		}
	}
	return nil, nil
}

func asJSON(v any) string {
	b, _ := json.Marshal(v)
	return string(b)
}

func TestDesktopSessionParity(t *testing.T) {
	p := load(t)
	n := 0
	for si, sc := range p.DesktopSession {
		w := sc.World
		bus := &fakeBus{w: &w}
		d := New(bus, slog.New(slog.NewTextHandler(io.Discard, nil)))
		for oi, op := range sc.Ops {
			if op.Op == "world" {
				bus.w = op.World
				continue
			}
			bus.calls = nil
			var got any
			if op.Op == "now_playing" {
				got = d.NowPlaying()
			} else {
				got = d.UserAway()
			}
			if got != op.Ret {
				t.Fatalf("session %d op %d %s: go %v py %v", si, oi, op.Op, got, op.Ret)
			}
			if asJSON(bus.calls) != asJSON(op.Calls) {
				t.Fatalf("session %d op %d calls:\n go %s\n py %s", si, oi, asJSON(bus.calls), asJSON(op.Calls))
			}
			n++
		}
		d.Close()
	}
	t.Logf("%d sessions, %d queries", len(p.DesktopSession), n)
}
