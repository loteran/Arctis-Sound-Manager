package watchdog

import (
	"bytes"
	"compress/gzip"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"log/slog"
	"os"
	"reflect"
	"sort"
	"strconv"
	"strings"
	"testing"

	"github.com/loteran/arctis-sound-manager/go/internal/loopback"
	"github.com/loteran/arctis-sound-manager/go/internal/pw"
	"github.com/loteran/arctis-sound-manager/go/internal/session"
)

// ── fixture loading ─────────────────────────────────────────────────────────

func normalize(v any) any {
	switch x := v.(type) {
	case json.Number:
		s := string(x)
		if !strings.ContainsAny(s, ".eE") {
			if i, err := strconv.ParseInt(s, 10, 64); err == nil {
				return i
			}
		}
		f, _ := strconv.ParseFloat(s, 64)
		return f
	case map[string]any:
		for k, e := range x {
			x[k] = normalize(e)
		}
		return x
	case []any:
		for i, e := range x {
			x[i] = normalize(e)
		}
		return x
	}
	return v
}

func decodeTyped(raw []byte) any {
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.UseNumber()
	var v any
	if err := dec.Decode(&v); err != nil {
		panic(err)
	}
	return normalize(v)
}

// plain decodes for comparison: every number is float64 on both sides.
func plain(v any) any {
	b, err := json.Marshal(v)
	if err != nil {
		panic(err)
	}
	var out any
	if err := json.Unmarshal(b, &out); err != nil {
		panic(err)
	}
	return out
}

type fixture struct {
	Defaults map[string]any
	Dumps    map[string]pw.Dump
	Watchdog []map[string]any
	Redirect []map[string]any
}

func load(t *testing.T) *fixture {
	f, err := os.Open("testdata/parity.json.gz")
	if err != nil {
		t.Skip("testdata/parity.json.gz missing; run gen_parity.py")
	}
	defer f.Close()
	zr, err := gzip.NewReader(f)
	if err != nil {
		t.Fatal(err)
	}
	raw, err := io.ReadAll(zr)
	if err != nil {
		t.Fatal(err)
	}
	top := decodeTyped(raw).(map[string]any)
	fx := &fixture{Defaults: top["defaults"].(map[string]any), Dumps: map[string]pw.Dump{}}
	for k, v := range top["dumps"].(map[string]any) {
		d := pw.Dump{}
		for _, o := range v.([]any) {
			d = append(d, o.(map[string]any))
		}
		fx.Dumps[k] = d
	}
	for _, s := range top["watchdog"].([]any) {
		fx.Watchdog = append(fx.Watchdog, s.(map[string]any))
	}
	for _, s := range top["redirect"].([]any) {
		fx.Redirect = append(fx.Redirect, s.(map[string]any))
	}
	return fx
}

// ── the fake world (mirror of gen_parity.py) ────────────────────────────────

type fakeTimer struct {
	f                *fake
	fn               func()
	cancelled, fired bool
}

func (t *fakeTimer) Stop() bool {
	t.f.rec("timer_cancel")
	t.cancelled = true
	return true
}

type fake struct {
	fx       *fixture
	world    map[string]any
	ret      map[string][]any
	calls    []any
	now      float64
	stopping bool
	w        *Watchdog
	ticks    []any
	i        int
	timers   []*fakeTimer
}

func (f *fake) rec(fn string, args ...any) {
	if args == nil {
		args = []any{}
	}
	f.calls = append(f.calls, map[string]any{"fn": fn, "args": args})
}

func (f *fake) pop(name string) (any, error) {
	var v any
	if q := f.ret[name]; len(q) > 0 {
		v, f.ret[name] = q[0], q[1:]
	} else {
		v = f.fx.Defaults[name]
	}
	if m, ok := v.(map[string]any); ok && len(m) == 1 {
		if r, ok := m["raise"]; ok {
			return nil, fmt.Errorf("%v", r)
		}
	}
	return v, nil
}

func (f *fake) popErr(name string) error { _, err := f.pop(name); return err }

func (f *fake) setQueues(r any) {
	f.ret = map[string][]any{}
	m, _ := r.(map[string]any)
	for k, v := range m {
		f.ret[k] = append([]any(nil), v.([]any)...)
	}
}

