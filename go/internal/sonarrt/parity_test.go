package sonarrt

import (
	"compress/gzip"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"os"
	"path/filepath"
	"reflect"
	"sort"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/loteran/arctis-sound-manager/go/internal/hrir"
	"github.com/loteran/arctis-sound-manager/go/internal/pw"
	"github.com/loteran/arctis-sound-manager/go/internal/pwconf"
	"github.com/loteran/arctis-sound-manager/go/internal/pyfmt"
	"github.com/loteran/arctis-sound-manager/go/internal/svc"
)

// The parity test replays testdata/parity.json.gz (written by
// testdata/gen_parity.py from the Python package): the same starting files,
// fake graph, scripted command results, service answers and clock; it
// compares every return value, the exact command / service-call sequence,
// the files left behind and the runtime state.

type response struct {
	Prefix []string `json:"prefix"`
	RC     int      `json:"rc"`
	Stdout string   `json:"stdout"`
	Stderr string   `json:"stderr"`
	Times  int      `json:"times"`
	Error  bool     `json:"error"`
}

type device struct {
	OutGame string `json:"out_game"`
	OutChat string `json:"out_chat"`
	In      string `json:"in"`
	Name    string `json:"name"`
	Label   string `json:"label"`
}

type caseEnv struct {
	Device        *device           `json:"device"`
	Aux           bool              `json:"aux"`
	Streamer      bool              `json:"streamer"`
	Ext           string            `json:"ext"`
	HrirID        string            `json:"hrir_id"`
	Micro         string            `json:"micro"`
	Ladspa        map[string]string `json:"ladspa"`
	Dfn           *string           `json:"dfn"`
	Bundle        []string          `json:"bundle"`
	Safe          bool              `json:"safe"`
	Active        []bool            `json:"active"`
	ActiveDefault *bool             `json:"active_default"`
	NRestarts     *int              `json:"nrestarts"`
	Init          string            `json:"init"`
	ASMVersion    string            `json:"asm_version"`
	Clock         *float64          `json:"clock"`
	Now           []int             `json:"now"`
	Dump          string            `json:"dump"`
	Pactl         *string           `json:"pactl"`
	Responses     []response        `json:"responses"`
	Missing       []string          `json:"missing"`
	RealPlugins   bool              `json:"real_plugins"`
	SystemDirs    []string          `json:"system_dirs"`
	OSEnv         map[string]string `json:"osenv"`
}

type logEntry struct {
	Argv  []string `json:"argv"`
	Stdin *int     `json:"stdin,omitempty"`
}

type parityCase struct {
	Kind  string  `json:"kind"`
	Env   caseEnv `json:"env"`
	Calls []struct {
		Fn   string         `json:"fn"`
		Args map[string]any `json:"args"`
	} `json:"calls"`
	Results []string           `json:"results"`
	Log     []logEntry         `json:"log"`
	State   string             `json:"state"`
	Mono    string             `json:"mono"`
	Before  map[string]*string `json:"before"`
	After   map[string]*string `json:"after"`
	Removed []string           `json:"removed"`
}

type diffCase struct {
	Fn     string `json:"fn"`
	Old    string `json:"old"`
	New    string `json:"new"`
	Ladspa bool   `json:"ladspa"`
	Result string `json:"result"`
}

type parityFile struct {
	Dumps       map[string]string `json:"dumps"`
	Cases       []parityCase      `json:"cases"`
	Diffs       []diffCase        `json:"diffs"`
	PackageHRIR []struct {
		ID  string  `json:"id"`
		Rel *string `json:"rel"`
	} `json:"package_hrir"`
}

func loadParity(t *testing.T) *parityFile {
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
	var pf parityFile
	if err := json.Unmarshal(raw, &pf); err != nil {
		t.Fatal(err)
	}
	return &pf
}

// ── fakes ────────────────────────────────────────────────────────────────

type world struct {
	env       *caseEnv
	dumps     map[string]string
	dump      string
	responses []response
	active    []bool
	log       []logEntry
	tok       func(string) string
}

func (w *world) LookPath(name string) bool { return !contains(w.env.Missing, name) }

