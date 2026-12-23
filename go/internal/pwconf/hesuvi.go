package pwconf

import (
	"fmt"
	"io"
	"math"
	"os"
	"path/filepath"
	"strings"
)

// HesuviChannels is _HESUVI_CHANNELS.
var HesuviChannels = []string{"FL", "FR", "FC", "LFE", "RL", "RR", "SL", "SR"}

type gainSrc struct {
	ch string
	g  float64
}

// downmixGains is _DOWNMIX_GAINS (ITU-R BS.775), sides L then R.
var downmixGains = []struct {
	side string
	srcs []gainSrc
}{
	{"L", []gainSrc{{"FL", 1.0}, {"FC", 0.7071}, {"SL", 0.7071}, {"RL", 0.7071}}},
	{"R", []gainSrc{{"FR", 1.0}, {"FC", 0.7071}, {"SR", 0.7071}, {"RR", 0.7071}}},
}

var hesuviConvolvers = []struct {
	name string
	idx  int
}{
	{"convFL_L", 0}, {"convFL_R", 1}, {"convSL_L", 2}, {"convSL_R", 3},
	{"convRL_L", 4}, {"convRL_R", 5}, {"convFC_L", 6}, {"convFR_R", 7},
	{"convFR_L", 8}, {"convSR_R", 9}, {"convSR_L", 10}, {"convRR_R", 11},
	{"convRR_L", 12}, {"convFC_R", 13}, {"convLFE_L", 6}, {"convLFE_R", 13},
}

var hesuviCopyConvLinks = []struct {
	ch    string
	convs []string
}{
	{"FL", []string{"convFL_L", "convFL_R"}}, {"SL", []string{"convSL_L", "convSL_R"}},
	{"RL", []string{"convRL_L", "convRL_R"}}, {"FC", []string{"convFC_L"}},
	{"FR", []string{"convFR_R", "convFR_L"}}, {"SR", []string{"convSR_R", "convSR_L"}},
	{"RR", []string{"convRR_R", "convRR_L"}}, {"FC", []string{"convFC_R"}},
	{"LFE", []string{"convLFE_L", "convLFE_R"}},
}

var hesuviConvMixLinks = []struct {
	conv, mixer string
	idx         int
}{
	{"convFL_L", "mixL", 1}, {"convFL_R", "mixR", 1}, {"convSL_L", "mixL", 2}, {"convSL_R", "mixR", 2},
	{"convRL_L", "mixL", 3}, {"convRL_R", "mixR", 3}, {"convFC_L", "mixL", 4}, {"convFC_R", "mixR", 4},
	{"convFR_R", "mixR", 5}, {"convFR_L", "mixL", 5}, {"convSR_R", "mixR", 6}, {"convSR_L", "mixL", 6},
	{"convRR_R", "mixR", 7}, {"convRR_L", "mixL", 7}, {"convLFE_R", "mixR", 8}, {"convLFE_L", "mixL", 8},
}

const (
	ChannelGainMinDB = -12.0
	ChannelGainMaxDB = 6.0
)

// Node / conf names.
func hesuviSuffix(ch string) string {
	if ch == "game" {
		return ""
	}
	return "-" + ch
}

// HesuviConfName is _hesuvi_conf_name.
func HesuviConfName(ch string) string {
	return "sink-virtual-surround-7.1-hesuvi" + hesuviSuffix(ch) + ".conf"
}
func HesuviInputNode(ch string) string {
	return "effect_input.virtual-surround-7.1-hesuvi" + hesuviSuffix(ch)
}
func HesuviOutputNode(ch string) string {
	return "effect_output.virtual-surround-7.1-hesuvi" + hesuviSuffix(ch)
}
func DownmixInputNode(ch string) string  { return "effect_input.sonar-" + ch + "-downmix" }
func DownmixOutputNode(ch string) string { return "effect_output.sonar-" + ch + "-downmix" }
func LevelsInputNode(ch string) string   { return "effect_input.sonar-" + ch + "-surround-levels" }
func LevelsOutputNode(ch string) string  { return "effect_output.sonar-" + ch + "-surround-levels" }

// ── sonar_spatial_audio*.json readers ────────────────────────────────────

