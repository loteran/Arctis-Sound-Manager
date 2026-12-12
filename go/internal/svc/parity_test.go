package svc

import (
	"encoding/json"
	"errors"
	"io"
	"log/slog"
	"os"
	"path/filepath"
	"reflect"
	"strconv"
	"testing"
	"time"

	"golang.org/x/sys/unix"
)

type pyResp struct {
	RC     int    `json:"rc"`
	Stdout string `json:"stdout"`
	Stderr string `json:"stderr"`
	Exc    string `json:"exc"`
}

type pyOp struct {
	Op       string         `json:"op"`
	Services []string       `json:"services"`
	Service  string         `json:"service"`
	Kw       map[string]any `json:"kw"`
	Coalesce any            `json:"coalesce"`
	Now      bool           `json:"now"`
	Delay    float64        `json:"delay"`
	Argv     []string       `json:"argv"`
	Timeout  *float64       `json:"timeout"`
}

type pyCase struct {
	Init      string           `json:"init"`
	Which     []string         `json:"which"`
	Op        pyOp             `json:"op"`
	Responses []pyResp         `json:"responses"`
	Events    []map[string]any `json:"events"`
	Result    any              `json:"result"`
}

func quiet() *slog.Logger { return slog.New(slog.NewTextHandler(io.Discard, nil)) }

func secs(d time.Duration) any {
	if d == 0 {
		return nil
	}
	return d.Seconds()
}

func dur(v any) time.Duration {
	f, _ := v.(float64)
	return time.Duration(f * float64(time.Second))
}

func TestParityWithPython(t *testing.T) {
	raw, err := os.ReadFile("testdata/parity.json")
	if err != nil {
		t.Skip("testdata/parity.json missing; run gen_parity.py")
	}
	var cases []pyCase
	if err := json.Unmarshal(raw, &cases); err != nil {
		t.Fatal(err)
	}
	for i, pc := range cases {
		var events []map[string]any
		responses := append([]pyResp(nil), pc.Responses...)
		which := map[string]bool{}
		for _, w := range pc.Which {
			which[w] = true
		}
		c := &Controller{
			Log:        quiet(),
			DetectInit: func() string { return pc.Init },
			LookPath: func(n string) string {
				if which[n] {
					return "/usr/bin/" + n
				}
				return ""
			},
			Run: func(cmd Cmd) (Result, error) {
				events = append(events, map[string]any{"ev": "run", "argv": anyList(cmd.Argv),
					"timeout": secs(cmd.Timeout), "capture": cmd.Capture})
				r := responses[0]
				if len(responses) > 1 {
					responses = responses[1:]
				}
				switch r.Exc {
				case "notfound":
					return Result{}, ErrNotFound
				case "timeout":
					return Result{}, ErrTimeout
				case "oserror":
					return Result{}, errors.New("boom")
				}
				return Result{RC: r.RC, Stdout: r.Stdout, Stderr: r.Stderr}, nil
			},
			Spawn: func(argv []string) error {
				events = append(events, map[string]any{"ev": "spawn", "argv": anyList(argv)})
				return nil
			},
			BeginReconfig: func() error {
				events = append(events, map[string]any{"ev": "begin"})
				return nil
			},
			QuiesceFilterChain: func() error {
				events = append(events, map[string]any{"ev": "quiesce"})
				return nil
			},
			DinitEnabled: func(s string) bool {
				events = append(events, map[string]any{"ev": "dinit_enabled", "svc": s})
				return s == "arctis-manager"
			},
		}
		c.shouldRestartFC = func() (bool, error) {
			events = append(events, map[string]any{"ev": "coalesce"})
			switch pc.Op.Coalesce {
			case "raise":
				return false, errors.New("x")
			case false:
				return false, nil
			}
			return true, nil
		}
		var got any
		op := pc.Op
		o := Opts{}
		if op.Kw != nil {
			o.Timeout = dur(op.Kw["timeout"])
			o.Capture, _ = op.Kw["capture"].(bool)
			o.Force, _ = op.Kw["force"].(bool)
		}
		switch op.Op {
		case "restart":
			got = c.Restart(o, op.Services...)
		case "start":
			got = c.Start(o, op.Services...)
		case "stop":
			got = c.Stop(o, op.Services...)
		case "enable":
			got = c.Enable(op.Service, op.Now)
		case "disable":
			got = c.Disable(op.Service)
		case "is_active":
			got = c.IsActive(op.Service)
		case "is_enabled":
			got = c.IsEnabled(op.Service)
		case "nrestarts":
			if n, ok := c.NRestarts(op.Service); ok {
				got = float64(n)
			}
		case "restart_detached":
			c.RestartDetached(op.Delay, op.Services...)
		case "daemon_reload":
			got = c.DaemonReload()
		case "run_raw":
			var to time.Duration
			if op.Timeout != nil {
				to = dur(*op.Timeout)
			}
			if r := c.RunRaw(op.Argv, to); r != nil {
				got = map[string]any{"rc": float64(r.RC), "stdout": r.Stdout, "stderr": r.Stderr}
			}
		default:
			t.Fatalf("unknown op %q", op.Op)
		}
		if len(events)+len(pc.Events) > 0 && !reflect.DeepEqual(normEvents(events), normEvents(pc.Events)) {
			t.Errorf("case %d %+v %s: events\n go %v\n py %v", i, op, pc.Init, events, pc.Events)
		}
		if !reflect.DeepEqual(got, pc.Result) {
			t.Errorf("case %d %+v %s %v: result go %v py %v", i, op, pc.Init, pc.Which, got, pc.Result)
		}
	}
	t.Logf("%d cases checked", len(cases))
}