func (w *world) Run(c pw.Cmd) (pw.Result, error) {
	argv := []string{filepath.Base(c.Argv[0])}
	for _, a := range c.Argv[1:] {
		argv = append(argv, w.tok(a))
	}
	e := logEntry{Argv: argv}
	if c.Stdin != nil {
		n := len(c.Stdin)
		e.Stdin = &n
	}
	w.log = append(w.log, e)
	if argv[0] == "pactl" {
		if w.env.Pactl == nil {
			return pw.Result{Code: 1, Stderr: []byte("Failure")}, nil
		}
		return pw.Result{Stdout: []byte(*w.env.Pactl)}, nil
	}
	if contains(w.env.Missing, argv[0]) {
		return pw.Result{}, fmt.Errorf("%s: not found", argv[0])
	}
	for i := range w.responses {
		r := &w.responses[i]
		if len(argv) >= len(r.Prefix) && reflect.DeepEqual(argv[:len(r.Prefix)], r.Prefix) && r.Times != 0 {
			if r.Times > 0 {
				r.Times--
			}
			if r.Error {
				return pw.Result{}, errors.New("timed out")
			}
			return pw.Result{Code: r.RC, Stdout: []byte(r.Stdout), Stderr: []byte(r.Stderr)}, nil
		}
	}
	if len(argv) == 1 && argv[0] == "pw-dump" {
		if w.dump == "" {
			return pw.Result{Stdout: []byte("[]")}, nil
		}
		return pw.Result{Stdout: []byte(w.dumps[w.dump])}, nil
	}
	return pw.Result{}, nil
}

func (w *world) Restart(o svc.Opts, services ...string) bool {
	to := "None"
	if o.Timeout != 0 {
		to = strconv.FormatFloat(o.Timeout.Seconds(), 'f', -1, 64)
	}
	w.log = append(w.log, logEntry{Argv: append(append([]string{"sc", "restart"}, services...), "timeout="+to)})
	return true
}

func (w *world) Start(o svc.Opts, services ...string) bool {
	w.log = append(w.log, logEntry{Argv: append([]string{"sc", "start"}, services...)})
	return true
}

func (w *world) IsActive(s string) bool {
	w.log = append(w.log, logEntry{Argv: []string{"sc", "is_active", s}})
	if len(w.active) > 0 {
		v := w.active[0]
		w.active = w.active[1:]
		return v
	}
	if w.env.ActiveDefault == nil {
		return true
	}
	return *w.env.ActiveDefault
}

func (w *world) NRestarts(s string) (int, bool) {
	w.log = append(w.log, logEntry{Argv: []string{"sc", "nrestarts", s}})
	if w.env.NRestarts == nil {
		return 0, false
	}
	return *w.env.NRestarts, true
}

func (w *world) Init() string {
	w.log = append(w.log, logEntry{Argv: []string{"sc", "detect_init"}})
	if w.env.Init == "" {
		return "systemd"
	}
	return w.env.Init
}

type fakeClock struct{ mono float64 }

func (c *fakeClock) Monotonic() float64 { return c.mono }
func (c *fakeClock) Wall() float64      { return 1.8e9 }
func (c *fakeClock) Sleep(s float64)    { c.mono += s }

// ── normalisation (gen_parity.py's norm + json.dumps(sort_keys=True)) ──

func normF(f float64) string { return "f:" + pyfmt.Float(f) }

func enc(v any) string { return pyfmt.Dumps(v) }

func boolMap(m map[string]bool) map[string]any {
	out := map[string]any{}
	for k, v := range m {
		out[k] = v
	}
	return out
}

func orNil(s string) any {
	if s == "" {
		return nil
	}
	return s
}

func controlsList(cs []pw.Control) []any {
	out := []any{}
	for _, c := range cs {
		out = append(out, []any{c.Key, normF(c.Value)})
	}
	return out
}

// ── harness ──────────────────────────────────────────────────────────────

type harness struct {
	t     *testing.T
	pf    *parityFile
	home  string
	sys   string
	w     *world
	clock *fakeClock
	rt    *Runtime
	plug  *Plugins
}

