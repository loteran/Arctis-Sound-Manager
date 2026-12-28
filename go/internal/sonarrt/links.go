package sonarrt

import (
	"math"
	"path/filepath"
	"regexp"
	"sort"
	"strconv"
	"strings"

	"github.com/loteran/arctis-sound-manager/go/internal/hrir"
	"github.com/loteran/arctis-sound-manager/go/internal/loopback"
	"github.com/loteran/arctis-sound-manager/go/internal/pw"
	"github.com/loteran/arctis-sound-manager/go/internal/pwconf"
)

// ── pwconf.Env hooks ─────────────────────────────────────────────────────

// InstallEnvHooks fills Env's runtime lookups with the real implementations:
// LADSPA / DeepFilterNet references from p (nil = leave as is), the pulse
// sink pick, the pw-dump output-node lookup and the bundled HRIR catalogue.
func (r *Runtime) InstallEnvHooks(p *Plugins) {
	if p != nil {
		r.Env.LadspaRef = p.LadspaRef
		r.Env.DeepFilterRef = p.DeepFilterRef
	}
	r.Env.PickExternalSink = r.PickExternalSink
	r.Env.ResolveOutputNode = r.ResolveOutputNode(nil)
	r.Env.PackageHRIRPath = PackageHRIRPath
}

// PickExternalSink is the pulsectl half of _resolve_external_output:
// `pactl list sinks`, then external_output.pick_external_sink.
func (r *Runtime) PickExternalSink(override string) (string, int, bool) {
	sinks, err := r.Tools.PulseSinks()
	if err != nil {
		return "", 0, false
	}
	s := pw.PickExternalSink(sinks, override)
	if s == nil {
		return "", 0, false
	}
	return s.Name, s.ChannelCount, true
}

// ResolveOutputNode is channel_destination's graph lookup against data (nil
// = a fresh pw-dump per lookup, as the Python does): the saved node itself
// when present, its counterpart under another card profile, else "".
func (r *Runtime) ResolveOutputNode(data pw.Dump) func(string) string {
	return func(chosen string) string {
		if r.nodeExists(chosen, data) {
			return chosen
		}
		d := data
		if d == nil {
			d = r.Tools.PwDump()
		}
		return pw.ResolveDeviceName(chosen, pw.NodeCandidates(d))
	}
}

// PackageHRIRPath is hrir_catalog.package_hrir_path: the resolved bundled
// WAV of a catalogue id, "" when invalid, outside hrir.Dir or missing.
func PackageHRIRPath(id string) string {
	if !hrir.Valid(id) {
		return ""
	}
	p, err := filepath.EvalSymlinks(hrir.Path(id))
	if err != nil {
		return ""
	}
	p, _ = filepath.Abs(p)
	dir, err := filepath.EvalSymlinks(hrir.Dir)
	if err != nil {
		return ""
	}
	dir, _ = filepath.Abs(dir)
	if !underDir(p, dir) || !exists(p) {
		return ""
	}
	return p
}

// underDir is PurePath.is_relative_to / relative_to (lexical, by component).
func underDir(p, dir string) bool {
	if p == dir {
		return true
	}
	if dir == "/" {
		return strings.HasPrefix(p, "/")
	}
	return strings.HasPrefix(p, strings.TrimSuffix(dir, "/")+"/")
}

// ChannelDestination is channel_destination(channel, data).
func (r *Runtime) ChannelDestination(channel string, data pw.Dump) string {
	e := *r.Env
	e.ResolveOutputNode = r.ResolveOutputNode(data)
	return e.ChannelDestination(channel)
}

func (r *Runtime) nodeExists(name string, data pw.Dump) bool {
	if data == nil {
		data = r.Tools.PwDump()
	}
	return pw.PwNodeExists(name, data)
}

func (r *Runtime) link(playback, target string, data pw.Dump) bool {
	ok, _ := r.Tools.EnsureLoopbackLink(playback, target, data)
	return ok
}

// ── Auto Spatial ─────────────────────────────────────────────────────────

