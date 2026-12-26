package server

import (
	"encoding/json"
	"fmt"
	"math"
	"os"
	"path/filepath"
	"reflect"
	"testing"
	"time"

	"github.com/loteran/arctis-sound-manager/go/internal/pw"
)

// testdata/home/parity.json comes from gen_parity.py: the Python Channels
// page's own functions fed the same inputs.
type homeParity struct {
	ToPct  [][3]int `json:"to_pct"`
	ToPos  [][3]int `json:"to_pos"`
	BarPos []struct {
		Levels   map[string]*int `json:"levels"`
		Chat     *int            `json:"chat"`
		Channels []string        `json:"channels"`
		Pos      *int            `json:"pos"`
	} `json:"bar_pos"`
	CardMinWidth [][2]int                        `json:"card_min_width"`
	Friendly     [][2]json.RawMessage            `json:"friendly"`
	Sinks        []pw.Sink                       `json:"sinks"`
	Inputs       []pw.SinkInput                  `json:"inputs"`
	Hidden       []string                        `json:"hidden"`
	UpdateApps   map[string][][4]json.RawMessage `json:"update_apps"`
	Unassigned   map[string][]struct {
		Key   string    `json:"key"`
		Label string    `json:"label"`
		Where string    `json:"where"`
		SI    int64     `json:"si_index"`
		PID   int       `json:"pid"`
		Hint  [3]string `json:"hint"`
	} `json:"unassigned"`
	Health []struct {
		Health map[string]any `json:"health"`
		Aware  bool           `json:"aware"`
		View   hHealthView    `json:"view"`
	} `json:"health"`
	Balance []struct {
		General map[string]any `json:"general"`
		Factors [2]float64     `json:"factors"`
		Rows    []struct {
			Names    []string  `json:"names"`
			Values   []float64 `json:"values"`
			Main     float64   `json:"main"`
			Channels []float64 `json:"channels"`
		} `json:"rows"`
	} `json:"balance"`
	MemorySteps []struct {
		ID    string   `json:"id"`
		Order []string `json:"order"`
	} `json:"memory_steps"`
	MemoryOrder   []string `json:"memory_order"`
	MemoryResolve []struct {
		Available  []string `json:"available"`
		Fallback   *string  `json:"fallback"`
		Resolved   *string  `json:"resolved"`
		IsFallback bool     `json:"is_fallback"`
	} `json:"memory_resolve"`
	Short [][2]string `json:"short"`
	Slug  [][2]string `json:"slug"`
}

func loadHomeParity(t *testing.T) homeParity {
	t.Helper()
	raw, err := os.ReadFile(filepath.Join("testdata", "home", "parity.json"))
	if err != nil {
		t.Fatal(err)
	}
	var p homeParity
	if err := json.Unmarshal(raw, &p); err != nil {
		t.Fatal(err)
	}
	return p
}

func TestHomeChatmixParity(t *testing.T) {
	p := loadHomeParity(t)
	for _, c := range p.ToPct {
		a, b := hChatmixBarToPercentages(c[0])
		if a != c[1] || b != c[2] {
			t.Errorf("to_pct(%d) = %d,%d want %d,%d", c[0], a, b, c[1], c[2])
		}
	}
	for _, c := range p.ToPos {
		if got := hChatmixPercentagesToBarPosition(c[0], c[1]); got != c[2] {
			t.Errorf("to_pos(%d,%d) = %d want %d", c[0], c[1], got, c[2])
		}
	}
	for _, c := range p.BarPos {
		got, ok := hChatmixBarPosition(c.Levels, c.Chat, c.Channels)
		if ok != (c.Pos != nil) || (ok && got != *c.Pos) {
			t.Errorf("bar_pos(%v) = %d,%v want %v", c.Channels, got, ok, c.Pos)
		}
	}
	for _, c := range p.CardMinWidth {
		if got := hCardMinWidth(c[0]); got != c[1] {
			t.Errorf("card_min_width(%d) = %d want %d", c[0], got, c[1])
		}
	}
}