func (e *Env) spatialJSON(channel string) (*Object, bool) {
	p := e.spatialPath(channel)
	if !exists(p) {
		return NewObject(), true
	}
	s, err := readText(p)
	if err != nil {
		return nil, false
	}
	v, err := JSONLoads(s)
	if err != nil {
		return nil, false
	}
	o, ok := v.(*Object)
	return o, ok
}

// LoadSpatialPct is _load_spatial_pct: (immersion, distance), 50/50 default.
func (e *Env) LoadSpatialPct(channel string) (int, int) {
	o, ok := e.spatialJSON(channel)
	if !ok {
		return 50, 50
	}
	im, err1 := pyIntOf(o.Get("immersion", Int("50")))
	di, err2 := pyIntOf(o.Get("distance", Int("50")))
	if err1 != nil || err2 != nil {
		return 50, 50
	}
	return im, di
}

// LoadChannelGains is _load_channel_gains: per-speaker dB, clamped, 0.1 dB.
func (e *Env) LoadChannelGains(channel string) map[string]float64 {
	g := map[string]float64{}
	for _, ch := range HesuviChannels {
		g[ch] = 0.0
	}
	o, ok := e.spatialJSON(channel)
	if !ok {
		return g
	}
	saved, isObj := o.Get("channel_gains", nil).(*Object)
	if !isObj {
		return g
	}
	for _, ch := range HesuviChannels {
		v, err := pyFloatOf(saved.Get(ch, 0.0))
		if err != nil {
			continue
		}
		g[ch] = pyRound(pyMax(ChannelGainMinDB, pyMin(ChannelGainMaxDB, v)), 1)
	}
	return g
}

// SpatialEnabled is _spatial_enabled (missing / unreadable = on).
func (e *Env) SpatialEnabled(channel string) bool {
	o, ok := e.spatialJSON(channel)
	if !ok {
		return true
	}
	return Truthy(o.Get("enabled", true))
}

// SpatialAuto is _spatial_auto.
func (e *Env) SpatialAuto(channel string) bool {
	o, ok := e.spatialJSON(channel)
	if !ok {
		return false
	}
	return Truthy(o.Get("auto", false))
}

// SpatialMode is _spatial_mode: "speakers" or "headphones".
func (e *Env) SpatialMode(channel string) string {
	o, ok := e.spatialJSON(channel)
	if ok {
		if m, _ := o.Get("mode", nil).(string); m == "speakers" {
			return "speakers"
		}
	}
	return "headphones"
}

func anyNonZero(g map[string]float64) bool {
	for _, ch := range HesuviChannels {
		if math.Abs(g[ch]) >= 0.05 {
			return true
		}
	}
	return false
}

// SpeakerModeGains is _speaker_mode_gains (nil = None).
func (e *Env) SpeakerModeGains(channel string) map[string]float64 {
	if e.SpatialMode(channel) != "speakers" || !e.SpatialEnabled(channel) {
		return nil
	}
	if g := e.LoadChannelGains(channel); anyNonZero(g) {
		return g
	}
	return nil
}

// PassthroughLevelGains is _passthrough_level_gains (nil = None).
func (e *Env) PassthroughLevelGains(channel string) map[string]float64 {
	if !e.SpatialEnabled(channel) {
		return nil
	}
	if g := e.LoadChannelGains(channel); anyNonZero(g) {
		return g
	}
	return nil
}

// HesuviBoostDB is _hesuvi_boost_db.
func (e *Env) HesuviBoostDB(channel string) float64 {
	b := 0.0
	if st := e.LoadEQState(channel); st != nil {
		b = st.BoostDB
	}
	return clampF(b, -12.0, 12.0)
}

// HesuviGainsSegment is _hesuvi_gains_segment.
func HesuviGainsSegment(g map[string]float64) string {
	if !anyNonZero(g) {
		return ""
	}
	var parts []string
	for _, ch := range HesuviChannels {
		parts = append(parts, ch+"="+pyFixedSigned(g[ch], 1))
	}
	return "  |  Gains: " + strings.Join(parts, " ")
}