// AutoSpatialEngaged is _auto_spatial_engaged: the debounced Auto Spatial
// state of channel (engage after AutoSpatialEngageS of surround, release at
// once, first evaluation adopts the source).
func (r *Runtime) AutoSpatialEngaged(channel string, surround bool) bool {
	now := r.clock().Monotonic()
	st := r.autoSpatial[channel]
	if st == nil {
		s := &autoState{on: surround}
		if surround {
			n := now
			s.since = &n
		}
		r.autoSpatial[channel] = s
		return surround
	}
	if !surround {
		st.on, st.since = false, nil
		return false
	}
	if st.on {
		return true
	}
	if st.since == nil {
		n := now
		st.since = &n
		return false
	}
	if now-*st.since >= AutoSpatialEngageS {
		st.on, st.since = true, nil
		return true
	}
	return false
}

// ── EQ → HeSuVi / downmix / physical ─────────────────────────────────────

// EnsureSpatialEQLinks is ensure_spatial_eq_links: move each game/media/aux
// EQ output link to its Spatial Audio target. channels nil = every spatial
// channel; data nil = pw-dump as needed; targets in skip are left alone and
// unreported (#180). Returns {channel: linked}.
func (r *Runtime) EnsureSpatialEQLinks(channels []string, data pw.Dump, skip map[string]bool) map[string]bool {
	if channels == nil {
		channels = r.SpatialChannels()
	}
	results := map[string]bool{}
	for _, ch := range channels {
		if !contains(r.SpatialChannels(), ch) {
			continue
		}
		enabled := r.Env.SpatialEnabled(ch)
		if enabled && r.Env.SpatialMode(ch) == "speakers" {
			enabled = false
		}
		if enabled && r.Env.SpatialAuto(ch) {
			enabled = r.AutoSpatialEngaged(ch,
				r.Tools.SinkHasMultichannelStream("Arctis_"+capitalize(ch), data))
		} else {
			delete(r.autoSpatial, ch)
		}
		surround := pwconf.HesuviInputNode(ch)
		destination := r.ChannelDestination(ch, data)
		target, en := r.SpatialEQTarget(ch, enabled, destination, data)
		enabled = en
		missing := "" // said once, not on every pass
		if enabled && !r.nodeExists(surround, data) {
			if !exists(r.Env.HRIRDest()) {
				if phys := r.ChannelDestination(ch, data); phys != "" {
					missing = "hrir"
					target = phys
				}
			}
		}
		if r.Env.Absent.Note("spatial "+ch, missing) && missing != "" {
			r.log().Warn("Spatial ON but HeSuVi is not loaded and no HRIR is present; routing to the physical output — issue #100", "channel", ch)
		}
		if target == "" {
			results[ch] = false
			continue
		}
		if skip[target] {
			continue
		}
		results[ch] = r.link("effect_output.sonar-"+ch+"-eq", target, data)
	}
	return results
}

// SpatialEQTarget is _spatial_eq_target: where channel's 7.1 EQ output goes
// and whether that is HeSuVi.
func (r *Runtime) SpatialEQTarget(channel string, spatial bool, destination string, data pw.Dump) (string, bool) {
	if destination != "" {
		if n, ok := r.Tools.NodeInputChannelCount(destination, data); ok && n > 2 {
			levels := pwconf.LevelsInputNode(channel)
			if r.Env.PassthroughLevelGains(channel) != nil && r.nodeExists(levels, data) {
				return levels, false
			}
			return destination, false
		}
	}
	if spatial {
		return pwconf.HesuviInputNode(channel), true
	}
	downmix := pwconf.DownmixInputNode(channel)
	if destination != "" && r.nodeExists(downmix, data) {
		return downmix, false
	}
	return destination, false
}

// NodeInGraph is _node_in_graph: true when name is a node of data, or when
// there is no snapshot at all (data nil).
func NodeInGraph(data pw.Dump, name string) bool {
	if data == nil {
		return true
	}
	return pw.PwNodeExists(name, data)
}

// ── Output channel ───────────────────────────────────────────────────────

var confTargetRE = pyRe(`node\.target\s*=\s*"([^"]*)"`)