func TestHomeAppsParity(t *testing.T) {
	p := loadHomeParity(t)
	for _, c := range p.Friendly {
		var props map[string]string
		var want string
		_ = json.Unmarshal(c[0], &props)
		_ = json.Unmarshal(c[1], &want)
		if got := hFriendlyAppName(props); got != want {
			t.Errorf("friendly(%v) = %q want %q", props, got, want)
		}
	}
	sinks := make([]hHSink, len(p.Sinks))
	byIdx := map[int64]hHSink{}
	for i, s := range p.Sinks {
		sinks[i] = hHSink{Sink: s}
		byIdx[s.Index] = sinks[i]
	}
	sel := map[string][]int64{"(1,)": {1}, "(1, 2)": {1, 2}, "(3,)": {3}, "()": {}}
	for key, idx := range sel {
		var sub []hHSink
		for _, i := range idx {
			sub = append(sub, byIdx[i])
		}
		got, _ := json.Marshal(hUpdateApps(p.Inputs, sub))
		var want []any
		for _, r := range p.UpdateApps[key] {
			var name string
			var si int64
			var pid int
			var hint [3]string
			_ = json.Unmarshal(r[0], &name)
			_ = json.Unmarshal(r[1], &si)
			_ = json.Unmarshal(r[2], &pid)
			_ = json.Unmarshal(r[3], &hint)
			want = append(want, hAppRow{name, si, pid, hint})
		}
		if want == nil {
			want = []any{}
		}
		w, _ := json.Marshal(want)
		if string(got) != string(w) {
			t.Errorf("update_apps%s:\n got %s\nwant %s", key, got, w)
		}
	}
	hidden := map[string]bool{}
	for _, h := range p.Hidden {
		hidden[h] = true
	}
	ext := byIdx[4]
	for key, extp := range map[string]*hHSink{"noext": nil, "ext4": &ext} {
		got := hCollectUnassigned(p.Inputs, sinks, extp, hidden)
		want := p.Unassigned[key]
		if len(got) != len(want) {
			t.Fatalf("unassigned %s: %d rows want %d (%+v)", key, len(got), len(want), got)
		}
		for i, g := range got {
			w := want[i]
			if g.Key != w.Key || g.Label != w.Label || g.Where != w.Where || g.SI != w.SI || g.PID != w.PID || g.Hint != w.Hint {
				t.Errorf("unassigned %s[%d] = %+v want %+v", key, i, g, w)
			}
		}
	}
}

func TestHomeHealthParity(t *testing.T) {
	p := loadHomeParity(t)
	naive := time.Date(2026, 12, 7, 12, 0, 0, 0, time.Local)
	aware := time.Date(2026, 12, 7, 12, 0, 0, 0, time.UTC)
	for i, c := range p.Health {
		now := naive
		if c.Aware {
			now = aware
		}
		got := hHealthViewOf(c.Health, now)
		if !reflect.DeepEqual(got, c.View) {
			g, _ := json.Marshal(got)
			w, _ := json.Marshal(c.View)
			t.Errorf("health[%d]:\n got %s\nwant %s", i, g, w)
		}
	}
}

func TestHomeBalanceParity(t *testing.T) {
	p := loadHomeParity(t)
	near := func(a, b float64) bool { return math.Abs(a-b) < 1e-12 }
	for _, c := range p.Balance {
		f := hBalanceLevels(c.General)
		if !near(f[0], c.Factors[0]) || !near(f[1], c.Factors[1]) {
			t.Errorf("levels(%v) = %v want %v", c.General, f, c.Factors)
		}
		for _, r := range c.Rows {
			s := hHSink{Sink: pw.Sink{Volume: r.Values}, Channels: r.Names}
			if got := hMainVolume(s, f); !near(got, r.Main) {
				t.Errorf("main_volume(%v %v, %v) = %v want %v", r.Names, r.Values, f, got, r.Main)
			}
			got := hBalanceChannelValues(hChannelNames(s), 0.6, f)
			for i := range got {
				if !near(got[i], r.Channels[i]) {
					t.Errorf("channel_values(%v, %v) = %v want %v", r.Names, f, got, r.Channels)
					break
				}
			}
		}
	}
}

func TestHomeOutputMemoryParity(t *testing.T) {
	p := loadHomeParity(t)
	var m hOutputMemory
	for i, s := range p.MemorySteps {
		m.remember(s.ID)
		if fmt.Sprint(m.Order) != fmt.Sprint(s.Order) {
			t.Fatalf("step %d remember(%q): %v want %v", i, s.ID, m.Order, s.Order)
		}
	}
	m = hOutputMemory{Order: p.MemoryOrder}
	for _, c := range p.MemoryResolve {
		fb := ""
		if c.Fallback != nil {
			fb = *c.Fallback
		}
		want := ""
		if c.Resolved != nil {
			want = *c.Resolved
		}
		got := m.resolve(c.Available, fb)
		if got != want || m.isFallback(got) != c.IsFallback {
			t.Errorf("resolve(%v, %q) = %q,%v want %q,%v", c.Available, fb, got, m.isFallback(got), want, c.IsFallback)
		}
	}
	if m.preferred() != "x" {
		t.Errorf("preferred = %q", m.preferred())
	}
}

func TestHomeShortAndSlugParity(t *testing.T) {
	p := loadHomeParity(t)
	for _, c := range p.Short {
		if got := hShortLabel(c[0], 28); got != c[1] {
			t.Errorf("short(%q) = %q want %q", c[0], got, c[1])
		}
	}
	for _, c := range p.Slug {
		if got := hProfileSlug(c[0]); got != c[1] {
			t.Errorf("slug(%q) = %q want %q", c[0], got, c[1])
		}
	}
}