func (h *harness) tok(s string) string {
	return strings.ReplaceAll(strings.ReplaceAll(s, h.home, "@HOME@"), h.sys, "@SYS@")
}

func (h *harness) untok(s string) string {
	return strings.ReplaceAll(strings.ReplaceAll(s, "@HOME@", h.home), "@SYS@", h.sys)
}

func (h *harness) path(key string) string {
	if strings.HasPrefix(key, "@SYS@/") {
		return filepath.Join(h.sys, strings.TrimPrefix(key, "@SYS@/"))
	}
	return filepath.Join(h.home, strings.TrimPrefix(key, "@HOME@/"))
}

func (h *harness) writeFixtures(before map[string]*string) {
	keys := make([]string, 0, len(before))
	for k := range before {
		keys = append(keys, k)
	}
	sort.Strings(keys)
	for _, k := range keys {
		v := before[k]
		p := h.path(strings.TrimSuffix(k, "/"))
		if v == nil {
			if err := os.MkdirAll(p, 0o755); err != nil {
				h.t.Fatal(err)
			}
			continue
		}
		if err := os.MkdirAll(filepath.Dir(p), 0o755); err != nil {
			h.t.Fatal(err)
		}
		if err := os.WriteFile(p, []byte(h.untok(*v)), 0o644); err != nil {
			h.t.Fatal(err)
		}
	}
}

func (h *harness) snapshot() map[string]*string {
	out := map[string]*string{}
	for _, base := range [][2]string{{h.home, "@HOME@"}, {h.sys, "@SYS@"}} {
		_ = filepath.Walk(base[0], func(p string, info os.FileInfo, err error) error {
			if err != nil {
				return nil
			}
			rel, _ := filepath.Rel(base[0], p)
			if rel == "." {
				return nil
			}
			if info.IsDir() {
				out[base[1]+"/"+rel+"/"] = nil
				return nil
			}
			b, err := os.ReadFile(p)
			s := "<unreadable>"
			if err == nil {
				s = h.tok(string(b))
			}
			out[base[1]+"/"+rel] = &s
			return nil
		})
	}
	return out
}

func newHarness(t *testing.T, pf *parityFile, c *parityCase) *harness {
	h := &harness{t: t, pf: pf, home: t.TempDir(), sys: t.TempDir()}
	e := &c.Env
	h.w = &world{env: e, dumps: pf.Dumps, dump: e.Dump, responses: append([]response(nil), e.Responses...),
		active: append([]bool(nil), e.Active...), tok: h.tok}
	h.clock = &fakeClock{mono: 1000.0}
	if e.Clock != nil {
		h.clock.mono = *e.Clock
	}
	env := &pwconf.Env{Home: h.home, AuxEnabled: e.Aux, StreamerMode: e.Streamer,
		ExternalOutputSetting: e.Ext, HrirID: e.HrirID}
	if d := e.Device; d != nil {
		env.PhysicalOutGame, env.PhysicalOutChat, env.PhysicalIn = d.OutGame, d.OutChat, d.In
		env.DeviceName = strings.ReplaceAll(d.Name, "SteelSeries ", "")
		env.ChannelLabel = d.Label
	}
	tools := &pw.Tools{Run: h.w, Clock: h.clock, ConfigDir: filepath.Join(h.home, ".config", "arctis_manager"),
		Log: slog.New(slog.NewTextHandler(io.Discard, nil))}
	h.writeFixtures(c.Before)
	h.rt = New(env, tools, h.w)
	h.rt.InstallEnvHooks(nil)
	env.SafeMode = e.Safe
	h.rt.ASMVersion = e.ASMVersion
	h.rt.MicroInputSource = e.Micro
	if len(e.Now) == 7 {
		n := e.Now
		h.rt.Now = func() time.Time {
			return time.Date(n[0], time.Month(n[1]), n[2], n[3], n[4], n[5], n[6]*1000, time.Local)
		}
	}
	bundle := e.Bundle
	env.PackageHRIRPath = func(id string) string {
		if contains(bundle, id) {
			return filepath.Join(h.home, "bundle", id+".wav")
		}
		return ""
	}
	h.plug = &Plugins{Home: h.home, Run: h.w,
		LookupEnv: func(k string) (string, bool) {
			v, ok := e.OSEnv[k]
			return h.untok(v), ok
		},
		Which: func(n string) string {
			if contains(e.Missing, n) {
				return ""
			}
			return "/usr/bin/" + n
		}}
	if e.SystemDirs != nil {
		for _, d := range e.SystemDirs {
			h.plug.SystemDirs = append(h.plug.SystemDirs, h.untok(d))
		}
	}
	if e.RealPlugins {
		env.LadspaRef, env.DeepFilterRef = h.plug.LadspaRef, h.plug.DeepFilterRef
	} else {
		env.LadspaRef = func(p string) string { return h.untok(e.Ladspa[p]) }
		env.DeepFilterRef = func() string {
			if e.Dfn == nil {
				return ""
			}
			return h.untok(*e.Dfn)
		}
	}
	return h
}

