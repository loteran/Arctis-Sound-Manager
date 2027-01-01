package chargingcase

import (
	"encoding/json"
	"errors"
	"io"
	"log/slog"
	"os"
	"slices"
	"testing"
	"time"

	"github.com/loteran/arctis-sound-manager/go/internal/pyfmt"
)

type script struct {
	Present      bool  `json:"present"`
	Interfaces   []int `json:"interfaces"`
	HasIn        bool  `json:"has_in"`
	KernelActive bool  `json:"kernel_active"`
	Reads        []any `json:"reads"`
	Polls        int   `json:"polls"`
}

type parity struct {
	ParseFrame []struct {
		Frame  []byte  `json:"frame"`
		Parsed [][]any `json:"parsed"`
	} `json:"parse_frame"`
	ChooseInterface []struct {
		Pages  [][]*int `json:"pages"`
		Page   *int     `json:"page"`
		Index  int      `json:"index"`
		Chosen int      `json:"chosen"`
	} `json:"choose_interface"`
	Status []struct {
		State    [][]any `json:"state"`
		Without  [][]any `json:"without"`
		Category [][]any `json:"category"`
	} `json:"status"`
	Monitor []struct {
		PID  int `json:"pid"`
		Case struct {
			ProductIDs []int `json:"product_ids"`
			Page       *int  `json:"page"`
			Index      int   `json:"index"`
		} `json:"case"`
		Pages     [][]*int `json:"pages"`
		Script    script   `json:"script"`
		Events    [][]any  `json:"events"`
		Snapshots []struct {
			State    [][]any `json:"state"`
			StateFor [][]any `json:"state_for"`
		} `json:"snapshots"`
		After        [][]any `json:"after"`
		WorkersAfter int     `json:"workers_after"`
	} `json:"monitor"`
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

// pairsJSON renders an Obj as Python's [[k, v], ...] for comparison.
func pairsJSON(o pyfmt.Obj) string {
	out := make([][]any, 0, len(o))
	for _, kv := range o {
		out = append(out, []any{kv.Key, kv.Value})
	}
	return asJSON(out)
}

func asJSON(v any) string {
	b, _ := json.Marshal(v)
	var x any
	_ = json.Unmarshal(b, &x)
	b, _ = json.Marshal(x)
	return string(b)
}

func objOf(pairs [][]any) pyfmt.Obj {
	o := pyfmt.Obj{}
	for _, p := range pairs {
		v := p[1]
		if f, ok := v.(float64); ok {
			v = int(f)
		}
		o.Set(p[0].(string), v)
	}
	return o
}

func TestParseFrameParity(t *testing.T) {
	p := load(t)
	for i, c := range p.ParseFrame {
		if got := pairsJSON(ParseFrame(c.Frame)); got != asJSON(c.Parsed) {
			t.Errorf("frame %d %v: go %s py %s", i, c.Frame, got, asJSON(c.Parsed))
		}
	}
	t.Logf("%d frames", len(p.ParseFrame))
}

func pagesOf(l [][]*int) map[int]*int {
	m := map[int]*int{}
	for _, kv := range l {
		m[*kv[0]] = kv[1]
	}
	return m
}

func TestChooseInterfaceParity(t *testing.T) {
	p := load(t)
	for i, c := range p.ChooseInterface {
		got := ChooseInterface(pagesOf(c.Pages), CaseConfig{HIDUsagePage: c.Page, CommandInterfaceIndex: c.Index})
		if got != c.Chosen {
			t.Errorf("case %d: go %d py %d", i, got, c.Chosen)
		}
	}
	t.Logf("%d cases", len(p.ChooseInterface))
}

func TestStatusParity(t *testing.T) {
	p := load(t)
	for i, c := range p.Status {
		w := WithoutUnseatedBuds(objOf(c.State))
		if pairsJSON(w) != asJSON(c.Without) {
			t.Errorf("case %d without: go %s py %s", i, pairsJSON(w), asJSON(c.Without))
		}
		if got := pairsJSON(StatusCategory(w)); got != asJSON(c.Category) {
			t.Errorf("case %d category: go %s py %s", i, got, asJSON(c.Category))
		}
	}
	t.Logf("%d cases", len(p.Status))
}

type fakeUSB struct {
	s      *script
	events *[][]any
	dev    *fakeDev
}

func (f *fakeUSB) Present() ([][2]int, error) { return nil, nil }
func (f *fakeUSB) Open(vid, pid int) (Device, error) {
	*f.events = append(*f.events, []any{"find", vid, pid})
	if !f.s.Present {
		return nil, nil
	}
	return f.dev, nil
}

type fakeDev struct {
	s      *script
	pages  map[int]*int
	reads  []any
	events *[][]any
}

func (d *fakeDev) ev(e ...any) { *d.events = append(*d.events, e) }

func (d *fakeDev) InterfacePages() (map[int]*int, error) { return d.pages, nil }
func (d *fakeDev) InEndpoint(iface int) (int, int, bool, error) {
	if !slices.Contains(d.s.Interfaces, iface) {
		return 0, 0, false, errors.New("KeyError")
	}
	if !d.s.HasIn {
		return 0, 0, false, nil
	}
	return 0x84, 64, true, nil
}
func (d *fakeDev) KernelDriverActive(iface int) (bool, error) {
	d.ev("kernel_active?", iface)
	return d.s.KernelActive, nil
}
func (d *fakeDev) DetachKernelDriver(iface int) error { d.ev("detach", iface); return nil }
func (d *fakeDev) ClaimInterface(iface int) error     { d.ev("claim", iface); return nil }
func (d *fakeDev) CtrlTransfer(rt, req, value, index int, data []byte) error {
	sum := 0
	for _, b := range data[1:] {
		sum += int(b)
	}
	d.ev("ctrl", rt, req, value, index, data[0], len(data), sum)
	return nil
}
func (d *fakeDev) Read(ep, size int, timeout time.Duration) ([]byte, error) {
	d.ev("read", ep, size, timeout.Milliseconds())
	var r any = "timeout"
	if len(d.reads) > 0 {
		r, d.reads = d.reads[0], d.reads[1:]
	}
	switch r {
	case "timeout":
		return nil, ErrReadTimeout
	case "error":
		return nil, errors.New("gone")
	}
	l := r.([]any)
	f := make([]byte, len(l))
	for i, x := range l {
		f[i] = byte(x.(float64))
	}
	return f, nil
}
func (d *fakeDev) ReleaseInterface(iface int) error   { d.ev("release", iface); return nil }
func (d *fakeDev) AttachKernelDriver(iface int) error { d.ev("attach", iface); return nil }
func (d *fakeDev) Dispose()                           { d.ev("dispose") }

func TestMonitorParity(t *testing.T) {
	p := load(t)
	polls := 0
	for mi, mc := range p.Monitor {
		var events [][]any
		s := mc.Script
		dev := &fakeDev{s: &s, pages: pagesOf(mc.Pages), reads: append([]any(nil), s.Reads...), events: &events}
		c := &CaseConfig{ProductIDs: mc.Case.ProductIDs, HIDUsagePage: mc.Case.Page, CommandInterfaceIndex: mc.Case.Index}
		prof := Profile{VendorID: SteelSeries, Case: c}
		m := NewMonitor(func() []Profile { return []Profile{prof} }, &fakeUSB{s: &s, events: &events, dev: dev},
			slog.New(slog.NewTextHandler(io.Discard, nil)))
		var snaps []string
		var snapsFor []string
		stop := make(chan struct{})
		m.Wait = func(st <-chan struct{}, d time.Duration) bool {
			events = append(events, []any{"wait", d.Seconds()})
			snaps = append(snaps, pairsJSON(m.state[mc.PID]))
			snapsFor = append(snapsFor, pairsJSON(m.StateFor(&prof)))
			if len(snaps) >= s.Polls {
				close(stop)
				return true
			}
			return false
		}
		m.workers[mc.PID] = stop
		m.run(SteelSeries, mc.PID, *c, stop)
		// Python logs a warning for a missing IN endpoint; Go too, not an event.
		want := [][]any{}
		for _, e := range mc.Events {
			if e[0] != "warning" {
				want = append(want, e)
			}
		}
		if asJSON(events) != asJSON(want) {
			t.Fatalf("monitor %d events:\n go %s\n py %s", mi, asJSON(events), asJSON(want))
		}
		if len(snaps) != len(mc.Snapshots) {
			t.Fatalf("monitor %d: %d polls, py %d", mi, len(snaps), len(mc.Snapshots))
		}
		for i, sn := range mc.Snapshots {
			if snaps[i] != asJSON(sn.State) || snapsFor[i] != asJSON(sn.StateFor) {
				t.Fatalf("monitor %d poll %d:\n go %s / %s\n py %s / %s", mi, i, snaps[i], snapsFor[i], asJSON(sn.State), asJSON(sn.StateFor))
			}
		}
		if len(m.state) != len(mc.After) || len(m.workers) != mc.WorkersAfter {
			t.Fatalf("monitor %d: state/workers not cleared", mi)
		}
		polls += len(snaps)
	}
	t.Logf("%d monitor runs, %d polls", len(p.Monitor), polls)
}

func TestConnectDisconnectLifecycle(t *testing.T) {
	var events [][]any
	s := script{Present: true, Interfaces: []int{0}, HasIn: true, Polls: 1 << 30}
	dev := &fakeDev{s: &s, pages: map[int]*int{}, events: &events}
	c := &CaseConfig{ProductIDs: []int{0x12E0}}
	m := NewMonitor(func() []Profile { return []Profile{{VendorID: SteelSeries, Case: c}} },
		&fakeUSB{s: &s, events: &events, dev: dev}, slog.New(slog.NewTextHandler(io.Discard, nil)))
	if !m.IsCase(SteelSeries, 0x12E0) || m.IsCase(SteelSeries, 0x12E1) || m.IsCase(0x1234, 0x12E0) {
		t.Fatal("IsCase")
	}
	started := make(chan struct{}, 1)
	m.Wait = func(st <-chan struct{}, d time.Duration) bool {
		select {
		case started <- struct{}{}:
		default:
		}
		<-st
		return true
	}
	m.OnDeviceConnected(SteelSeries, 0x12E0)
	m.OnDeviceConnected(SteelSeries, 0x12E0) // second worker refused
	<-started
	m.OnDeviceDisconnected(SteelSeries, 0x12E0)
	for range 200 {
		m.mu.Lock()
		n := len(m.workers)
		m.mu.Unlock()
		if n == 0 {
			return
		}
		time.Sleep(5 * time.Millisecond)
	}
	t.Fatal("worker did not stop")
}
