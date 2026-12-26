package pwconf

import (
	"compress/gzip"
	"fmt"
	"io"
	"math"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"testing"
)

// TestParityWithPython replays every case of testdata/parity.json.gz
// (written by testdata/gen_parity.py from sonar_to_pipewire.py) in a fresh
// HOME and requires the same return value and the same files, byte for byte.
func TestParityWithPython(t *testing.T) {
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
	v, err := JSONLoads(string(raw))
	if err != nil {
		t.Fatal(err)
	}
	data := v.(*Object)

	checkTables(t, data)

	cases := data.M["cases"].([]any)
	counts := map[string]int{}
	for i, c := range cases {
		c := c.(*Object)
		op := c.M["op"].(*Object)
		kind := op.M["op"].(string)
		counts[kind]++
		home := t.TempDir()
		for _, k := range c.M["before"].(*Object).Keys {
			writeFixture(t, home, k, c.M["before"].(*Object).M[k].(string))
		}
		env := buildEnv(home, c.M["env"].(*Object))
		ret := runOp(t, env, home, op)
		got := strings.ReplaceAll(JSONDumpsIndent2(ret), home, "@HOME@")
		if want := c.M["ret"].(string); got != want {
			if rs, ok := ret.(string); ok {
				wv, _ := JSONLoads(want)
				ws, _ := wv.(string)
				got, want = strings.ReplaceAll(rs, home, "@HOME@"), ws
			}
			t.Errorf("case %d (%s): return value differs\n%s", i, kind, firstDiff(got, want))
		}
		want := map[string]string{}
		for _, k := range c.M["before"].(*Object).Keys {
			want[k] = c.M["before"].(*Object).M[k].(string)
		}
		for _, k := range c.M["removed"].([]any) {
			delete(want, k.(string))
		}
		after := c.M["after"].(*Object)
		for _, k := range after.Keys {
			want[k] = after.M[k].(string)
		}
		gotFiles := snapshot(t, home)
		for k, w := range want {
			g, ok := gotFiles[k]
			if !ok {
				t.Errorf("case %d (%s): %s missing", i, kind, k)
			} else if g != w {
				t.Errorf("case %d (%s): %s differs\n%s", i, kind, k, firstDiff(g, w))
			}
		}
		for k := range gotFiles {
			if _, ok := want[k]; !ok {
				t.Errorf("case %d (%s): unexpected file %s", i, kind, k)
			}
		}
		if t.Failed() && testing.Short() {
			t.FailNow()
		}
	}
	t.Logf("%d cases %v", len(cases), counts)
}

func checkTables(t *testing.T, data *Object) {
	for _, r := range data.M["fmt"].([]any) {
		r := r.([]any)
		x := r[0].(float64)
		got := []string{pyRepr(x), pyFixed(x, 1), pyFixed(x, 2), pyFixedSigned(x, 1), pyFixed(x, 6),
			pyRepr(pyRound(x, 1)), pyRepr(pyRound(x, 2)), pyRepr(pyRound(x, 4))}
		for j, g := range got {
			if g != r[j+1].(string) {
				t.Errorf("format %d of %v: go %q python %q", j, x, g, r[j+1])
			}
		}
	}
	for _, r := range data.M["pow"].([]any) {
		r := r.([]any)
		g, c, want := r[0].(float64), r[1].(float64), r[2].(float64)
		if got := pyRound(c*math.Pow(10, g/20.0), 4); got != want {
			t.Errorf("fold coefficient %v*10^(%v/20): go %v python %v", c, g, got, want)
		}
	}
	for _, r := range data.M["cube"].([]any) {
		r := r.([]any)
		n, _ := pyIntOf(r[0])
		if got := pyFixed(StreamGain(n, false), 6); got != r[1].(string) {
			t.Errorf("stream gain %d: go %s python %s", n, got, r[1])
		}
	}
}