func (h *harness) data(a map[string]any) pw.Dump {
	name, _ := a["data"].(string)
	if name == "" {
		return nil
	}
	d, ok := pw.ParseDump([]byte(h.pf.Dumps[name]))
	if !ok {
		h.t.Fatalf("dump %s unparseable", name)
	}
	return d
}

func strList(v any) []string {
	l, _ := v.([]any)
	out := []string{}
	for _, x := range l {
		out = append(out, x.(string))
	}
	return out
}

func skipSet(v any) map[string]bool {
	if v == nil {
		return nil
	}
	m := map[string]bool{}
	for _, s := range strList(v) {
		m[s] = true
	}
	return m
}

func (h *harness) call(fn string, a map[string]any) string {
	rt := h.rt
	str := func(k string) string { s, _ := a[k].(string); return s }
	switch fn {
	case "advance":
		h.clock.mono += a["s"].(float64)
		return enc(nil)
	case "set_dump":
		h.w.dump = str("dump")
		return enc(nil)
	case "reset_safe":
		rt.ResetFilterChainSafeMode()
		return enc(nil)
	case "armed":
		return enc(rt.IsFilterChainSafeModeArmed())
	case "restore_disabled":
		rt.RestoreDisabledConfigs()
		return enc(nil)
	case "clear_restore":
		rt.ClearSafeModeAndRestore()
		return enc(nil)
	case "maybe_recover":
		ok, err := rt.MaybeRecoverFromSafeMode()
		if err != nil {
			return "exc:AttributeError"
		}
		return enc(ok)
	case "enter_safe":
		rt.EnterFilterChainSafeMode()
		return enc(nil)
	case "poll_stable":
		return enc(rt.PollFilterChainStable())
	case "restart_fc":
		rt.RestartFilterChain()
		return enc(nil)
	case "healthy":
		return enc(rt.EnsureFilterChainHealthy())
	case "env_versions":
		asm, pwv := rt.CurrentEnvVersions()
		return enc(map[string]any{"asm_version": asm, "pipewire_version": pwv})
	case "dinit_settled":
		return enc(rt.DinitCrashLoopSettled(FilterChain, a["window"].(float64), a["interval"].(float64)))
	case "hrir_choice":
		if err := rt.ApplyHRIRChoice(str("id")); err != nil {
			return "exc:OSError"
		}
		return enc(nil)
	case "spatial_change":
		return enc(rt.ApplySpatialAudioChange())
	case "regen_hesuvi":
		return enc(rt.RegenerateHesuviIfChanged(a["live"].(bool)))
	case "live_apply":
		return enc(rt.LiveApplyHesuvi(str("channel"), str("old"), str("new")))
	case "auto_engaged":
		return enc(rt.AutoSpatialEngaged(str("channel"), a["surround"].(bool)))
	case "spatial_links":
		var chans []string
		if a["channels"] != nil {
			chans = strList(a["channels"])
		}
		return enc(boolMap(rt.EnsureSpatialEQLinks(chans, h.data(a), skipSet(a["skip"]))))
	case "eq_target":
		t, s := rt.SpatialEQTarget(str("channel"), a["spatial"].(bool), str("dest"), h.data(a))
		return enc([]any{t, s})
	case "node_in_graph":
		return enc(NodeInGraph(h.data(a), str("name")))
	case "configured_ext":
		return enc(h.tok(rt.GetConfiguredExternalOutput()))
	case "note_fallback":
		rt.NoteOutputFallback(str("absent"))
		return enc(nil)
	case "physical_links":
		return enc(boolMap(rt.EnsurePhysicalOutputLinks(h.data(a), skipSet(a["skip"]))))
	case "release_links":
		return enc(rt.ReleasePhysicalOutputLinks(h.data(a)))
	case "micro_source":
		return enc(rt.ResolveMicroInputSource())
	case "micro_link":
		return enc(rt.EnsureMicroCaptureLink(h.data(a)))
	case "stream_links":
		return enc(rt.EnsureStreamMixLinks(h.data(a)))
	case "apply_stream_mix":
		var st map[string]pwconf.StreamChannelState
		if m, ok := a["state"].(map[string]any); ok {
			st = map[string]pwconf.StreamChannelState{}
			for ch, v := range m {
				e := v.(map[string]any)
				st[ch] = pwconf.StreamChannelState{Volume: int(e["volume"].(float64)), Muted: e["muted"].(bool)}
			}
		}
		return enc(rt.ApplyStreamMix(st))
	case "channel_destination":
		return enc(rt.ChannelDestination(str("channel"), h.data(a)))
	case "resolve_external":
		n, c, p := rt.Env.ResolveExternalOutput(str("override"))
		return enc([]any{n, c, p})
	case "ladspa_ref":
		return enc(orNil(h.tok(h.plug.LadspaRefResolved(str("pattern"), h.untok(str("resolved"))))))
	case "dfn_ref":
		return enc(orNil(h.tok(h.plug.DeepFilterRef())))
	case "find_ladspa":
		return enc(orNil(h.tok(h.plug.FindLadspaPlugin(str("pattern")))))
	case "find_best_dfn":
		return enc(orNil(h.tok(h.plug.FindBestDeepFilter())))
	case "container_env":
		return enc(h.plug.ContainerEnv())
	case "reset_host_cache":
		h.plug.ResetHostCache()
		return enc(nil)
	}
	h.t.Fatalf("unknown fn %s", fn)
	return ""
}

