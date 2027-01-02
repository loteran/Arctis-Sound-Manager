package pwconf

import (
	"fmt"
	"strings"
)

// MicroParams are generate_sonar_micro_conf's arguments.
type MicroParams struct {
	Bands                     []EqBand
	BassesDB, VoixDB, AigusDB float64
	BoostDB                   float64
	NoiseCanceling            any    // dict (*Object) or nil
	NoiseReduction            any    // dict (*Object) or nil
	OutputPath                string // "" = live conf + state snapshot
}

func asObj(v any) *Object {
	if o, ok := v.(*Object); ok {
		return o
	}
	return NewObject()
}

func getF(o *Object, k string, def float64) float64 {
	f, err := pyFloatOf(o.Get(k, def))
	if err != nil {
		return def
	}
	return f
}

// GenerateSonarMicroConf is generate_sonar_micro_conf.
func (e *Env) GenerateSonarMicroConf(p MicroParams) (string, error) {
	writesLive := p.OutputPath == ""
	outPath := p.OutputPath
	if writesLive {
		outPath = e.MicroConfPath()
	}
	captureTarget := ""
	if e.deviceAttached() {
		captureTarget = e.PhysicalIn
	}
	if captureTarget == "" {
		captureTarget = TargetAlreadyWritten(outPath)
	}
	boost := clampF(p.BoostDB, -12.0, 12.0)
	var active []EqBand
	for _, b := range p.Bands {
		if isActive(b) {
			active = append(active, b)
		}
	}
	macroVals := []float64{p.BassesDB, p.VoixDB, p.AigusDB}

	nc := p.NoiseCanceling
	if !Truthy(nc) {
		nc = NewObject()
	}
	nr := p.NoiseReduction
	if !Truthy(nr) {
		nr = NewObject()
	}
	ncO, nrO := asObj(nc), asObj(nr)
	bg := asObj(nrO.Get("bgReduction", nil))
	impact := asObj(nrO.Get("impactReduction", nil))
	ng := asObj(nrO.Get("noiseGate", nil))
	comp := asObj(nrO.Get("compressor", nil))
	on := func(o *Object) bool { return Truthy(o.Get("enabled", false)) }
	hasProcessing := on(ncO) || on(bg) || on(impact) || on(ng) || on(comp)

	flat := len(active) == 0 && abs(boost) < 0.01 && !hasProcessing
	for _, v := range macroVals {
		flat = flat && abs(v) < 0.01
	}
	save := func() {
		if writesLive {
			e.SaveMicroState(p.Bands, p.BassesDB, p.VoixDB, p.AigusDB, boost, nc, nr)
		}
	}
	if flat {
		text := e.BypassMicroConf()
		if err := WriteConf(outPath, text); err != nil {
			return text, err
		}
		save()
		return text, nil
	}

	rack := BandSlotRack(active)
	var filters []namedBand
	for i, b := range rack {
		filters = append(filters, namedBand{fmt.Sprintf("bq%d", i), b})
	}
	for i, m := range macroOrder {
		mp := macroParams[m]
		filters = append(filters, namedBand{"macro_" + m, EqBand{mp[0], macroVals[i], mp[1], "peakingEQ", true}})
	}
	var nodes, links []string
	for _, f := range filters {
		nodes = append(nodes, nodeBlock(f.name, label(f.band), f.band.Freq, f.band.Q, f.band.Gain))
	}
	for i := 0; i < len(filters)-1; i++ {
		links = append(links, link(filters[i].name, filters[i+1].name))
	}
	nodes = append(nodes, "                    { type = builtin  name = boost  label = bq_highshelf\n"+
		"                      control = { Freq = 10.0  Q = 0.7071  Gain = "+pyRepr(boost)+" } }")
	links = append(links, link(filters[len(filters)-1].name, "boost"))
	last, lastLadspa := "boost", false
	smartLink := func(name string, isLadspa bool) string {
		outPort, inPort := "Out", "In"
		if lastLadspa {
			outPort = "Output"
			if pp, ok := ladspaAudioPorts[last]; ok {
				outPort = pp[1]
			}
		}
		if isLadspa {
			inPort = "Input"
			if pp, ok := ladspaAudioPorts[name]; ok {
				inPort = pp[0]
			}
		}
		return `                    { output = "` + last + ":" + outPort + `"  input = "` + name + ":" + inPort + `" }`
	}
	add := func(name string, isLadspa bool, node string) {
		nodes = append(nodes, node)
		links = append(links, smartLink(name, isLadspa))
		last, lastLadspa = name, isLadspa
	}

	if on(bg) {
		v := clampF(getF(bg, "value", 0.0), 0.0, 1.0)
		hp := 30.0 + v*320.0
		add("nr_bg", false, "                    { type = builtin  name = nr_bg  label = bq_highpass\n"+
			"                      control = { Freq = "+pyFixed(hp, 1)+"  Q = 0.7071  Gain = 0.0 } }")
	}
	if on(impact) {
		v := clampF(getF(impact, "value", 0.0), 0.0, 1.0)
		g := -v * 12.0
		if abs(g) >= 0.01 {
			add("nr_impact", false, "                    { type = builtin  name = nr_impact  label = bq_highshelf\n"+
				"                      control = { Freq = 4000.0  Q = 0.7071  Gain = "+pyFixed(g, 1)+" } }")
		}
	}
	if on(ng) {
		ref := e.ladspa("gate_1410.so")
		if ref == "" {
			e.log().Warn("LADSPA plugin gate_1410 not found — skipping noise gate node")
		} else {
			th := clampF(getF(ng, "value", -40.0), -60.0, -10.0)
			add("ngate", true, "                    { type = ladspa  name = ngate  plugin = "+ref+"  label = gate\n"+
				`                      control = { "Threshold (dB)" = `+pyFixed(th, 1)+
				`  "Attack (ms)" = 5.0  "Hold (ms)" = 50.0  "Decay (ms)" = 100.0`+
				`  "Range (dB)" = -90.0`+
				`  "Output select (-1 = key listen, 0 = gate, 1 = bypass)" = 0`+
				` } }`)
		}
	}
	if on(ncO) {
		if engine, _ := ncO.Get("engine", "rnnoise").(string); engine == "deepfilternet" {
			ref := ""
			if e.DeepFilterRef != nil {
				ref = e.DeepFilterRef()
			}
			if ref == "" {
				e.log().Warn("DeepFilterNet LADSPA plugin not found — skipping noise cancellation node")
			} else {
				att := clampF(getF(ncO, "value", 0.9)*100.0, 0.0, 100.0)
				add("dfn", true, "                    { type = ladspa  name = dfn\n"+
					"                      plugin = "+ref+"  label = deep_filter_mono\n"+
					`                      control = { "Attenuation Limit (dB)" = `+pyFixed(att, 1)+` } }`)
			}
		} else {
			ref := e.ladspa("librnnoise_ladspa.so")
			if ref == "" {
				e.log().Warn("LADSPA plugin librnnoise_ladspa not found — skipping noise cancellation node")
			} else {
				vad := clampF(getF(ncO, "value", 0.5)*100, 0.0, 100.0)
				add("rnnoise", true, "                    { type = ladspa  name = rnnoise\n"+
					"                      plugin = "+ref+"  label = noise_suppressor_mono\n"+
					`                      control = { "VAD Threshold (%)" = `+pyFixed(vad, 1)+` } }`)
			}
		}
	}
	if on(comp) {
		ref := e.ladspa("sc4m_1916.so")
		if ref == "" {
			e.log().Warn("LADSPA plugin sc4m_1916 not found — skipping micro compressor node")
		} else {
			v := clampF(getF(comp, "value", 0.0), 0.0, 1.0)
			add("comp", true, "                    { type = ladspa  name = comp  plugin = "+ref+"  label = sc4m\n"+
				`                      control = { "RMS/peak" = 0.5`+
				`  "Attack time (ms)" = 10.0  "Release time (ms)" = 150.0`+
				`  "Threshold level (dB)" = `+pyFixed(-10.0-v*20.0, 1)+
				`  "Ratio (1:n)" = `+pyFixed(2.0+v*6.0, 1)+
				`  "Knee radius (dB)" = 6.0`+
				`  "Makeup gain (dB)" = `+pyFixed(v*10.0, 1)+
				` } }`)
		}
	}
	lastOut := "Out"
	if lastLadspa {
		lastOut = "Output"
		if pp, ok := ladspaAudioPorts[last]; ok {
			lastOut = pp[1]
		}
	}
	text := "# Auto-generated by Arctis Sound Manager — DO NOT EDIT\n" +
		confVersionHeader() + "\n" +
		fmt.Sprintf("# Channel: micro  |  Band slots: %d  |  Macros: 3\n", len(rack)) +
		"context.modules = [\n  { name = libpipewire-module-filter-chain\n    flags = [ nofail ]\n    args = {\n" +
		"      node.description = \"Sonar Micro EQ\"\n" +
		"      filter.graph = {\n        nodes = [\n" + strings.Join(nodes, "\n") + "\n        ]\n" +
		"        links = [\n" + strings.Join(links, "\n") + "\n        ]\n" +
		`        inputs  = [ "` + filters[0].name + `:In" ]` + "\n" +
		`        outputs = [ "` + last + ":" + lastOut + `" ]` + "\n      }\n" +
		microProps(captureTarget)
	if err := WriteConf(outPath, text); err != nil {
		return text, err
	}
	save()
	return text, nil
}