func (f *fake) applySet(set any) {
	m, _ := set.(map[string]any)
	for k, v := range m {
		if k == "settings" {
			s := f.world["settings"].(map[string]any)
			for sk, sv := range v.(map[string]any) {
				s[sk] = sv
			}
			continue
		}
		f.world[k] = v
	}
}

func (f *fake) label(d pw.Dump) any {
	if d == nil {
		return nil
	}
	for _, o := range d {
		if o["type"] == "PipeWire:Interface:Marker" {
			return o["label"]
		}
	}
	return "?"
}

func skipList(m map[string]bool) []string {
	if m == nil {
		return nil
	}
	out := []string{}
	for k := range m {
		out = append(out, k)
	}
	sort.Strings(out)
	return out
}

func strList(v any) []string {
	out := []string{}
	for _, x := range v.([]any) {
		out = append(out, x.(string))
	}
	return out
}

func (f *fake) wbool(k string) bool  { return pyTruthy(f.world[k]) }
func (f *fake) wstr(k string) string { s, _ := f.world[k].(string); return s }

// Engine
func (f *fake) Stopping() bool       { return f.stopping }
func (f *fake) DeviceSessionID() int { return int(f.world["session_id"].(int64)) }
func (f *fake) Setting(name string) any {
	return f.world["settings"].(map[string]any)[name]
}
func (f *fake) IsDeviceOnline() bool { f.rec("is_device_online"); return f.wbool("online") }
func (f *fake) HaveDevice() bool     { return f.wbool("usb") && f.wbool("config") }
func (f *fake) DeviceIDs() (int64, int64, bool) {
	if !f.HaveDevice() || f.world["vendor"] == nil {
		return 0, 0, false
	}
	return f.world["vendor"].(int64), f.world["product"].(int64), true
}
func (f *fake) DeviceGeneric() bool { return f.wbool("config") && f.wbool("generic") }
func (f *fake) DiscoverPhysicalNodes(v, p int64, attempts int, delay float64) (string, string, string, error) {
	f.rec("discover_physical_nodes", v, p, attempts, delay)
	r, err := f.pop("discover_physical_nodes")
	if err != nil {
		return "", "", "", err
	}
	l := strList(r)
	return l[0], l[1], l[2], nil
}
func (f *fake) QueueVolumeRestore(chs []string) { f.rec("queue_volume_restore", chs) }
func (f *fake) MarkVolumeRestore(ch string)     { f.rec("mark_volume_restore", ch) }
func (f *fake) ProcessVolumeRestore() error {
	f.rec("process_volume_restore")
	return f.popErr("process_volume_restore")
}
func (f *fake) AudioHealthTick(ok bool) error {
	f.rec("audio_health_tick", ok)
	return f.popErr("audio_health_tick")
}
func (f *fake) ApplyOutputBalance() error {
	f.rec("apply_output_balance")
	return f.popErr("apply_output_balance")
}
func (f *fake) BluetoothTick(now float64) error { f.rec("bt_tick", now); return f.popErr("bt_tick") }
func (f *fake) PipeWireSocketSignature() (string, error) {
	f.rec("socket_sig")
	v, err := f.pop("socket_sig")
	s, _ := v.(string)
	return s, err
}
func (f *fake) ReadStreamerMode() (bool, error) {
	f.rec("read_streamer_mode")
	v, err := f.pop("read_streamer_mode")
	return pyTruthy(v), err
}
func (f *fake) EnsureMaxChannelsPass(d pw.Dump) error {
	f.rec("ensure_max_channels_pass", f.label(d))
	return f.popErr("ensure_max_channels_pass")
}
func (f *fake) ReapplyRoutingOverrides() error {
	f.rec("reapply_routing_overrides")
	return f.popErr("reapply_routing_overrides")
}
func (f *fake) PwDumpOrNone() (pw.Dump, bool) {
	f.rec("pw_dump_or_none")
	v, _ := f.pop("pw_dump_or_none")
	if v == nil {
		return nil, false
	}
	return f.fx.Dumps[v.(string)], true
}
func (f *fake) PwNodeExists(name string) (bool, error) {
	f.rec("pw_node_exists", name)
	v, err := f.pop("pw_node_exists")
	return pyTruthy(v), err
}
func (f *fake) EnsureLoopbackLink(pb, target string, d pw.Dump) (bool, *pw.LinkOutcome, error) {
	f.rec("ensure_loopback_link", pb, target, f.label(d))
	v, err := f.pop("ensure_loopback_link")
	if err != nil {
		return false, nil, err
	}
	l := v.([]any)
	var out *pw.LinkOutcome
	if m, ok := l[1].(map[string]any); ok && len(m) > 0 {
		out = &pw.LinkOutcome{}
		if n, ok := m["denied"].(int64); ok {
			out.Denied = int(n)
		}
		if n, ok := m["total"].(int64); ok {
			out.Total = int(n)
		}
	}
	return pyTruthy(l[0]), out, nil
}
func (f *fake) ApplyStreamMix() (bool, error) {
	f.rec("apply_stream_mix")
	v, err := f.pop("apply_stream_mix")
	return pyTruthy(v), err
}
func (f *fake) RestartService(name string, timeout float64) error {
	f.rec("restart_service", name, timeout)
	return f.popErr("restart_service")
}
func (f *fake) RunAudioAction(fn func() error, timeout float64) error {
	f.rec("run_audio_action", timeout)
	if v, _ := f.pop("run_audio_action"); v == "timeout" {
		return ErrAudioActionTimeout
	}
	return fn()
}

