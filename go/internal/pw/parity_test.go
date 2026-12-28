package pw

import (
	"compress/gzip"
	"encoding/json"
	"fmt"
	"io"
	"log/slog"
	"math"
	"os"
	"path/filepath"
	"reflect"
	"sort"
	"strings"
	"testing"
)

// The parity test replays testdata/parity.json.gz (written by
// testdata/gen_parity.py from the Python package) against the Go port: the
// same inputs, the same fake command state, and it compares both what each
// function returns and the exact argv sequence it runs.

func readGz(t *testing.T, name string) []byte {
	t.Helper()
	f, err := os.Open(filepath.Join("testdata", name))
	if err != nil {
		t.Skipf("testdata/%s missing; run capture_live.py / gen_parity.py", name)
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
	return b
}

type parityFile struct {
	Dumps map[string]string                     `json:"dumps"`
	Pactl map[string]map[string]json.RawMessage `json:"pactl"`
	Cases []parityCase                          `json:"cases"`
}

type parityCase struct {
	Kind   string         `json:"kind"`
	Fn     string         `json:"fn"`
	Args   map[string]any `json:"args"`
	Result any            `json:"result"`
	Env    fakeEnv        `json:"env"`
	Calls  []struct {
		Fn   string         `json:"fn"`
		Args map[string]any `json:"args"`
	} `json:"calls"`
	Results []any      `json:"results"`
	Log     []logEntry `json:"log"`
}

type logEntry struct {
	Argv  []string `json:"argv"`
	Stdin *int     `json:"stdin,omitempty"`
}

type response struct {
	Prefix []string `json:"prefix"`
	RC     int      `json:"rc"`
	Stdout string   `json:"stdout"`
	Stderr string   `json:"stderr"`
	Times  int      `json:"times"`
	Error  bool     `json:"error"`
}

type fakeEnv struct {
	Dump       *string           `json:"dump"`
	Pactl      string            `json:"pactl"`
	Responses  []response        `json:"responses"`
	Missing    []string          `json:"missing"`
	HostExec   []string          `json:"host_exec"`
	PwConf     string            `json:"pwconf"`
	Files      map[string]string `json:"files"`
	PulseFail  map[string]int    `json:"pulse_fail"`
	MoveFail   []int64           `json:"move_fail"`
	VolumeFail []int64           `json:"volume_fail"`
	WriteFail  []string          `json:"write_fail"`
	Clock      *float64          `json:"clock"`
}

// fakeRunner mirrors gen_parity.py's World.
type fakeRunner struct {
	env       fakeEnv
	responses []response
	dumpText  string
	pactl     map[string]json.RawMessage
	pulseFail map[string]int
	log       []logEntry
}

func contains[T comparable](xs []T, x T) bool {
	for _, y := range xs {
		if y == x {
			return true
		}
	}
	return false
}

func (f *fakeRunner) LookPath(name string) bool { return !contains(f.env.Missing, name) }

func (f *fakeRunner) Run(c Cmd) (Result, error) {
	argv := append([]string{filepath.Base(c.Argv[0])}, c.Argv[1:]...)
	e := logEntry{Argv: argv}
	if c.Stdin != nil {
		n := len(c.Stdin)
		e.Stdin = &n
	}
	f.log = append(f.log, e)
	if argv[0] == "pactl" {
		return f.pulse(argv)
	}
	if contains(f.env.Missing, argv[0]) {
		return Result{}, fmt.Errorf("%s: not found", argv[0])
	}
	for i := range f.responses {
		r := &f.responses[i]
		if len(argv) >= len(r.Prefix) && reflect.DeepEqual(argv[:len(r.Prefix)], r.Prefix) && r.Times != 0 {
			if r.Times > 0 {
				r.Times--
			}
			if r.Error {
				return Result{}, fmt.Errorf("timed out")
			}
			return Result{Code: r.RC, Stdout: []byte(r.Stdout), Stderr: []byte(r.Stderr)}, nil
		}
	}
	if len(argv) == 1 && argv[0] == "pw-dump" {
		return Result{Stdout: []byte(f.dumpText)}, nil
	}
	return Result{}, nil
}

func (f *fakeRunner) pulse(argv []string) (Result, error) {
	fail := Result{Code: 1, Stderr: []byte("Failure")}
	if len(argv) >= 3 && argv[1] == "--format=json" {
		kind := argv[len(argv)-1]
		if f.pulseFail[kind] > 0 {
			f.pulseFail[kind]--
			return fail, nil
		}
		return Result{Stdout: f.pactl[kind]}, nil
	}
	idx := func() int64 {
		var n int64
		fmt.Sscan(argv[2], &n)
		return n
	}
	switch argv[1] {
	case "move-sink-input":
		if contains(f.env.MoveFail, idx()) {
			return fail, nil
		}
	case "set-default-sink", "set-default-source":
		if contains(f.env.WriteFail, "default") {
			return fail, nil
		}
	case "set-sink-input-volume", "set-sink-volume":
		if contains(f.env.VolumeFail, idx()) {
			return fail, nil
		}
	case "set-card-profile":
		if contains(f.env.WriteFail, "card") {
			return fail, nil
		}
	}
	return Result{}, nil
}

type fakeClock struct{ mono, wall float64 }

func (c *fakeClock) Monotonic() float64 { return c.mono }
func (c *fakeClock) Wall() float64      { return c.wall }
func (c *fakeClock) Sleep(s float64)    { c.mono += s; c.wall += s }

type harness struct {
	t      *testing.T
	pf     *parityFile
	live   string
	pactlS map[string]map[string]json.RawMessage
	dumps  map[string]Dump
}

func (h *harness) dumpText(name *string) string {
	if name == nil {
		return "[]"
	}
	if *name == "live" {
		return h.live
	}
	return h.pf.Dumps[*name]
}

func (h *harness) dump(v any) Dump {
	name, ok := v.(string)
	if !ok {
		return nil
	}
	if d, ok := h.dumps[name]; ok {
		return d
	}
	d, ok := ParseDump([]byte(h.dumpText(&name)))
	if !ok {
		h.t.Fatalf("dump %s unparseable", name)
	}
	h.dumps[name] = d
	return d
}

func i64(v any) int64 { f, _ := v.(float64); return int64(f) }
func strs(v any) []string {
	var out []string
	for _, x := range v.([]any) {
		out = append(out, x.(string))
	}
	return out
}
func strMap(v any) map[string]string {
	out := map[string]string{}
	for k, x := range v.(map[string]any) {
		out[k] = x.(string)
	}
	return out
}

// pids is a Python product_id argument: None, an int or a list.
func pids(v any) []int64 {
	switch x := v.(type) {
	case nil:
		return nil
	case float64:
		return []int64{int64(x)}
	case []any:
		out := []int64{}
		for _, e := range x {
			out = append(out, i64(e))
		}
		return out
	}
	return nil
}

func nilIfEmpty(s string) any {
	if s == "" {
		return nil
	}
	return s
}

func sinkName(s *Sink) any {
	if s == nil {
		return nil
	}
	return s.Name
}

func dumpSummary(d Dump, ok bool) any {
	if !ok {
		return nil
	}
	ids := []any{}
	for _, o := range d {
		if o != nil {
			ids = append(ids, o["id"])
		}
	}
	return []any{len(d), ids}
}

func (h *harness) sinks(state, kind string) []Sink {
	s, err := ParseSinks(h.pactlS[state][kind])
	if err != nil {
		h.t.Fatal(err)
	}
	return s
}

func (h *harness) call(t *Tools, f *fakeRunner, clk *fakeClock, cfg, fn string, a map[string]any) any {
	tr := func(k string) string {
		if strings.HasSuffix(k, "generic") {
			return "T[" + k + "] {device}"
		}
		return "T[" + k + "]"
	}
	switch fn {
	case "advance":
		s, _ := a["s"].(float64)
		clk.mono += s
		clk.wall += s
		return nil
	case "ensure_loopback_link":
		ok, out := t.EnsureLoopbackLink(a["playback"].(string), a["target"].(string), h.dump(a["data"]))
		if out == nil {
			return []any{ok, nil}
		}
		return []any{ok, out}
	case "ensure_capture_link":
		return t.EnsureCaptureLink(a["source"].(string), a["capture"].(string), h.dump(a["data"]))
	case "retarget_output":
		return t.RetargetOutput(a["target"].(string), h.dump(a["data"]))
	case "relink_loopback_playback":
		return t.RelinkLoopbackPlayback(a["playback"].(string), a["target"].(string), h.dump(a["data"]))
	case "move_native_stream":
		return t.MoveNativeStream(i64(a["id"]), a["target"].(string), h.dump(a["data"]))
	case "loopback_link_target":
		n, ok := t.LoopbackLinkTarget(a["playback"].(string), h.dump(a["data"]))
		if !ok {
			return nil
		}
		return n
	case "node_input_channel_count":
		n, ok := t.NodeInputChannelCount(a["name"].(string), h.dump(a["data"]))
		if !ok {
			return nil
		}
		return n
	case "sink_has_multichannel_stream":
		return t.SinkHasMultichannelStream(a["name"].(string), h.dump(a["data"]))
	case "pw_node_exists":
		return PwNodeExists(a["name"].(string), h.dump(a["data"]))
	case "get_native_streams":
		return t.GetNativeStreams(h.dump(a["data"]))
	case "playing_channels":
		m, ok := t.PlayingChannels(h.dump(a["data"]))
		if !ok {
			return nil
		}
		return sortedKeys(m)
	case "node_candidates":
		return NodeCandidates(h.dump(a["data"]))
	case "passthrough_state":
		return PassthroughState(h.dump(a["data"]), a["name"].(string))
	case "node_ports":
		p := NodePorts(h.dump(a["data"]), i64(a["id"]), a["dir"].(string))
		out := []any{}
		for _, k := range p.Keys {
			out = append(out, []any{k, p.IDs[k]})
		}
		return out
	case "pw_dump_or_none":
		return dumpSummary(t.PwDumpOrNone())
	case "quiesce_filter_chain":
		return t.QuiesceFilterChain()
	case "unlink_last_hop_into":
		return t.UnlinkLastHopInto(strs(a["names"]), h.dump(a["data"]))
	case "destroy_links_from":
		return t.DestroyLinksFrom(h.dump(a["data"]), a["name"].(string))
	case "reset_stuck_sinks":
		return t.ResetStuckSinks(h.dump(a["data"]), strs(a["names"]))
	case "set_filter_controls":
		var cs []Control
		for _, c := range a["controls"].([]any) {
			p := c.([]any)
			cs = append(cs, Control{p[0].(string), p[1].(float64)})
		}
		return t.SetFilterControls(a["node"].(string), cs)
	case "set_filter_gain":
		return t.SetFilterGain(a["node"].(string), a["control"].(string), a["value"].(float64))
	case "grant_link_permissions":
		return t.GrantLinkPermissions(i64(a["out"]), i64(a["in"]))
	case "grant_props_permissions":
		return t.GrantPropsPermissions(a["node"].(string), h.dump(a["data"]))
	case "apply_force_quantum":
		return t.ApplyForceQuantum(int(i64(a["q"])))
	case "get_xrun_counts":
		var frags []string
		for _, x := range a["frags"].([]any) {
			frags = append(frags, x.(string))
		}
		return t.GetXrunCounts(frags)
	case "pw_link":
		r, err := t.PwLink(a["out"].(string), a["in"].(string), a["delete"].(bool))
		if err != nil {
			return []any{"exception"}
		}
		return []any{r.Code, string(r.Stderr)}
	case "reapply_routing_overrides":
		return t.ReapplyRoutingOverrides(a["timeout"].(float64))
	case "snapshot_channel_streams":
		return t.SnapshotChannelStreams()
	case "restore_channel_streams":
		return t.RestoreChannelStreams(strMap(a["snapshot"]), a["timeout"].(float64))
	case "reclaim_misrouted_streams":
		n, names := t.ReclaimMisroutedStreams()
		return []any{n, names}
	case "reconfig_snapshot":
		return t.ReconfigSnapshot()
	case "reconfig_restore":
		return t.ReconfigRestore(strMap(a["placed"]), a["timeout"].(float64))
	case "redirect_audio":
		t.RedirectAudio(a["sink"].(string))
		return nil
	case "get_default_device":
		return sinkName(t.GetDefaultDevice())
	case "get_physical_source":
		return sinkName(t.GetPhysicalSource(i64(a["vendor"]), pids(a["pids"])))
	case "has_source":
		return t.HasSource(a["name"].(string))
	case "set_default_source":
		_ = t.SetDefaultSource(a["name"].(string))
		return nil
	case "set_sink_volume_by_node":
		return t.SetSinkVolumeByNode(a["name"].(string), int(i64(a["pct"])))
	case "set_mix":
		if t.SetMix(int(i64(a["media"])), int(i64(a["chat"])), strs(append([]any{}, a["channels"].([]any)...))) != nil {
			return "exception"
		}
		return nil
	case "mix_stream_levels":
		in, err := t.PulseSinkInputs()
		if err != nil {
			return "exception"
		}
		return MixStreamLevels(in)
	case "get_arctis_sinks_classified":
		g, c := t.GetArctisSinksClassified(i64(a["vendor"]), pids(a["pids"]))
		return []any{sinkName(g), sinkName(c)}
	case "get_arctis_sinks":
		out := []string{}
		for _, s := range t.GetArctisSinks(int(i64(a["mode"])), i64(a["vendor"]), pids(a["pids"])) {
			out = append(out, s.Name)
		}
		return out
	case "passthrough_sink_name":
		s, err := t.PulseSinks()
		if err != nil {
			return "exception"
		}
		return nilIfEmpty(t.PassthroughSinkName(s))
	case "widen_card_profiles":
		ch, err := t.WidenCardProfiles(strs(a["dests"]), h.dump(a["data"]))
		if err != nil {
			return []any{"error", "PulseOperationFailed"}
		}
		return ch
	case "ensure_max_channels":
		force, _ := a["force"].(bool)
		return t.EnsureMaxChannels(strs(a["dests"]), h.dump(a["data"]), force, a["enabled"].(bool),
			func(names []string) { f.log = append(f.log, logEntry{Argv: append([]string{"FOLLOW"}, names...)}) })
	case "sources_options":
		auto := MicroAutoLabel(tr, a["generic"].(bool), a["generic_input"].(string), a["device"].(bool))
		return t.GetPulseAudioSourcesOptions(auto, tr("micro_source_manual"))
	case "apply_alsa_headroom_quirk":
		var hr *int
		if v, ok := a["headroom"].(float64); ok {
			n := int(v)
			hr = &n
		}
		return t.ApplyAlsaHeadroomQuirk(filepath.Join(cfg, "wp"), hr, h.restart(f))
	case "apply_no_suspend_quirk":
		return t.ApplyNoSuspendQuirk(filepath.Join(cfg, "wp"), h.restart(f))
	case "read_conf":
		b, err := os.ReadFile(filepath.Join(cfg, a["path"].(string)))
		if err != nil {
			return nil
		}
		return string(b)
	case "audio_reconfiguration":
		var got map[string]string
		t.AudioReconfiguration(filepath.Join(cfg, "marker"), a["d"].(float64), a["restore"].(bool),
			func(p map[string]string) { got = p })
		return got
	case "save_passthrough":
		_ = t.SaveOutputPassthrough(a["on"].(bool))
		return nil
	case "exempt":
		base := filepath.Dir(cfg)
		root, home := filepath.Join(base, "root"), filepath.Join(base, "home")
		for rel, names := range a["libs"].(map[string]any) {
			_ = os.MkdirAll(filepath.Join(root, rel), 0o755)
			for _, n := range names.([]any) {
				_ = os.WriteFile(filepath.Join(root, rel, n.(string)), nil, 0o644)
			}
		}
		for _, bc := range []struct {
			base  string
			confs any
		}{{root, a["confs"]}, {home, a["home_confs"]}} {
			for rel, text := range bc.confs.(map[string]any) {
				p := filepath.Join(bc.base, rel)
				_ = os.MkdirAll(filepath.Dir(p), 0o755)
				_ = os.WriteFile(p, []byte(text.(string)), 0o644)
			}
		}
		conf := AsmClientConfPath(home)
		if stale, _ := a["stale"].(bool); stale {
			_ = os.MkdirAll(filepath.Dir(conf), 0o755)
			_ = os.WriteFile(conf, []byte("stale"), 0o644)
		}
		env := map[string]string{"PIPEWIRE_CONFIG_NAME": a["env"].(string)}
		ok := t.ExemptFromSoftwareDSPHiding([]string{root}, home,
			func(k string) string { return env[k] }, func(k, v string) { env[k] = v })
		var text any
		if b, err := os.ReadFile(conf); err == nil {
			text = string(b)
		}
		return []any{ok, strings.ReplaceAll(env["PIPEWIRE_CONFIG_NAME"], base, "<TMP>"), text}
	case "write_conf":
		p := filepath.Join(cfg, a["path"].(string))
		_ = os.MkdirAll(filepath.Dir(p), 0o755)
		_ = os.WriteFile(p, []byte(a["text"].(string)), 0o644)
		return nil
	case "reconfig_begin":
		_ = t.ReconfigBegin(filepath.Join(cfg, "marker"), a["d"].(float64))
		return nil
	case "reconfig_end":
		_ = t.ReconfigEnd(filepath.Join(cfg, "marker"))
		return nil
	case "reconfig_in_progress":
		now, _ := a["now"].(float64)
		return t.ReconfigInProgress(filepath.Join(cfg, "marker"), now)
	}
	h.t.Fatalf("unknown call %s", fn)
	return nil
}

func (h *harness) restart(f *fakeRunner) func() {
	return func() { f.log = append(f.log, logEntry{Argv: []string{"RESTART", "wireplumber"}}) }
}

func (h *harness) pure(fn string, a map[string]any) any {
	switch fn {
	case "app_override_key":
		return AppOverrideKey(a["name"].(string), a["binary"].(string))
	case "sink_set":
		st := a["pactl"].(string)
		sinks := h.sinks(st, "sinks")
		sources := h.sinks(st, "sources")
		unstable := UnstableNicks(sinks)
		res := map[string]any{"unstable": sortedKeys(unstable)}
		var id, label []string
		var ext, exth []bool
		for _, s := range sinks {
			id = append(id, SinkIdentity(s, unstable))
			label = append(label, SinkLabel(s, unstable))
			ext = append(ext, IsExternalOutputSink(s, false))
			exth = append(exth, IsExternalOutputSink(s, true))
		}
		res["identity"], res["label"], res["external"], res["external_h"] = id, label, ext, exth
		res["candidates"] = SinkCandidates(sinks)
		res["opts_pulse"] = BuildSinkOptions(sinks, "pulse_audio_devices")
		res["opts_ext"] = BuildSinkOptions(sinks, "external_audio_devices")
		vals := map[string]string{}
		for k, v := range a["values"].(map[string]any) {
			vals[k], _ = v.(string)
		}
		res["migrate"] = MigrateUnstableSinkIDs(vals, sinks)
		var pick []any
		for _, s := range strs(a["settings"]) {
			pick = append(pick, sinkName(PickExternalSink(sinks, s)))
		}
		res["pick"] = pick
		var cl, ps []any
		for _, vp := range a["vp"].([]any) {
			p := vp.([]any)
			g, c := ClassifyArctisSinks(sinks, i64(p[0]), pids(p[1]))
			cl = append(cl, []any{sinkName(g), sinkName(c)})
			ps = append(ps, sinkName(PhysicalSources(sources, i64(p[0]), pids(p[1]))))
		}
		res["classified"], res["physical_source"] = cl, ps
		var ar []any
		for _, mvp := range a["mvp"].([]any) {
			p := mvp.([]any)
			names := []string{}
			for _, s := range FilterArctisSinks(sinks, int(i64(p[0])), i64(p[1]), pids(p[2])) {
				names = append(names, s.Name)
			}
			ar = append(ar, names)
		}
		res["arctis"] = ar
		var micro []any
		for _, o := range MicroSourceOptions(sources) {
			micro = append(micro, []string{o.ID, o.Name})
		}
		if micro == nil {
			micro = []any{}
		}
		res["micro"] = micro
		return res
	case "profile_family":
		return ProfileFamily(a["s"].(string))
	case "device_identity":
		id, ok := DeviceIdentity(a["s"].(string))
		if !ok {
			return nil
		}
		return id
	case "resolve_device_name":
		var c [][2]string
		for _, x := range a["cands"].([]any) {
			p := x.([]any)
			c = append(c, [2]string{p[0].(string), p[1].(string)})
		}
		return nilIfEmpty(ResolveDeviceName(a["target"].(string), c))
	case "is_asm_internal_stream":
		return IsAsmInternalStream(a["s"].(string))
	case "is_asm_sink":
		return IsAsmSink(a["s"].(string))
	case "profile_channels":
		n, ok := ProfileChannels(a["s"].(string))
		if !ok {
			return nil
		}
		return n
	case "pick_wider_profile":
		var ps []CardProfile
		for _, x := range a["profiles"].([]any) {
			p := x.([]any)
			ps = append(ps, CardProfile{p[0].(string), p[1].(bool)})
		}
		return nilIfEmpty(PickWiderProfile(ps, a["active"].(string)))
	case "is_arctis_card":
		props := map[string]string{}
		for k, v := range a["props"].(map[string]any) {
			props[k] = v.(string)
		}
		return IsArctisCard(Card{Name: a["name"].(string), Props: props})
	case "mix":
		return []any{MixToVolume(int(i64(a["pct"]))), VolumeToMix(a["vol"].(float64))}
	case "pid_matches":
		return PidMatches(a["attr"].(string), pids(a["pid"]))
	case "external_destinations":
		return ExternalDestinations(a["game"].(string), a["chat"].(string), a["configured"].(string),
			strs(append([]any{}, a["dests"].([]any)...)))
	case "stream_identity":
		props := map[string]string{}
		for k, v := range a["props"].(map[string]any) {
			props[k] = v.(string)
		}
		return nilIfEmpty(StreamIdentity(props))
	case "render_headroom":
		return RenderHeadroomConf(int(i64(a["h"])))
	case "render_no_suspend":
		return RenderNoSuspendConf()
	case "parse_pw_dump_output":
		return dumpSummary(ParsePwDumpOutput([]byte(a["text"].(string))))
	case "filter_params":
		var cs []Control
		for _, c := range a["controls"].([]any) {
			p := c.([]any)
			cs = append(cs, Control{p[0].(string), p[1].(float64)})
		}
		return FilterParams(cs)
	case "channel_sort":
		s := strs(append([]any{}, a["chans"].([]any)...))
		sort.SliceStable(s, func(i, j int) bool { return channelLess(s[i], s[j]) })
		if s == nil {
			s = []string{}
		}
		return s
	case "wp_version":
		v, ok := ParseWireplumberVersion(a["s"].(string))
		if !ok {
			return nil
		}
		return v
	case "wp_lib":
		v, ok := ParseWireplumberLib(a["s"].(string))
		if !ok {
			return nil
		}
		return v
	case "read_expiry":
		v, ok := ParseExpiry(a["s"].(string))
		if !ok {
			return nil
		}
		if math.IsInf(v, 0) || math.IsNaN(v) {
			return pyFloatRepr(v)
		}
		return v
	case "parse_permissions":
		return ParsePermissions(a["s"].(string))
	case "resolve_channel_pairs":
		mk := func(v any) Ports {
			var p Ports
			for _, x := range v.([]any) {
				e := x.([]any)
				p.set(e[0].(string), i64(e[1]))
			}
			return p
		}
		r := ResolveChannelPairs(mk(a["out"]), mk(a["in"]))
		if r == nil {
			return []any{}
		}
		return r
	case "py_float_repr":
		return pyFloatRepr(a["f"].(float64))
	}
	h.t.Fatalf("unknown pure fn %s", fn)
	return nil
}

// jsonValue round-trips v through JSON so Go and Python results compare
// as the same generic shapes.
func jsonValue(t *testing.T, v any) any {
	b, err := json.Marshal(v)
	if err != nil {
		t.Fatal(err)
	}
	var out any
	if err := json.Unmarshal(b, &out); err != nil {
		t.Fatal(err)
	}
	return out
}

func equalish(a, b any) bool {
	switch x := a.(type) {
	case float64:
		y, ok := b.(float64)
		if !ok {
			return false
		}
		if x == y || math.IsNaN(x) && math.IsNaN(y) {
			return true
		}
		return math.Abs(x-y) <= 1e-12*math.Max(math.Abs(x), math.Abs(y))
	case []any:
		y, ok := b.([]any)
		if !ok || len(x) != len(y) {
			return false
		}
		for i := range x {
			if !equalish(x[i], y[i]) {
				return false
			}
		}
		return true
	case map[string]any:
		y, ok := b.(map[string]any)
		if !ok || len(x) != len(y) {
			return false
		}
		for k := range x {
			if !equalish(x[k], y[k]) {
				return false
			}
		}
		return true
	}
	return reflect.DeepEqual(a, b)
}

func short(v any) string {
	b, _ := json.Marshal(v)
	if len(b) > 600 {
		return string(b[:600]) + "..."
	}
	return string(b)
}

func TestParityWithPython(t *testing.T) {
	var pf parityFile
	if err := json.Unmarshal(readGz(t, "parity.json.gz"), &pf); err != nil {
		t.Fatal(err)
	}
	var livePactl map[string]json.RawMessage
	if err := json.Unmarshal(readGz(t, "live_pactl.json.gz"), &livePactl); err != nil {
		t.Fatal(err)
	}
	h := &harness{t: t, pf: &pf, live: string(readGz(t, "live_pwdump.json.gz")),
		pactlS: map[string]map[string]json.RawMessage{"live": livePactl}, dumps: map[string]Dump{}}
	for k, v := range pf.Pactl {
		h.pactlS[k] = v
	}
	quiet := slog.New(slog.NewTextHandler(io.Discard, nil))
	pure, calls, cmds, fails := 0, 0, 0, 0
	for i, c := range pf.Cases {
		if fails > 30 {
			t.Fatal("too many failures")
		}
		if c.Kind == "pure" {
			pure++
			got := jsonValue(t, h.pure(c.Fn, c.Args))
			if !equalish(got, c.Result) {
				fails++
				t.Errorf("case %d %s(%s):\n go     %s\n python %s", i, c.Fn, short(c.Args), short(got), short(c.Result))
			}
			continue
		}
		tmp := t.TempDir()
		cfg := filepath.Join(tmp, "cfg")
		_ = os.MkdirAll(cfg, 0o755)
		for rel, text := range c.Env.Files {
			p := filepath.Join(cfg, rel)
			_ = os.MkdirAll(filepath.Dir(p), 0o755)
			_ = os.WriteFile(p, []byte(text), 0o644)
		}
		f := &fakeRunner{env: c.Env, responses: append([]response(nil), c.Env.Responses...),
			dumpText: h.dumpText(c.Env.Dump), pulseFail: map[string]int{}}
		for k, v := range c.Env.PulseFail {
			f.pulseFail[k] = v
		}
		if c.Env.Pactl != "" {
			f.pactl = h.pactlS[c.Env.Pactl]
		}
		clk := &fakeClock{mono: 1000, wall: 1.8e9}
		if c.Env.Clock != nil {
			clk.mono = *c.Env.Clock
		}
		tools := &Tools{Run: f, Clock: clk, Log: quiet, HostExec: c.Env.HostExec,
			PipewireConfigName: c.Env.PwConf, ConfigDir: cfg}
		for j, call := range c.Calls {
			calls++
			got := jsonValue(t, h.call(tools, f, clk, cfg, call.Fn, call.Args))
			if !equalish(got, c.Results[j]) {
				fails++
				t.Errorf("case %d call %d %s(%s):\n go     %s\n python %s", i, j, call.Fn, short(call.Args), short(got), short(c.Results[j]))
			}
		}
		cmds += len(c.Log)
		want := jsonValue(t, c.Log)
		got := jsonValue(t, f.log)
		if c.Log == nil {
			want = []any{}
		}
		if f.log == nil {
			got = []any{}
		}
		if !equalish(got, want) {
			fails++
			t.Errorf("case %d (%s) commands differ:\n go     %s\n python %s", i, c.Calls[0].Fn, short(got), short(want))
		}
	}
	t.Logf("%d pure cases, %d command-case calls, %d logged commands checked", pure, calls, cmds)
}

// TestPactlParsingMatchesPulsectl checks that parsing `pactl --format=json`
// reproduces pulsectl's view of the same live objects.
func TestPactlParsingMatchesPulsectl(t *testing.T) {
	var live map[string]json.RawMessage
	if err := json.Unmarshal(readGz(t, "live_pactl.json.gz"), &live); err != nil {
		t.Fatal(err)
	}
	var view struct {
		Sinks   []map[string]any `json:"sinks"`
		Sources []map[string]any `json:"sources"`
		Inputs  []map[string]any `json:"sink-inputs"`
		Cards   []map[string]any `json:"cards"`
		Info    map[string]any   `json:"info"`
	}
	if err := json.Unmarshal(live["pulsectl_view"], &view); err != nil {
		t.Fatal(err)
	}
	cards, err := ParseCards(live["cards"])
	if err != nil {
		t.Fatal(err)
	}
	checkSinks := func(kind string, want []map[string]any) {
		got, err := ParseSinks(live[kind])
		if err != nil {
			t.Fatal(err)
		}
		if len(got) != len(want) {
			t.Fatalf("%s: %d vs pulsectl %d", kind, len(got), len(want))
		}
		for i, s := range got {
			card := int64(4294967295)
			if c := CardOf(s, cards); c != nil {
				card = c.Index
			}
			g := jsonValue(t, map[string]any{"index": s.Index, "name": s.Name, "description": s.Description,
				"proplist": s.Props, "channel_count": s.ChannelCount, "volume": s.Volume, "card": card})
			if !equalish(g, jsonValue(t, want[i])) {
				t.Errorf("%s %d:\n go       %s\n pulsectl %s", kind, i, short(g), short(want[i]))
			}
		}
	}
	checkSinks("sinks", view.Sinks)
	checkSinks("sources", view.Sources)
	ins, err := ParseSinkInputs(live["sink-inputs"])
	if err != nil {
		t.Fatal(err)
	}
	for i, si := range ins {
		g := jsonValue(t, map[string]any{"index": si.Index, "sink": si.Sink, "proplist": si.Props, "volume": si.Volume})
		if i >= len(view.Inputs) || !equalish(g, jsonValue(t, view.Inputs[i])) {
			t.Errorf("sink-input %d differs from pulsectl: %s", i, short(g))
		}
	}
	for i, c := range cards {
		var profs [][]any
		for _, p := range c.Profiles {
			profs = append(profs, []any{p.Name, p.Available})
		}
		g := jsonValue(t, map[string]any{"index": c.Index, "name": c.Name, "proplist": c.Props,
			"profiles": profs, "active_profile": c.ActiveProfile})
		if i >= len(view.Cards) || !equalish(g, jsonValue(t, view.Cards[i])) {
			t.Errorf("card %d differs from pulsectl: %s", i, short(g))
		}
	}
	var info ServerInfo
	if err := json.Unmarshal(live["info"], &info); err != nil {
		t.Fatal(err)
	}
	if !equalish(jsonValue(t, info), jsonValue(t, view.Info)) {
		t.Errorf("server info %s vs %s", short(info), short(view.Info))
	}
	t.Logf("%d sinks, %d sources, %d sink-inputs, %d cards match pulsectl", len(view.Sinks), len(view.Sources), len(ins), len(cards))
}