func microProps(target string) string {
	return "      capture.props = {\n" +
		"        node.name      = \"effect_input.sonar-micro-eq\"\n" +
		"        node.passive   = true\n" +
		"        node.autoconnect     = false\n" +
		"        state.restore-target = false\n" +
		"        target.object  = \"" + target + "\"\n" +
		"        audio.rate     = 48000\n" +
		"        audio.channels = 1\n" +
		"        audio.position = [ MONO ]\n      }\n" +
		"      playback.props = {\n" +
		"        node.name             = \"effect_output.sonar-micro-eq\"\n" +
		"        media.class           = Audio/Source\n" +
		"        audio.rate            = 48000\n" +
		"        audio.channels        = 1\n" +
		"        audio.position        = [ MONO ]\n" +
		"        node.latency          = 1024/48000\n" +
		"        node.lock-quantum     = true\n" +
		"        priority.session      = 1010\n      }\n    }\n  }\n]\n"
}

// BypassMicroConf is _bypass_micro_conf (targets PhysicalIn as-is).
func (e *Env) BypassMicroConf() string {
	return "# Auto-generated by Arctis Sound Manager — micro passthrough (all gains = 0)\n" +
		confVersionHeader() + "\n" +
		"context.modules = [\n  { name = libpipewire-module-filter-chain\n    flags = [ nofail ]\n    args = {\n" +
		"      node.description = \"Sonar Micro EQ (bypass)\"\n" +
		"      filter.graph = {\n        nodes = [\n" +
		"                    { type = builtin  name = copy  label = copy }\n        ]\n" +
		"        inputs  = [ \"copy:In\" ]\n        outputs = [ \"copy:Out\" ]\n      }\n" +
		microProps(e.PhysicalIn)
}