// Loopbacks
func (f *fake) Specs() []loopback.Spec {
	f.rec("specs")
	var out []loopback.Spec
	for _, s := range f.world["specs"].([]any) {
		m := s.(map[string]any)
		out = append(out, loopback.Spec{Channel: m["channel"].(string),
			PlaybackName: m["playback_name"].(string), Target: m["target"].(string)})
	}
	return out
}
func (f *fake) RestartDead(skip map[string]bool) []string {
	f.rec("restart_dead", skipList(skip))
	v, _ := f.pop("restart_dead")
	return strList(v)
}
func (f *fake) IsRunning(ch string) bool {
	f.rec("is_running", ch)
	v, _ := f.pop("is_running")
	return pyTruthy(v)
}
func (f *fake) Recreate(s loopback.Spec) error {
	f.rec("recreate", s.Channel)
	return f.popErr("recreate")
}
func (f *fake) RecreateAll(specs []loopback.Spec) error {
	chs := []string{}
	for _, s := range specs {
		chs = append(chs, s.Channel)
	}
	f.rec("recreate_all", chs)
	return f.popErr("recreate_all")
}

// DeviceState
func (f *fake) IsDeviceSet() bool       { f.rec("is_device_set"); return f.wbool("device_set") }
func (f *fake) PhysicalOutGame() string { f.rec("get_physical_out_game"); return f.wstr("phys_game") }
func (f *fake) PhysicalOutChat() string { f.rec("get_physical_out_chat"); return f.wstr("phys_chat") }
func (f *fake) PhysicalIn() string      { f.rec("get_physical_in"); return f.wstr("phys_in") }
func (f *fake) SpatialEngine() string   { f.rec("get_spatial_engine"); return f.wstr("spatial") }
func (f *fake) DeviceName() string      { f.rec("get_device_name"); return f.wstr("devname") }
func (f *fake) SetCurrentDevice(g, c, in, sp, name, label string) {
	f.rec("set_current_device", g, c, in, sp, name, label)
	f.world["phys_game"], f.world["phys_chat"], f.world["phys_in"] = g, c, in
	f.world["spatial"], f.world["devname"] = sp, name
}