func (h *harness) state() string {
	auto := map[string]any{}
	for ch, st := range h.rt.autoSpatial {
		var since any
		if st.since != nil {
			since = normF(*st.since)
		}
		auto[ch] = []any{st.on, since}
	}
	var absent any
	if h.rt.outputAbsentSince != nil {
		absent = normF(*h.rt.outputAbsentSince)
	}
	return enc(map[string]any{"safe": h.rt.Env.SafeMode, "auto": auto,
		"fallback": orNil(h.rt.outputFallbackActive), "absent": absent})
}

func showLog(l []logEntry) string {
	var b strings.Builder
	for _, e := range l {
		fmt.Fprintf(&b, "    %q", e.Argv)
		if e.Stdin != nil {
			fmt.Fprintf(&b, " stdin=%d", *e.Stdin)
		}
		b.WriteString("\n")
	}
	return b.String()
}

func TestParityWithPython(t *testing.T) {
	pf := loadParity(t)
	counts := map[string]int{}
	nlog := 0
	for i := range pf.Cases {
		c := &pf.Cases[i]
		h := newHarness(t, pf, c)
		failed := false
		fail := func(format string, args ...any) {
			failed = true
			t.Errorf("case %d (%s): "+format, append([]any{i, c.Kind}, args...)...)
		}
		for j, cl := range c.Calls {
			counts[cl.Fn]++
			if got := h.call(cl.Fn, cl.Args); got != c.Results[j] {
				fail("call %d %s(%v): go %s python %s", j, cl.Fn, cl.Args, got, c.Results[j])
			}
		}
		nlog += len(c.Log)
		if !reflect.DeepEqual(h.w.log, c.Log) && !(len(h.w.log) == 0 && len(c.Log) == 0) {
			fail("command log differs\n  go:\n%s  python:\n%s", showLog(h.w.log), showLog(c.Log))
		}
		if got := h.state(); got != c.State {
			fail("state: go %s python %s", got, c.State)
		}
		if got := enc(normF(h.clock.mono)); got != c.Mono {
			fail("clock: go %s python %s", got, c.Mono)
		}
		want := map[string]*string{}
		for k, v := range c.Before {
			want[k] = v
		}
		for _, k := range c.Removed {
			delete(want, k)
		}
		for k, v := range c.After {
			want[k] = v
		}
		got := h.snapshot()
		for k, w := range want {
			g, ok := got[k]
			switch {
			case !ok:
				fail("%s missing", k)
			case (g == nil) != (w == nil):
				fail("%s: file/dir mismatch", k)
			case g != nil && *g != *w:
				fail("%s differs:\n  go     %q\n  python %q", k, *g, *w)
			}
		}
		for k := range got {
			if _, ok := want[k]; !ok {
				fail("unexpected %s", k)
			}
		}
		if failed && testing.Short() {
			t.FailNow()
		}
	}
	t.Logf("%d cases, %d logged commands: %v", len(pf.Cases), nlog, counts)
}