// GetConfiguredExternalOutput is _get_configured_external_output: the
// target baked into sonar-output-eq.conf while the external_output_device
// setting matches the snapshot it was built for; otherwise resolve the
// setting, regenerate the Output conf (owning its link) and return the new
// target (CHA-6).
func (r *Runtime) GetConfiguredExternalOutput() string {
	confPath := r.Env.EQConfPath("output")
	confTarget := ""
	if content, err := readText(confPath); err == nil {
		if m := confTargetRE.FindStringSubmatch(content); m != nil {
			confTarget = m[1]
		}
	}
	current := r.Env.ExternalOutputSetting
	snapshot := r.Env.ReadOutputSettingSnapshot()
	if current == snapshot {
		return confTarget
	}
	r.log().Warn("external_output_device setting has diverged from the external output baked into sonar-output-eq.conf — reconciling toward the setting (CHA-6)",
		"setting", current, "conf", confTarget, "snapshot", snapshot)
	target, channels, position := r.Env.ResolveExternalOutput("")
	r.Env.RegenerateEQConf("output", confPath, OutputEQInputName, target, channels, position, true,
		"external_output_device setting changed")
	return target
}

// NoteOutputFallback is _note_output_fallback: log the Output channel's
// fallback once per transition ("" = back on its configured sink).
func (r *Runtime) NoteOutputFallback(absent string) {
	if absent == r.outputFallbackActive {
		return
	}
	r.outputFallbackActive = absent
	if absent != "" {
		r.log().Warn("Output channel: configured sink is not in the graph — sending it to the headset meanwhile", "sink", absent)
	} else {
		r.log().Info("Output channel: configured sink is back — routing restored")
	}
}

// EnsurePhysicalOutputLinks is ensure_physical_output_links: the last hop
// of chat, each HeSuVi chain (plus its downmix/levels stages) and the
// Output channel into their devices. Keys: chat, hesuvi, hesuvi_media,
// output — only hops with a known target.
func (r *Runtime) EnsurePhysicalOutputLinks(data pw.Dump, skip map[string]bool) map[string]bool {
	results := map[string]bool{}

	if chat := r.ChannelDestination("chat", data); chat != "" && !skip[chat] {
		results["chat"] = r.link(ChatOutputName, chat, data)
	}
	for _, ch := range r.SpatialChannels() {
		hes := pwconf.HesuviOutputNode(ch)
		dest := r.ChannelDestination(ch, data)
		if dest == "" || skip[dest] {
			continue
		}
		key := "hesuvi_media"
		if ch == "game" {
			key = "hesuvi"
		}
		results[key] = r.link(hes, dest, data)
		if r.nodeExists(pwconf.DownmixOutputNode(ch), data) {
			r.link(pwconf.DownmixOutputNode(ch), dest, data)
		}
		if r.nodeExists(pwconf.LevelsOutputNode(ch), data) {
			r.link(pwconf.LevelsOutputNode(ch), dest, data)
		}
	}

	out := r.GetConfiguredExternalOutput()
	pt := "none"
	if data != nil && out != "" {
		pt = pw.PassthroughState(data, out)
	}
	switch {
	case out != "" && r.Tools.LoadOutputPassthrough() && NodeInGraph(data, out):
		r.NoteOutputFallback("")
		r.outputAbsentSince = nil
		if data != nil {
			r.Tools.DestroyLinksFrom(data, OutputEQOutputName)
		}
	case out != "" && pt == "active":
	case out != "" && pt == "stuck":
		r.Tools.ResetStuckSinks(data, []string{out})
	case out != "" && skip[out]:
	case out != "" && NodeInGraph(data, out):
		r.NoteOutputFallback("")
		r.outputAbsentSince = nil
		results["output"] = r.link(OutputEQOutputName, out, data)
	case out != "":
		now := r.clock().Monotonic()
		if r.outputAbsentSince == nil {
			r.outputAbsentSince = &now
		} else if now-*r.outputAbsentSince >= OutputFallbackGraceS {
			fb := r.Env.PhysicalOutGame
			if fb != "" && !skip[fb] && NodeInGraph(data, fb) {
				r.NoteOutputFallback(out)
				results["output"] = r.link(OutputEQOutputName, fb, data)
			}
		}
	}

	if data != nil {
		extra := map[string]bool{}
		for _, ch := range r.SpatialChannels() {
			extra[r.ChannelDestination(ch, data)] = true
		}
		for _, n := range []string{r.Env.PhysicalOutGame, r.Env.PhysicalOutChat, "", out} {
			delete(extra, n)
		}
		if len(extra) > 0 {
			names := make([]string, 0, len(extra))
			for n := range extra {
				names = append(names, n)
			}
			sort.Strings(names)
			r.Tools.ResetStuckSinks(data, names)
		}
	}
	return results
}