// ChannelDestination is channel_destination: the user's per-channel output
// when present in the graph (Env.ResolveOutputNode), else the headset.
func (e *Env) ChannelDestination(channel string) string {
	physical := e.PhysicalOutGame
	if channel == "chat" {
		physical = e.PhysicalOutChat
	}
	data, ok := loadJSONObject(e.channelOutputsPath())
	if !ok {
		data = NewObject()
	}
	v := data.Get(channel, nil)
	chosen, _ := v.(string)
	if !Truthy(v) || chosen == physical || chosen == "" {
		e.Absent.Note(channel, "")
		return physical
	}
	if e.ResolveOutputNode != nil {
		if r := e.ResolveOutputNode(chosen); r != "" {
			e.Absent.Note(channel, "")
			return r
		}
	}
	if e.Absent.Note(channel, chosen) {
		e.log().Info("channel's saved output is not present", "channel", channel, "saved", chosen, "using", physical)
	}
	return physical
}

// ── HeSuVi conf ──────────────────────────────────────────────────────────

const ind20 = "                    "

func downmixModule(channel, dest string, gains map[string]float64) string {
	var nodes, links []string
	for _, ch := range HesuviChannels {
		nodes = append(nodes, ind20+"{ type = builtin  label = copy  name = dm"+ch+" }")
	}
	for _, sd := range downmixGains {
		var ctl []string
		for i, s := range sd.srcs {
			g := s.g
			if gains != nil {
				if v, ok := gains[s.ch]; ok && math.Abs(v) >= 0.05 {
					g = pyRound(g*math.Pow(10, v/20.0), 4)
				}
			}
			ctl = append(ctl, fmt.Sprintf(`"Gain %d" = %s`, i+1, pyRepr(g)))
		}
		nodes = append(nodes, ind20+"{ type = builtin  label = mixer  name = dmix"+sd.side+"  control = { "+strings.Join(ctl, "  ")+" } }")
		for i, s := range sd.srcs {
			links = append(links, fmt.Sprintf(`%s{ output = "dm%s:Out"  input = "dmix%s:In %d" }`, ind20, s.ch, sd.side, i+1))
		}
	}
	var ins []string
	for _, ch := range HesuviChannels {
		ins = append(ins, `"dm`+ch+`:In"`)
	}
	cap := pyCapitalize(channel)
	return "  { name = libpipewire-module-filter-chain\n    flags = [ nofail ]\n    args = {\n" +
		"      node.description = \"Stereo downmix (" + cap + ")\"\n" +
		"      media.name       = \"Stereo downmix (" + cap + ")\"\n" +
		"      filter.graph = {\n        nodes = [\n" + strings.Join(nodes, "\n") + "\n        ]\n" +
		"        links = [\n" + strings.Join(links, "\n") + "\n        ]\n" +
		"        inputs  = [ " + strings.Join(ins, " ") + " ]\n" +
		"        outputs = [ \"dmixL:Out\" \"dmixR:Out\" ]\n      }\n" +
		"      capture.props = {\n" +
		"        node.name      = \"" + DownmixInputNode(channel) + "\"\n" +
		"        media.class    = Audio/Sink/Internal\n        audio.channels = 8\n" +
		"        audio.position = [ FL FR FC LFE RL RR SL SR ]\n      }\n" +
		"      playback.props = {\n" +
		"        node.name          = \"" + DownmixOutputNode(channel) + "\"\n" +
		"        node.target        = \"" + dest + "\"\n" +
		"        target.object      = \"" + dest + "\"\n" +
		"        node.dont-fallback = true\n        node.linger        = true\n" +
		"        node.autoconnect   = false\n        node.pause-on-idle = false\n" +
		"        audio.channels     = 2\n        audio.position     = [ FL FR ]\n      }\n    }\n  }\n"
}