func anyList(s []string) []any {
	out := make([]any, len(s))
	for i, x := range s {
		out[i] = x
	}
	return out
}

// normEvents round-trips through JSON so Go-built and decoded events compare.
func normEvents(ev []map[string]any) []map[string]any {
	b, _ := json.Marshal(ev)
	var out []map[string]any
	_ = json.Unmarshal(b, &out)
	return out
}

// Coalescing (#233), ported from tests/test_service_control.py
// FilterChainCoalescing, on a scratch runtime dir.
func coalescer(t *testing.T, now *float64) *Controller {
	c := &Controller{Log: quiet(), RuntimeDir: t.TempDir(), DetectInit: func() string { return Systemd },
		LookPath: func(n string) string { return "/usr/bin/" + n }}
	c.Wall = func() float64 { return *now }
	c.Sleep = func(d time.Duration) {
		if d != FCCoalesceWindow {
			t.Errorf("slept %v", d)
		}
		*now += d.Seconds()
	}
	c.fill()
	return c
}

func TestCoalescing(t *testing.T) {
	now := 1_700_000_000.5
	c := coalescer(t, &now)
	if ok, _ := c.ShouldRestartFilterChainNow(); !ok {
		t.Fatal("first call must proceed")
	}
	stamp, _ := os.ReadFile(filepath.Join(c.RuntimeDir, FCStampName))
	if string(stamp) != "1700000000.8" {
		t.Errorf("stamp %q", stamp)
	}
	now += 1.0
	if ok, _ := c.ShouldRestartFilterChainNow(); ok {
		t.Fatal("second call within the min interval must be absorbed")
	}
	now += 2.0
	if ok, _ := c.ShouldRestartFilterChainNow(); !ok {
		t.Fatal("call after the min interval must proceed")
	}
	// garbage stamp counts as 0.0
	_ = os.WriteFile(filepath.Join(c.RuntimeDir, FCStampName), []byte("x"), 0o600)
	if ok, _ := c.ShouldRestartFilterChainNow(); !ok {
		t.Fatal("garbage stamp must not absorb")
	}
	// stamp with whitespace parses like float()
	_ = os.WriteFile(filepath.Join(c.RuntimeDir, FCStampName), []byte(" "+strconv.FormatFloat(now, 'f', -1, 64)+"\n"), 0o600)
	if ok, _ := c.ShouldRestartFilterChainNow(); ok {
		t.Fatal("fresh stamp must absorb")
	}
}

func TestHeldLockAbsorbs(t *testing.T) {
	now := 100.0
	c := coalescer(t, &now)
	fd, err := unix.Open(filepath.Join(c.RuntimeDir, FCLockName), unix.O_CREAT|unix.O_RDWR, 0o600)
	if err != nil {
		t.Fatal(err)
	}
	defer unix.Close(fd)
	if err := unix.Flock(fd, unix.LOCK_EX); err != nil {
		t.Fatal(err)
	}
	if ok, _ := c.ShouldRestartFilterChainNow(); ok {
		t.Fatal("held lock must absorb")
	}
}

// A standalone filter-chain restart through the real coalescer reaches the
// service manager once for a burst.
func TestBurstCollapses(t *testing.T) {
	now := 100.0
	c := coalescer(t, &now)
	runs := 0
	c.Run = func(Cmd) (Result, error) { runs++; return Result{}, nil }
	for range 5 {
		if !c.Restart(Opts{}, "filter-chain") {
			t.Fatal("every caller sees success")
		}
	}
	if runs != 1 {
		t.Fatalf("%d restarts", runs)
	}
}

func TestResolve(t *testing.T) {
	if Resolve("filter-chain", Dinit) != "pipewire-filter-chain" || Resolve("arctis-gui", Dinit) != "" ||
		Resolve("arctis-gui", Systemd) != "app-ArctisManager" || Resolve("some-other", Dinit) != "some-other" {
		t.Fatal("mapping")
	}
}