func TestParityDiffs(t *testing.T) {
	pf := loadParity(t)
	n := map[string]int{}
	for i, d := range pf.Diffs {
		n[d.Fn]++
		var got string
		switch d.Fn {
		case "diff_filter_conf":
			ch, ok, err := DiffFilterConf(d.Old, d.New, d.Ladspa)
			switch {
			case err != nil:
				got = "exc:ValueError"
			case !ok:
				got = enc(nil)
			default:
				l := []any{}
				for _, c := range ch {
					l = append(l, []any{c.Node, controlsList(c.Fields)})
				}
				got = enc(l)
			}
		case "diff_hesuvi_controls":
			cs, ok, err := DiffHesuviControls(d.Old, d.New)
			switch {
			case err != nil:
				got = "exc:ValueError"
			case !ok:
				got = enc(nil)
			default:
				got = enc(controlsList(cs))
			}
		}
		if got != d.Result {
			t.Errorf("diff %d (%s ladspa=%v): go %s python %s", i, d.Fn, d.Ladspa, got, d.Result)
		}
	}
	t.Logf("%v", n)
}

func TestParityPackageHRIR(t *testing.T) {
	pf := loadParity(t)
	old := hrir.Dir
	defer func() { hrir.Dir = old }()
	hrir.Dir, _ = filepath.Abs("../../../src/arctis_sound_manager/hrir_assets")
	for _, c := range pf.PackageHRIR {
		got := PackageHRIRPath(c.ID)
		var rel *string
		if got != "" {
			dir, _ := filepath.EvalSymlinks(hrir.Dir)
			r, _ := filepath.Rel(dir, got)
			rel = &r
		}
		if (rel == nil) != (c.Rel == nil) || (rel != nil && *rel != *c.Rel) {
			t.Errorf("package_hrir_path(%q): go %v python %v", c.ID, rel, c.Rel)
		}
	}
}

func TestParityPureHelpers(t *testing.T) {
	f, err := os.Open("testdata/parity.json.gz")
	if err != nil {
		t.Skip("testdata/parity.json.gz missing")
	}
	defer f.Close()
	zr, _ := gzip.NewReader(f)
	raw, _ := io.ReadAll(zr)
	var pf struct {
		Pure []struct {
			Fn, A, B string
			R        any
		} `json:"pure"`
	}
	if err := json.Unmarshal(raw, &pf); err != nil {
		t.Fatal(err)
	}
	for _, c := range pf.Pure {
		var got any
		switch c.Fn {
		case "fnmatch":
			got = fnmatch(c.A, c.B)
		case "pathlib":
			got = pathlibStr(c.A)
		case "stem":
			got = stem(c.A)
		}
		if got != c.R {
			t.Errorf("%s(%q, %q): go %v python %v", c.Fn, c.A, c.B, got, c.R)
		}
	}
	t.Logf("%d helper cases", len(pf.Pure))
}