func levelsModule(channel, dest string, gains map[string]float64) string {
	var nodes, ins, outs []string
	for _, ch := range HesuviChannels {
		nodes = append(nodes, ind20+"{ type = builtin  name = lvl"+ch+"  label = bq_highshelf"+
			"  control = { Freq = 10  Q = 0.7071  Gain = "+pyFixed(gains[ch], 1)+" } }")
		ins = append(ins, `"lvl`+ch+`:In"`)
		outs = append(outs, `"lvl`+ch+`:Out"`)
	}
	cap := pyCapitalize(channel)
	return "  { name = libpipewire-module-filter-chain\n    flags = [ nofail ]\n    args = {\n" +
		"      node.description = \"Surround levels (" + cap + ")\"\n" +
		"      media.name       = \"Surround levels (" + cap + ")\"\n" +
		"      filter.graph = {\n        nodes = [\n" + strings.Join(nodes, "\n") + "\n        ]\n" +
		"        inputs  = [ " + strings.Join(ins, " ") + " ]\n" +
		"        outputs = [ " + strings.Join(outs, " ") + " ]\n      }\n" +
		"      capture.props = {\n" +
		"        node.name      = \"" + LevelsInputNode(channel) + "\"\n" +
		"        media.class    = Audio/Sink/Internal\n        audio.channels = 8\n" +
		"        audio.position = [ FL FR FC LFE RL RR SL SR ]\n      }\n" +
		"      playback.props = {\n" +
		"        node.name          = \"" + LevelsOutputNode(channel) + "\"\n" +
		"        node.target        = \"" + dest + "\"\n" +
		"        target.object      = \"" + dest + "\"\n" +
		"        node.dont-fallback = true\n        node.linger        = true\n" +
		"        node.autoconnect   = false\n        node.pause-on-idle = false\n" +
		"        audio.channels     = 8\n        audio.position     = [ FL FR FC LFE RL RR SL SR ]\n      }\n    }\n  }\n"
}