// Sonar
func (f *fake) SpatialChannels() []string {
	f.rec("spatial_channels")
	v, _ := f.pop("spatial_channels")
	return strList(v)
}
func (f *fake) boolDict(name string) (map[string]bool, error) {
	v, err := f.pop(name)
	if err != nil {
		return nil, err
	}
	out := map[string]bool{}
	for k, x := range v.(map[string]any) {
		out[k] = pyTruthy(x)
	}
	return out, nil
}
func (f *fake) EnsureSpatialEQLinks(ch []string, d pw.Dump, skip map[string]bool) (map[string]bool, error) {
	f.rec("ensure_spatial_eq_links", ch, f.label(d), skipList(skip))
	return f.boolDict("ensure_spatial_eq_links")
}
func (f *fake) EnsurePhysicalOutputLinks(d pw.Dump, skip map[string]bool) (map[string]bool, error) {
	f.rec("ensure_physical_output_links", f.label(d), skipList(skip))
	return f.boolDict("ensure_physical_output_links")
}
func (f *fake) dataBool(name string, d pw.Dump) (bool, error) {
	f.rec(name, f.label(d))
	v, err := f.pop(name)
	return pyTruthy(v), err
}
func (f *fake) EnsureMicroCaptureLink(d pw.Dump) (bool, error) {
	return f.dataBool("ensure_micro_capture_link", d)
}
func (f *fake) EnsureStreamMixLinks(d pw.Dump) (bool, error) {
	return f.dataBool("ensure_stream_mix_links", d)
}
func (f *fake) ReleasePhysicalOutputLinks(d pw.Dump) (int, error) {
	f.rec("release_physical_output_links", f.label(d))
	v, err := f.pop("release_physical_output_links")
	n, _ := v.(int64)
	return int(n), err
}
func (f *fake) EnsureFilterChainHealthy() error {
	f.rec("ensure_filter_chain_healthy")
	return f.popErr("ensure_filter_chain_healthy")
}
func (f *fake) EnsureSonarEQConfigs() (bool, error) {
	f.rec("ensure_sonar_eq_configs")
	v, err := f.pop("ensure_sonar_eq_configs")
	return pyTruthy(v), err
}
func (f *fake) RestartFilterChain() error {
	f.rec("restart_filter_chain")
	return f.popErr("restart_filter_chain")
}
func (f *fake) MarkLinkPermissionFallback(ch string) (bool, error) {
	f.rec("mark_link_permission_fallback", ch)
	v, err := f.pop("mark_link_permission_fallback")
	return pyTruthy(v), err
}

// Pulse
func toSink(v any) pw.Sink {
	m := v.(map[string]any)
	s := pw.Sink{Name: m["name"].(string), Props: map[string]string{}}
	for k, x := range m["proplist"].(map[string]any) {
		s.Props[k] = x.(string)
	}
	return s
}
func (f *fake) RedirectAudio(t string) { f.rec("redirect_audio", t) }
func (f *fake) GetDefaultDevice() *pw.Sink {
	f.rec("get_default_device")
	if f.world["default"] == nil {
		return nil
	}
	s := toSink(f.world["default"])
	return &s
}
func (f *fake) SinkListWrapper() []pw.Sink {
	f.rec("sink_list_wrapper")
	out := []pw.Sink{}
	if l, ok := f.world["sinks"].([]any); ok {
		for _, s := range l {
			out = append(out, toSink(s))
		}
	}
	return out
}

// Clock
func (f *fake) Now() float64 { f.rec("monotonic"); return f.now }
func (f *fake) Sleep(ctx context.Context, d float64) error {
	t := f.w.idle
	f.rec("sleep", d, t.State, t.Disarmed, t.IdleAfterS)
	if f.i >= len(f.ticks) {
		f.stopping = true
		return nil
	}
	tk := f.ticks[f.i].(map[string]any)
	f.i++
	f.now = toF(tk["now"])
	f.applySet(tk["set"])
	f.setQueues(tk["ret"])
	return nil
}
func (f *fake) AfterFunc(d float64, fn func()) Timer {
	f.rec("timer_start", d)
	t := &fakeTimer{f: f, fn: fn}
	f.timers = append(f.timers, t)
	return t
}

func toF(v any) float64 {
	switch x := v.(type) {
	case int64:
		return float64(x)
	case float64:
		return x
	}
	panic(fmt.Sprintf("not a number: %#v", v))
}

func deepCopy(v any) any {
	switch x := v.(type) {
	case map[string]any:
		m := make(map[string]any, len(x))
		for k, e := range x {
			m[k] = deepCopy(e)
		}
		return m
	case []any:
		l := make([]any, len(x))
		for i, e := range x {
			l[i] = deepCopy(e)
		}
		return l
	}
	return v
}

func mustJSON(v any) []byte {
	b, err := json.Marshal(v)
	if err != nil {
		panic(err)
	}
	return b
}

func newWatchdog(f *fake) *Watchdog {
	w := &Watchdog{E: f, L: f, D: f, S: f, P: f, C: f,
		Log: slog.New(slog.NewTextHandler(io.Discard, nil))}
	f.w = w
	return w
}