func writeFixture(t *testing.T, home, rel, content string) {
	p := filepath.Join(home, rel)
	if err := os.MkdirAll(filepath.Dir(p), 0o755); err != nil {
		t.Fatal(err)
	}
	content = strings.ReplaceAll(content, "@HOME@", home)
	if err := os.WriteFile(p, []byte(content), 0o644); err != nil {
		t.Fatal(err)
	}
}

func snapshot(t *testing.T, home string) map[string]string {
	out := map[string]string{}
	err := filepath.Walk(home, func(p string, info os.FileInfo, err error) error {
		if err != nil || info.IsDir() {
			return err
		}
		b, err := os.ReadFile(p)
		if err != nil {
			return err
		}
		rel, _ := filepath.Rel(home, p)
		out[rel] = strings.ReplaceAll(string(b), home, "@HOME@")
		return nil
	})
	if err != nil {
		t.Fatal(err)
	}
	return out
}

func firstDiff(got, want string) string {
	g, w := strings.Split(got, "\n"), strings.Split(want, "\n")
	for i := 0; i < len(g) || i < len(w); i++ {
		var a, b string
		if i < len(g) {
			a = g[i]
		}
		if i < len(w) {
			b = w[i]
		}
		if a != b || i >= len(g) || i >= len(w) {
			return fmt.Sprintf("  line %d\n  go: %q\n  py: %q", i+1, a, b)
		}
	}
	return "(identical lines)"
}

func sOr(v any) string {
	s, _ := v.(string)
	return s
}

func buildEnv(home string, e *Object) *Env {
	strMap := func(k string) map[string]string {
		m := map[string]string{}
		if o, ok := e.M[k].(*Object); ok {
			for _, kk := range o.Keys {
				m[kk] = sOr(o.M[kk])
			}
		}
		return m
	}
	set := func(k string) map[string]bool {
		m := map[string]bool{}
		for _, x := range e.M[k].([]any) {
			m[x.(string)] = true
		}
		return m
	}
	ladspa, renames := strMap("ladspa"), strMap("renames")
	nodes, bundle := set("nodes"), set("bundle")
	sinks := e.M["sinks"].(*Object)
	dfn := sOr(e.M["dfn"])
	return &Env{
		Home:                  home,
		PhysicalOutGame:       sOr(e.M["out_game"]),
		PhysicalOutChat:       sOr(e.M["out_chat"]),
		PhysicalIn:            sOr(e.M["in"]),
		DeviceName:            sOr(e.M["name"]),
		ChannelLabel:          sOr(e.M["label"]),
		AuxEnabled:            e.M["aux"].(bool),
		StreamerMode:          e.M["streamer"].(bool),
		ExternalOutputSetting: sOr(e.M["ext_setting"]),
		HrirID:                sOr(e.M["hrir_id"]),
		SafeMode:              e.M["safe_mode"].(bool),
		LadspaRef:             func(p string) string { return strings.ReplaceAll(ladspa[p], "@HOME@", home) },
		DeepFilterRef:         func() string { return dfn },
		PickExternalSink: func(override string) (string, int, bool) {
			hit, ok := sinks.M[override].([]any)
			if !ok {
				return "", 0, false
			}
			n, _ := pyIntOf(hit[1])
			return hit[0].(string), n, true
		},
		ResolveOutputNode: func(name string) string {
			if nodes[name] {
				return name
			}
			return renames[name]
		},
		PackageHRIRPath: func(id string) string {
			if bundle[id] {
				return filepath.Join(home, "bundle", id+".wav")
			}
			return ""
		},
	}
}

func floats(v any) []float64 {
	var out []float64
	for _, x := range v.([]any) {
		f, _ := pyFloatOf(x)
		out = append(out, f)
	}
	return out
}

func bandsArg(v any) []EqBand {
	var out []EqBand
	for _, b := range v.([]any) {
		l := b.([]any)
		f := floats(l[:3])
		out = append(out, EqBand{f[0], f[1], f[2], l[3].(string), l[4].(bool)})
	}
	return out
}