// GenerateHesuviConf is generate_hesuvi_conf: "" (nothing written) when no
// device is attached. outputPath "" = the live conf. For "game" it also
// removes a static duplicate from pipewire.conf.d.
func (e *Env) GenerateHesuviConf(immersionPct, distancePct int, outputPath, channel string) (string, error) {
	if !e.deviceAttached() {
		e.log().Warn("Skipping HeSuVi config generation: no Arctis device attached.")
		return "", nil
	}
	dest := e.ChannelDestination(channel)
	if outputPath == "" {
		outputPath = e.HesuviConfPath(channel)
	}
	if channel == "game" {
		static := filepath.Join(e.SinksConfDir(), "sink-virtual-surround-7.1-hesuvi.conf")
		if exists(static) {
			e.log().Warn("Removing duplicate HeSuVi config from pipewire.conf.d")
			if err := os.Remove(static); err != nil {
				return "", err
			}
		}
	}
	immersionPct = clampI(immersionPct, 0, 100)
	distancePct = clampI(distancePct, 0, 100)
	immersionDB := float64(immersionPct) / 100.0 * 12.0
	distanceWet := float64(distancePct) / 100.0
	boost := e.HesuviBoostDB(channel)
	gains := e.LoadChannelGains(channel)

	I := ind20
	var nodes []string
	nodes = append(nodes, I+"# duplicate inputs")
	for _, ch := range HesuviChannels {
		nodes = append(nodes, I+"{ type = builtin  label = copy  name = copy"+ch+" }")
	}
	nodes = append(nodes, I+"# immersion gain")
	for _, ch := range HesuviChannels {
		nodes = append(nodes, I+"{ type = builtin  name = gain"+ch+"  label = bq_highshelf"+
			"  control = { Freq = 10  Q = 0.7071  Gain = "+pyFixed(immersionDB+gains[ch], 1)+" } }")
	}
	nodes = append(nodes, I+"# apply hrir — HeSuVi 14-channel WAV")
	for _, c := range hesuviConvolvers {
		nodes = append(nodes, fmt.Sprintf(`%s{ type = builtin  label = convolver  name = %s  config = { filename = "%s" channel = %2d } }`,
			I, c.name, e.HRIRDest(), c.idx))
	}
	nodes = append(nodes, I+"# stereo output mixers", I+"{ type = builtin  label = mixer  name = mixL }", I+"{ type = builtin  label = mixer  name = mixR }")

	plate := ""
	if distancePct > 0 {
		plate = e.ladspa("plate_1423.so")
	}
	if plate != "" {
		nodes = append(nodes, I+"# distance reverb (LADSPA plate — requires swh-plugins)")
		for _, s := range []string{"L", "R"} {
			nodes = append(nodes, I+"{ type = ladspa  name = plate_"+s+"  plugin = "+plate+"  label = plate"+
				`  control = { "Reverb time" = 2.5  "Damping" = 0.5  "Dry/wet mix" = `+pyFixed(distanceWet, 2)+" } }")
		}
	}
	limiter := e.ladspa("fast_lookahead_limiter_1913.so")
	makeup := limiter != "" && boost > 0.01
	if limiter != "" {
		in := 0.0
		if makeup {
			in = -boost
		}
		nodes = append(nodes, I+"# output limiter (LADSPA fast lookahead — requires swh-plugins)",
			I+"{ type = ladspa  name = limiter  plugin = "+limiter+"  label = fastLookaheadLimiter"+
				`  control = { "Input gain (dB)" = `+pyFixed(in, 1)+`  "Limit (dB)" = -1.0  "Release time (s)" = 0.1 } }`)
	}
	if makeup {
		nodes = append(nodes, I+"# Volume Boost make-up gain, reapplied after the limiter (issue #237)")
		for _, s := range []string{"L", "R"} {
			nodes = append(nodes, I+"{ type = builtin  name = boost"+s+"  label = bq_highshelf"+
				"  control = { Freq = 10.0  Q = 0.7071  Gain = "+pyFixed(boost, 1)+" } }")
		}
	}

	var links []string
	links = append(links, I+"# copy → gain")
	for _, ch := range HesuviChannels {
		links = append(links, I+`{ output = "copy`+ch+`:Out"  input = "gain`+ch+`:In" }`)
	}
	links = append(links, I+"# gain → convolvers")
	for _, c := range hesuviCopyConvLinks {
		for _, conv := range c.convs {
			links = append(links, I+`{ output = "gain`+c.ch+`:Out"  input = "`+conv+`:In" }`)
		}
	}
	links = append(links, I+"# convolvers → mixers")
	for _, c := range hesuviConvMixLinks {
		links = append(links, fmt.Sprintf(`%s{ output = "%s:Out"  input = "%s:In %d" }`, I, c.conv, c.mixer, c.idx))
	}
	preL, preR := "mixL:Out", "mixR:Out"
	if plate != "" {
		links = append(links, I+"# mixers → plate reverb",
			I+`{ output = "mixL:Out"  input = "plate_L:Input" }`,
			I+`{ output = "mixR:Out"  input = "plate_R:Input" }`)
		preL, preR = "plate_L:Left output", "plate_R:Right output"
	}
	outL, outR := preL, preR
	if limiter != "" {
		links = append(links, I+"# -> output limiter",
			I+`{ output = "`+preL+`"  input = "limiter:Input 1" }`,
			I+`{ output = "`+preR+`"  input = "limiter:Input 2" }`)
		outL, outR = "limiter:Output 1", "limiter:Output 2"
	}
	if makeup {
		links = append(links, I+"# limiter -> Volume Boost make-up gain",
			I+`{ output = "`+outL+`"  input = "boostL:In" }`,
			I+`{ output = "`+outR+`"  input = "boostR:In" }`)
		outL, outR = "boostL:Out", "boostR:Out"
	}

	desc := "Virtual Surround Sink"
	if channel != "game" {
		desc = "Virtual Surround Sink (" + pyCapitalize(channel) + ")"
	}
	pause := "        node.pause-on-idle = false\n"
	if channel == "output" {
		pause = ""
	}
	boostSeg := ""
	if boost > 0.01 {
		boostSeg = "  |  Boost: " + pyFixed(boost, 1) + " dB"
	}
	dm := e.SpeakerModeGains(channel)
	spk := ""
	if dm != nil {
		spk = "  |  Speakers"
	}
	lvl := e.PassthroughLevelGains(channel)
	if lvl != nil {
		spk += "  |  Levels"
	}

	text := "# Auto-generated by Arctis Sound Manager — DO NOT EDIT\n" +
		confVersionHeader() + "\n" +
		fmt.Sprintf("# HeSuVi 7.1 Virtual Surround  |  Immersion: %d%%  |  Distance: %d%%", immersionPct, distancePct) +
		boostSeg + HesuviGainsSegment(gains) + spk + "\n" +
		"context.modules = [\n  { name = libpipewire-module-filter-chain\n    flags = [ nofail ]\n    args = {\n" +
		"      node.description = \"" + desc + "\"\n" +
		"      media.name       = \"" + desc + "\"\n" +
		"      filter.graph = {\n        nodes = [\n" + strings.Join(nodes, "\n") + "\n        ]\n" +
		"        links = [\n" + strings.Join(links, "\n") + "\n        ]\n" +
		`        inputs  = [ "copyFL:In" "copyFR:In" "copyFC:In" "copyLFE:In" "copyRL:In" "copyRR:In" "copySL:In" "copySR:In" ]` + "\n" +
		`        outputs = [ "` + outL + `" "` + outR + `" ]` + "\n      }\n" +
		"      capture.props = {\n" +
		"        node.name      = \"" + HesuviInputNode(channel) + "\"\n" +
		"        media.class    = Audio/Sink/Internal\n        audio.channels = 8\n" +
		"        audio.position = [ FL FR FC LFE RL RR SL SR ]\n      }\n" +
		"      playback.props = {\n" +
		"        node.name          = \"" + HesuviOutputNode(channel) + "\"\n" +
		"        node.target        = \"" + dest + "\"\n" +
		"        target.object      = \"" + dest + "\"\n" +
		"        node.dont-fallback = true\n        node.linger        = true\n" +
		pause +
		"        audio.channels     = 2\n        audio.position     = [ FL FR ]\n      }\n    }\n  }\n" +
		downmixModule(channel, dest, dm) + levelsModule(channel, dest, lvl) + "]\n"
	if err := WriteConf(outputPath, text); err != nil {
		return text, err
	}
	return text, nil
}