func firstDiff(t *testing.T, what string, got, want []any) {
	t.Helper()
	n := min(len(got), len(want))
	for i := 0; i < n; i++ {
		if !reflect.DeepEqual(got[i], want[i]) {
			lo := max(0, i-4)
			t.Fatalf("%s: call %d differs\n  go:  %s\n  py:  %s\n  context(py): %s", what, i,
				mustJSON(got[i]), mustJSON(want[i]), mustJSON(want[lo:i]))
		}
	}
	if len(got) != len(want) {
		t.Fatalf("%s: %d calls in Go, %d in Python (first extra: go=%s py=%s)", what, len(got), len(want),
			mustJSON(got[n:min(len(got), n+1)]), mustJSON(want[n:min(len(want), n+1)]))
	}
}

func TestParityWatchdog(t *testing.T) {
	fx := load(t)
	ticks := 0
	for i, c := range fx.Watchdog {
		scn := c["scn"].(map[string]any)
		f := &fake{fx: fx, world: deepCopy(scn["init"]).(map[string]any), ticks: scn["ticks"].([]any)}
		f.ret = map[string][]any{}
		w := newWatchdog(f)
		if err := w.Run(context.Background()); err != nil {
			t.Fatal(err)
		}
		ticks += len(f.ticks)
		firstDiff(t, fmt.Sprintf("watchdog scenario %d", i), plain(f.calls).([]any), plain(c["calls"]).([]any))
	}
	t.Logf("watchdog: %d scenarios, %d ticks", len(fx.Watchdog), ticks)
}

func TestParityRedirect(t *testing.T) {
	fx := load(t)
	nops := 0
	for i, c := range fx.Redirect {
		scn := c["scn"].(map[string]any)
		f := &fake{fx: fx, world: deepCopy(scn["init"]).(map[string]any)}
		w := newWatchdog(f)
		want := c["ops"].([]any)
		for j, o := range scn["ops"].([]any) {
			op := o.(map[string]any)
			f.calls = nil
			f.now = toF(op["now"])
			for k, v := range op["set"].(map[string]any) {
				f.world[k] = deepCopy(v)
			}
			f.setQueues(op["ret"])
			f.stopping = f.wbool("stopping")
			var ret any
			var err error
			switch op["op"] {
			case "redirect_to_media_sink":
				w.RedirectToMediaSink()
			case "schedule":
				w.ScheduleOfflineRedirect()
			case "cancel":
				w.CancelOfflineRedirect()
			case "fire":
				var live []*fakeTimer
				for _, t := range f.timers {
					if !t.cancelled && !t.fired {
						live = append(live, t)
					}
				}
				if len(live) > 0 {
					live[len(live)-1].fired = true
					live[len(live)-1].fn()
				}
			case "redirect_audio_on_disconnect":
				err = w.RedirectAudioOnDisconnect()
			case "follow_disconnect_target":
				err = w.FollowDisconnectTarget()
			case "fallback":
				var s string
				s, err = w.FallbackDisconnectSink()
				if s != "" {
					ret = s
				}
			case "reconcile":
				err = w.ReconcileAudioRoutingForPowerState()
			case "wake":
				w.WakeFromIdleCut()
			case "tracker_new":
				w.idle = session.DefaultIdleTracker()
			case "tracker_none":
				w.idle = nil
			case "feed":
				if w.idle != nil {
					ret = w.idle.Feed(toF(op["now"]), pyTruthy(op["active"]))
				}
			default:
				t.Fatalf("unknown op %v", op["op"])
			}
			if err != nil {
				ret = "raise"
			}
			var redirected any
			if s := w.DisconnectRedirectedTo(); s != "" {
				redirected = s
			}
			var tracker any
			if w.idle != nil {
				tracker = []any{w.idle.State, w.idle.Disarmed}
			}
			calls := f.calls
			if calls == nil {
				calls = []any{}
			}
			got := map[string]any{"ret": ret, "calls": calls, "redirected_to": redirected,
				"timer": w.offlineTimer != nil, "tracker": tracker}
			g, wnt := plain(got), plain(want[j])
			if !reflect.DeepEqual(g, wnt) {
				t.Fatalf("redirect scenario %d op %d (%v):\n  go: %s\n  py: %s", i, j, op["op"],
					mustJSON(g), mustJSON(wnt))
			}
			nops++
		}
	}
	t.Logf("redirect: %d scenarios, %d ops", len(fx.Redirect), nops)
}