func bandsCanon(bands []EqBand) []any {
	out := []any{}
	for _, b := range bands {
		out = append(out, NewObject().Set("freq", b.Freq).Set("gain", b.Gain).Set("q", b.Q).Set("type", b.Type).Set("enabled", b.Enabled))
	}
	return out
}

func gainsCanon(g map[string]float64) any {
	if g == nil {
		return nil
	}
	o := NewObject()
	for _, ch := range HesuviChannels {
		o.Set(ch, g[ch])
	}
	return o
}

func runOp(t *testing.T, e *Env, home string, op *Object) any {
	out := ""
	if s, ok := op.M["out"].(string); ok {
		out = filepath.Join(home, s)
	}
	f := func(k string) float64 { x, _ := pyFloatOf(op.M[k]); return x }
	i := func(k string) int { x, _ := pyIntOf(op.M[k]); return x }
	switch k := op.M["op"].(string); k {
	case "eq":
		m := floats(op.M["macros"])
		s, err := e.GenerateSonarEQConf(op.M["channel"].(string), EQParams{
			Bands: bandsArg(op.M["bands"]), BassesDB: m[0], VoixDB: m[1], AigusDB: m[2], BoostDB: f("boost"),
			SmartVolume: op.M["smart"], TargetOverride: sOr(op.M["override"]), OutputPath: out,
		})
		if err != nil {
			t.Fatal(err)
		}
		return s
	case "micro":
		m := floats(op.M["macros"])
		s, err := e.GenerateSonarMicroConf(MicroParams{
			Bands: bandsArg(op.M["bands"]), BassesDB: m[0], VoixDB: m[1], AigusDB: m[2], BoostDB: f("boost"),
			NoiseCanceling: op.M["nc"], NoiseReduction: op.M["nr"], OutputPath: out,
		})
		if err != nil {
			t.Fatal(err)
		}
		return s
	case "bypass":
		return e.BypassConf(op.M["sink"].(string), op.M["target"].(string), i("channels"), op.M["position"].(string),
			op.M["channel"].(string), op.M["owns"].(bool))
	case "bypass_micro":
		return e.BypassMicroConf()
	case "hesuvi":
		s, err := e.GenerateHesuviConf(i("im"), i("di"), out, op.M["channel"].(string))
		if err != nil {
			t.Fatal(err)
		}
		return s
	case "stream_mix":
		s, err := e.GenerateStreamMixConf(out)
		if err != nil {
			t.Fatal(err)
		}
		return s
	case "sync_stream":
		var en *bool
		if b, ok := op.M["enabled"].(bool); ok {
			en = &b
		}
		return e.SyncStreamMixConf(en)
	case "check_fix":
		a, b := e.CheckAndFixStaleConfigs()
		return []any{a, b}
	case "ensure_eq":
		return e.EnsureSonarEQConfigs()
	case "regen_hesuvi":
		var live func(string, string, string) bool
		if op.M["live"].(bool) {
			ok := op.M["live_ok"].(bool)
			live = func(string, string, string) bool { return ok }
		}
		return e.RegenerateHesuviIfChanged(live)
	case "virtual_sinks":
		return e.GenerateVirtualSinksConf(true)
	case "hrir":
		return e.EnsureHRIRMaterialized(sOr(op.M["id"]))
	case "hrir_choice":
		if err := e.InstallHRIRChoice(sOr(op.M["id"])); err != nil {
			t.Fatal(err)
		}
		return nil
	case "query":
		ch := op.M["channel"].(string)
		var eq, mic any
		if st := e.LoadEQState(ch); st != nil {
			eq = NewObject().Set("bands", bandsCanon(st.Bands)).Set("basses_db", st.BassesDB).Set("voix_db", st.VoixDB).
				Set("aigus_db", st.AigusDB).Set("boost_db", st.BoostDB).Set("smart_volume", st.SmartVolume)
		}
		if st := e.LoadMicroState(); st != nil {
			mic = NewObject().Set("bands", bandsCanon(st.Bands)).Set("basses_db", st.BassesDB).Set("voix_db", st.VoixDB).
				Set("aigus_db", st.AigusDB).Set("boost_db", st.BoostDB).Set("noise_canceling", st.NoiseCanceling).
				Set("noise_reduction", st.NoiseReduction)
		}
		im, di := e.LoadSpatialPct(ch)
		var fb []string
		for c := range e.LinkPermissionFallbackChannels() {
			fb = append(fb, c)
		}
		sort.Strings(fb)
		st := e.LoadStreamMix()
		stream := NewObject()
		for _, c := range StreamChannels {
			stream.Set(c, NewObject().Set("volume", st[c].Volume).Set("muted", st[c].Muted))
		}
		ctl := StreamMixControls(st)
		controls := NewObject()
		for n := 1; n <= len(StreamChannels); n++ {
			for _, s := range []string{"L", "R"} {
				key := fmt.Sprintf("mix%s:Gain %d", s, n)
				controls.Set(key, ctl[key])
			}
		}
		var sc []any
		for _, c := range e.SpatialChannels() {
			sc = append(sc, c)
		}
		name, n, pos := e.ResolveExternalOutput(sOr(op.M["override"]))
		return NewObject().Set("eq_state", eq).Set("micro_state", mic).Set("spatial_pct", []any{im, di}).
			Set("gains", gainsCanon(e.LoadChannelGains(ch))).Set("enabled", e.SpatialEnabled(ch)).
			Set("auto", e.SpatialAuto(ch)).Set("mode", e.SpatialMode(ch)).
			Set("speaker_gains", gainsCanon(e.SpeakerModeGains(ch))).Set("level_gains", gainsCanon(e.PassthroughLevelGains(ch))).
			Set("boost", e.HesuviBoostDB(ch)).Set("dest", e.ChannelDestination(ch)).Set("fallback", append([]string{}, fb...)).
			Set("stream", stream).Set("controls", controls).Set("snapshot", e.ReadOutputSettingSnapshot()).
			Set("spatial_channels", sc).Set("ext", []any{name, n, pos})
	case "parse":
		p := filepath.Join(home, op.M["path"].(string))
		content := ""
		if exists(p) {
			content, _ = readText(p)
		}
		ch := op.M["channel"].(string)
		im, di := e.LoadSpatialPct(ch)
		var restore, layout any
		if s, ok := RestoreMissingTarget(content, op.M["eqch"].(string), op.M["target"].(string)); ok {
			restore = s
		}
		written := TargetAlreadyWritten(p)
		if n, pos, ok := ConfLayout(p); ok {
			layout = []any{n, pos}
		}
		return NewObject().Set("outdated", ConfIsOutdated(content)).Set("bare", ConfHasBareLadspa(content)).
			Set("spatial_drift", HesuviConfHasSpatialDrift(content, im, di)).
			Set("gain_drift", HesuviConfHasGainDrift(content, e.LoadChannelGains(ch))).
			Set("speakers_drift", e.HesuviConfHasSpeakersDrift(content, ch)).
			Set("restore", restore).Set("written", written).Set("layout", layout).
			Set("pause_fixed", EnsurePauseOnIdle(p))
	case "mark_fallback":
		return e.MarkLinkPermissionFallback(op.M["channel"].(string))
	case "save_stream":
		var vol *int
		var muted *bool
		if _, ok := op.M["volume"].(Int); ok {
			n := i("volume")
			vol = &n
		}
		if b, ok := op.M["muted"].(bool); ok {
			muted = &b
		}
		e.SaveStreamMixChannel(op.M["channel"].(string), vol, muted)
		return nil
	case "backup":
		if b := e.BackupConf(filepath.Join(home, op.M["path"].(string))); b != "" {
			return b
		}
		return "None"
	default:
		t.Fatalf("unknown op %s", k)
	}
	return nil
}