// ── HRIR WAV ─────────────────────────────────────────────────────────────

func copyFile(src, dst string) error {
	in, err := os.Open(src)
	if err != nil {
		return err
	}
	defer in.Close()
	st, err := in.Stat()
	if err != nil {
		return err
	}
	out, err := os.OpenFile(dst, os.O_WRONLY|os.O_CREATE|os.O_TRUNC, st.Mode().Perm())
	if err != nil {
		return err
	}
	if _, err := io.Copy(out, in); err != nil {
		out.Close()
		return err
	}
	if err := out.Close(); err != nil {
		return err
	}
	return os.Chmod(dst, st.Mode().Perm())
}

func (e *Env) packageHRIR(id string) string {
	if e.PackageHRIRPath == nil || id == "" {
		return ""
	}
	return e.PackageHRIRPath(id)
}

func (e *Env) installHRIR(src string) error {
	dest := e.HRIRDest()
	if err := os.MkdirAll(filepath.Dir(dest), 0o755); err != nil {
		return err
	}
	if err := os.Remove(dest); err != nil && !os.IsNotExist(err) {
		return err
	}
	return copyFile(src, dest)
}

// EnsureHRIRMaterialized is ensure_hrir_materialized: copy the configured
// (hrirID, else Env.HrirID, else the bundled default) HRIR into place when
// no non-empty WAV is there. True if it wrote the file.
func (e *Env) EnsureHRIRMaterialized(hrirID string) bool {
	if st, err := os.Stat(e.HRIRDest()); err == nil && st.Size() > 0 {
		return false
	}
	if hrirID == "" {
		hrirID = e.HrirID
	}
	src := e.packageHRIR(hrirID)
	if src == "" {
		src = e.packageHRIR(DefaultHRIRID)
	}
	if src == "" {
		e.log().Warn("No bundled HRIR WAV available to materialise")
		return false
	}
	if err := e.installHRIR(src); err != nil {
		e.log().Warn("Failed to materialise HRIR WAV", "err", err)
		return false
	}
	return true
}

// InstallHRIRChoice is the file part of apply_hrir_choice: copy the chosen
// (or default) HRIR over the convolver WAV. The orchestrator must then
// restart filter-chain and re-own the spatial links.
func (e *Env) InstallHRIRChoice(hrirID string) error {
	id := hrirID
	if id == "" {
		id = DefaultHRIRID
	}
	src := e.packageHRIR(id)
	if src == "" {
		e.log().Warn("HRIR WAV not found", "id", id)
		return nil
	}
	return e.installHRIR(src)
}