// ReleasePhysicalOutputLinks is release_physical_output_links (#180): cut
// every link into the headset's own outputs. Returns how many.
func (r *Runtime) ReleasePhysicalOutputLinks(data pw.Dump) int {
	return r.Tools.UnlinkLastHopInto([]string{r.Env.PhysicalOutGame, r.Env.PhysicalOutChat}, data)
}

// ── Micro ────────────────────────────────────────────────────────────────

// ResolveMicroInputSource is resolve_micro_input_source: the source feeding
// the micro EQ, "" when ASM must not enforce one.
func (r *Runtime) ResolveMicroInputSource() string {
	s := r.MicroInputSource
	if s == "" {
		s = "__auto__"
	}
	switch s {
	case "__manual__":
		return ""
	case "__auto__":
		return r.Env.PhysicalIn
	}
	return s
}

// EnsureMicroCaptureLink is ensure_micro_capture_link (#127/#131).
func (r *Runtime) EnsureMicroCaptureLink(data pw.Dump) bool {
	src := r.ResolveMicroInputSource()
	if src == "" {
		return false
	}
	return r.Tools.EnsureCaptureLink(src, MicroCaptureName, data)
}

// ── Streamer mode ────────────────────────────────────────────────────────

var streamMixLayout = []struct {
	channel string
	base    int
	pos     []string
}{
	{"game", 0, pwconf.HesuviChannels}, {"chat", 8, []string{"FL", "FR"}}, {"media", 10, pwconf.HesuviChannels},
	{"aux", 18, pwconf.HesuviChannels}, {"mic", 26, []string{"MONO"}},
}

// pyID is a JSON value as a Python int for == / hashing (bools included).
func pyID(v any) (int64, bool) {
	switch x := v.(type) {
	case int64:
		return x, true
	case int:
		return int64(x), true
	case float64:
		if x == math.Trunc(x) && !math.IsInf(x, 0) {
			return int64(x), true
		}
	case bool:
		if x {
			return 1, true
		}
		return 0, true
	}
	return 0, false
}

// pyStr is str() of a decoded JSON value.
func pyStr(v any) string {
	switch x := v.(type) {
	case nil:
		return "None"
	case string:
		return x
	case bool:
		if x {
			return "True"
		}
		return "False"
	case int64:
		return strconv.FormatInt(x, 10)
	case int:
		return strconv.Itoa(x)
	case float64:
		return pyFloat(x)
	}
	return "?"
}

func objProps(o map[string]any) map[string]any {
	info, _ := o["info"].(map[string]any)
	p, _ := info["props"].(map[string]any)
	return p
}

// EnsureStreamMixLinks is ensure_stream_mix_links: link each channel's
// sink monitor and the processed mic into the stream-mix input by explicit
// port pairs, removing only unwanted links INTO the mix. False when the mix
// node is absent or a pw-link failed.
func (r *Runtime) EnsureStreamMixLinks(data pw.Dump) bool {
	if data == nil {
		data = r.Tools.PwDump()
	}
	mixID, ok := pw.ResolveUniqueNodeID(data, pwconf.StreamMixInputNode)
	if !ok {
		return false
	}
	inPorts := pw.NodePorts(data, mixID, "in")
	if inPorts.Len() == 0 {
		return false
	}
	sinks := map[string]string{}
	for _, s := range loopback.DefaultSinks {
		sinks[s.Channel] = s.CaptureName
	}
	type pair struct{ out, in int64 }
	wanted := map[pair]bool{}
	for _, l := range streamMixLayout {
		src := MicroOutputName
		if l.channel != "mic" {
			src = sinks[l.channel]
		}
		if src == "" {
			continue
		}
		srcID, ok := pw.ResolveUniqueNodeID(data, src)
		if !ok {
			continue
		}
		outPorts := pw.NodePorts(data, srcID, "out")
		var pairs []struct {
			port int64
			aux  string
		}
		if l.channel == "mic" {
			if outPorts.Len() == 0 {
				continue
			}
			pairs = append(pairs, struct {
				port int64
				aux  string
			}{outPorts.IDs[outPorts.Keys[0]], "AUX26"})
		} else {
			for i, pos := range l.pos {
				if id, ok := outPorts.IDs[pos]; ok {
					pairs = append(pairs, struct {
						port int64
						aux  string
					}{id, "AUX" + strconv.Itoa(l.base+i)})
				}
			}
		}
		for _, p := range pairs {
			if in, ok := inPorts.IDs[p.aux]; ok {
				wanted[pair{p.port, in}] = true
			}
		}
	}

	existing := map[pair]bool{}
	var stray [][2]any
	for _, o := range data {
		t, _ := o["type"].(string)
		if !strings.HasSuffix(t, "Link") {
			continue
		}
		props := objProps(o)
		if id, ok := pyID(props["link.input.node"]); !ok || id != mixID {
			continue
		}
		op, in := props["link.output.port"], props["link.input.port"]
		oi, ok1 := pyID(op)
		ii, ok2 := pyID(in)
		if ok1 && ok2 && wanted[pair{oi, ii}] {
			existing[pair{oi, ii}] = true
		} else {
			stray = append(stray, [2]any{op, in})
		}
	}
	for _, s := range stray {
		if _, err := r.Tools.PwLink(pyStr(s[0]), pyStr(s[1]), true); err != nil {
			r.log().Warn("ensure_stream_mix_links failed", "err", err)
			return false
		}
	}
	var todo []pair
	for p := range wanted {
		if !existing[p] {
			todo = append(todo, p)
		}
	}
	sort.Slice(todo, func(i, j int) bool {
		if todo[i].out != todo[j].out {
			return todo[i].out < todo[j].out
		}
		return todo[i].in < todo[j].in
	})
	ok = true
	created := 0
	for _, p := range todo {
		o, i := strconv.FormatInt(p.out, 10), strconv.FormatInt(p.in, 10)
		res, err := r.Tools.PwLink(o, i, false)
		if err != nil {
			r.log().Warn("ensure_stream_mix_links failed", "err", err)
			return false
		}
		errS := linkErr(res)
		if res.Code != 0 && strings.Contains(strings.ToLower(errS), "not permitted") {
			if r.Tools.GrantLinkPermissions(p.out, p.in) {
				res, err = r.Tools.PwLink(o, i, false)
				if err != nil {
					r.log().Warn("ensure_stream_mix_links failed", "err", err)
					return false
				}
				errS = linkErr(res)
			}
		}
		if res.Code == 0 {
			created++
		} else {
			ok = false
			r.log().Warn("ensure_stream_mix_links: pw-link failed", "out", p.out, "in", p.in, "err", errS)
		}
	}
	if created > 0 {
		r.log().Info("ensure_stream_mix_links: links created", "n", created)
	}
	return ok
}

// linkErr is (r.stderr or b"").decode(errors="replace").strip().
func linkErr(r pw.Result) string {
	return strings.TrimFunc(strings.ToValidUTF8(string(r.Stderr), "�"), isPySpace)
}

// StreamMixControls is stream_mix_controls in slot order (mixL, mixR per
// slot); st nil = the saved state.
func (r *Runtime) StreamMixControls(st map[string]pwconf.StreamChannelState) []pw.Control {
	if st == nil {
		st = r.Env.LoadStreamMix()
	}
	m := pwconf.StreamMixControls(st)
	var out []pw.Control
	for i := range pwconf.StreamChannels {
		for _, side := range []string{"mixL", "mixR"} {
			k := side + ":Gain " + strconv.Itoa(i+1)
			out = append(out, pw.Control{Key: k, Value: m[k]})
		}
	}
	return out
}

// ApplyStreamMix is stream_mix.apply_stream_mix: every gain in one
// set-param on the stream-mix node; false when it is not in the graph.
func (r *Runtime) ApplyStreamMix(st map[string]pwconf.StreamChannelState) bool {
	return r.Tools.SetFilterControls(pwconf.StreamMixInputNode, r.StreamMixControls(st))
}

// ── regex helpers ────────────────────────────────────────────────────────

// pyWS is the character set Python's re \s matches in a str pattern.
const pyWS = `\t\n\v\f\r \x1c-\x1f\x85\xa0\x{1680}\x{2000}-\x{200a}\x{2028}\x{2029}\x{202f}\x{205f}\x{3000}`

// pyRe compiles a Python pattern whose \s / \S (never used inside a
// bracket here) must match Python's Unicode whitespace.
func pyRe(p string) *regexp.Regexp {
	p = strings.ReplaceAll(p, `\s`, `[`+pyWS+`]`)
	p = strings.ReplaceAll(p, `\S`, `[^`+pyWS+`]`)
	return regexp.MustCompile(p)
}
