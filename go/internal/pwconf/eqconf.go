package pwconf

import (
	"fmt"
	"strings"
)

// Channel tables (sonar_pw_settings.py).
const (
	Surround      = "effect_input.virtual-surround-7.1-hesuvi"
	SurroundMedia = "effect_input.virtual-surround-7.1-hesuvi-media"
	DefaultHRIRID = "atmos"
)

var channelChannels = map[string]int{"game": 8, "chat": 2, "media": 8, "aux": 8, "output": 8}

const pos71 = "FL FR FC LFE RL RR SL SR"

var channelPosition = map[string]string{"game": pos71, "chat": "FL FR", "media": pos71, "aux": pos71, "output": pos71}

var channelTarget = map[string]string{"game": Surround, "media": Surround, "aux": Surround, "output": ""}

var extOutputPositions = map[int]string{2: "FL FR", 4: "FL FR RL RR", 6: "FL FR FC LFE RL RR", 8: pos71}

// EQParams are generate_sonar_eq_conf's arguments.
type EQParams struct {
	Bands                     []EqBand
	BassesDB, VoixDB, AigusDB float64
	BoostDB                   float64
	SmartVolume               any    // the smart_volume dict (*Object) or nil (None)
	TargetOverride            string // "" = None
	// OutputPath: "" writes the live conf and snapshots the EQ state; an
	// explicit path (diffing, repair, os.DevNull) does not snapshot.
	OutputPath string
}

// ResolveExternalOutput is _resolve_external_output: (sink, channels,
// position), ("", 2, "FL FR") when nothing suitable.
func (e *Env) ResolveExternalOutput(override string) (string, int, string) {
	if override == "" {
		override = e.ExternalOutputSetting
	}
	if e.PickExternalSink != nil {
		if name, ch, ok := e.PickExternalSink(override); ok {
			p, ok := extOutputPositions[ch]
			if !ok {
				p = "FL FR"
			}
			return name, ch, p
		}
	}
	return "", 2, "FL FR"
}

// SyncOutputSettingSnapshot is _sync_output_setting_snapshot.
func (e *Env) SyncOutputSettingSnapshot() {
	if err := writePlain(e.outputSnapshotPath(), e.ExternalOutputSetting); err != nil {
		e.log().Warn("Could not record external-output setting snapshot", "err", err)
	}
}

// ReadOutputSettingSnapshot is _read_output_setting_snapshot.
func (e *Env) ReadOutputSettingSnapshot() string {
	s, err := readText(e.outputSnapshotPath())
	if err != nil {
		return ""
	}
	return pyStrip(s)
}

// GenerateSonarEQConf is generate_sonar_eq_conf: build (and write) the
// filter-chain conf of a game/chat/media/aux/output EQ channel.
func (e *Env) GenerateSonarEQConf(channel string, p EQParams) (string, error) {
	switch channel {
	case "game", "chat", "media", "aux", "output":
	default:
		return "", fmt.Errorf("channel must be 'game', 'chat', 'media', 'aux' or 'output', got %q", channel)
	}
	ownsLink := contains(e.spatialChannels(), channel) || channel == "chat" || channel == "output"
	sinkName := "effect_input.sonar-" + channel + "-eq"
	writesLive := p.OutputPath == ""
	outPath := p.OutputPath
	if writesLive {
		outPath = e.EQConfPath(channel)
	}

	var target, position string
	var channels int
	switch channel {
	case "chat":
		target = p.TargetOverride
		if target == "" && e.deviceAttached() {
			target = e.PhysicalOutChat
		}
		if target == "" {
			target = TargetAlreadyWritten(outPath)
		}
		channels, position = channelChannels[channel], channelPosition[channel]
	case "output":
		target, channels, position = e.ResolveExternalOutput(p.TargetOverride)
		preserved := false
		if target == "" && (p.TargetOverride != "" || e.ExternalOutputSetting != "") {
			if pt := TargetAlreadyWritten(outPath); pt != "" {
				target = pt
				if ch, pos, ok := ConfLayout(outPath); ok {
					channels, position = ch, pos
				}
				preserved = true
				e.log().Info("Output channel's configured sink is absent — keeping it", "target", pt)
			}
		}
		if target != "" && !preserved {
			e.SyncOutputSettingSnapshot()
		}
	default:
		target = p.TargetOverride
		if target == "" {
			target = channelTarget[channel]
		}
		channels, position = channelChannels[channel], channelPosition[channel]
	}

	boost := clampF(p.BoostDB, -12.0, 12.0)

	var active []EqBand
	for _, b := range p.Bands {
		if isActive(b) {
			active = append(active, b)
		}
	}
	macroVals := []float64{p.BassesDB, p.VoixDB, p.AigusDB}
	flat := len(active) == 0 && abs(boost) < 0.01
	for _, v := range macroVals {
		flat = flat && abs(v) < 0.01
	}
	var filters []namedBand
	var rack []EqBand
	nMacros := 0
	if !flat {
		rack = BandSlotRack(active)
		for i, b := range rack {
			filters = append(filters, namedBand{fmt.Sprintf("bq%d", i), b})
		}
		for i, m := range macroOrder {
			mp := macroParams[m]
			filters = append(filters, namedBand{"macro_" + m, EqBand{mp[0], macroVals[i], mp[1], "peakingEQ", true}})
		}
		nMacros = 3
	}

	var text string
	if len(filters) == 0 {
		text = e.BypassConf(sinkName, target, channels, position, channel, ownsLink)
	} else {
		nodeBoost := boost - EQHeadroomDB(active, macroVals)
		if channels != 2 || channel == "output" {
			text = e.activeConf8ch(channel, sinkName, target, position, filters, len(rack), nMacros, nodeBoost, p.SmartVolume, channels, ownsLink)
		} else {
			text = e.activeConf2ch(channel, sinkName, target, position, filters, len(rack), nMacros, nodeBoost, p.SmartVolume, ownsLink)
		}
	}
	if err := WriteConf(outPath, text); err != nil {
		return text, err
	}
	if writesLive {
		e.SaveEQState(channel, p.Bands, p.BassesDB, p.VoixDB, p.AigusDB, boost, p.SmartVolume)
	}
	return text, nil
}

type namedBand struct {
	name string
	band EqBand
}

func abs(f float64) float64 {
	if f < 0 {
		return -f
	}
	if f == 0 {
		return 0
	}
	return f
}

// smartVolumeOn mirrors `smart_volume and smart_volume.get("enabled")`.
func smartVolumeOn(sv any) (*Object, bool) {
	o, _ := sv.(*Object)
	if !Truthy(sv) || o == nil {
		return nil, false
	}
	return o, Truthy(o.Get("enabled", nil))
}

func smartPresetAndLevel(o *Object) (smartPreset, float64) {
	mode, _ := o.Get("loudness", "balanced").(string)
	preset, ok := smartPresets[mode]
	if !ok {
		preset = smartPresets["balanced"]
	}
	level, err := pyFloatOf(o.Get("level", Int("50")))
	if err != nil {
		level = 50
	}
	return preset, level
}

func pauseOnIdle(channel string) string {
	if channel == "output" {
		return ""
	}
	return "        node.pause-on-idle  = false\n"
}

func (e *Env) activeConf8ch(channel, sinkName, target, position string, filters []namedBand,
	nSlots, nMacros int, boost float64, sv any, channels int, ownsLink bool) string {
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
	last := "boost"
	if o, on := smartVolumeOn(sv); on {
		ref := e.ladspa("sc4m_1916.so")
		if ref == "" {
			e.log().Warn("LADSPA plugin sc4m_1916 not found — skipping Smart Volume compressor node")
		} else {
			preset, level := smartPresetAndLevel(o)
			nodes = append(nodes, sc4mNode("compressor", preset, level, ref))
			links = append(links, linkToLadspa(last, "compressor"))
		}
	}
	linksBlock := ""
	if len(links) > 0 {
		linksBlock = "        links = [\n" + strings.Join(links, "\n") + "\n        ]"
	}
	priority := "1000"
	if channel == "output" {
		priority = "1"
	}
	return "# Auto-generated by Arctis Sound Manager — DO NOT EDIT\n" +
		confVersionHeader() + "\n" +
		fmt.Sprintf("# Channel: %s  |  Band slots: %d  |  Macros: %d\n", channel, nSlots, nMacros) +
		"context.modules = [\n  { name = libpipewire-module-filter-chain\n    flags = [ nofail ]\n    args = {\n" +
		`      node.description = "` + e.channelNodeDescription(channel) + `"` + "\n" +
		"      filter.graph = {\n        nodes = [\n" + strings.Join(nodes, "\n") + "\n        ]\n" +
		linksBlock + "\n      }\n" +
		"      capture.props = {\n" +
		`        node.name         = "` + sinkName + `"` + "\n" +
		"        media.class       = " + e.mediaClassFor(channel) + "\n" +
		"        priority.session  = " + priority + "\n" +
		fmt.Sprintf("        audio.channels = %d\n", channels) +
		"        audio.position = [ " + position + " ]\n      }\n" +
		"      playback.props = {\n" +
		`        node.name           = "effect_output.sonar-` + channel + `-eq"` + "\n" +
		targetLines(target) + autoconnectLines(ownsLink) +
		"        node.dont-fallback  = true\n        node.linger         = true\n" +
		pauseOnIdle(channel) +
		fmt.Sprintf("        audio.channels      = %d\n", channels) +
		"        audio.position      = [ " + position + " ]\n      }\n    }\n  }\n]\n"
}

func (e *Env) activeConf2ch(channel, sinkName, target, position string, filters []namedBand,
	nSlots, nMacros int, boost float64, sv any, ownsLink bool) string {
	var nodes, links []string
	for _, f := range filters {
		l := label(f.band)
		nodes = append(nodes, nodeBlock(f.name+"_L", l, f.band.Freq, f.band.Q, f.band.Gain))
		nodes = append(nodes, nodeBlock(f.name+"_R", l, f.band.Freq, f.band.Q, f.band.Gain))
	}
	for i := 0; i < len(filters)-1; i++ {
		links = append(links, link(filters[i].name+"_L", filters[i+1].name+"_L"))
		links = append(links, link(filters[i].name+"_R", filters[i+1].name+"_R"))
	}
	for _, s := range []string{"L", "R"} {
		nodes = append(nodes, "                    { type = builtin  name = boost_"+s+"  label = bq_highshelf\n"+
			"                      control = { Freq = 10.0  Q = 0.7071  Gain = "+pyRepr(boost)+" } }")
	}
	lastF := filters[len(filters)-1].name
	links = append(links, link(lastF+"_L", "boost_L"), link(lastF+"_R", "boost_R"))
	lastL, lastR := "boost_L", "boost_R"
	ladspaOut := false
	if o, on := smartVolumeOn(sv); on {
		ref := e.ladspa("sc4m_1916.so")
		if ref == "" {
			e.log().Warn("LADSPA plugin sc4m_1916 not found — skipping Smart Volume compressor nodes")
		} else {
			preset, level := smartPresetAndLevel(o)
			nodes = append(nodes, sc4mNode("comp_L", preset, level, ref), sc4mNode("comp_R", preset, level, ref))
			links = append(links, linkToLadspa(lastL, "comp_L"), linkToLadspa(lastR, "comp_R"))
			lastL, lastR = "comp_L", "comp_R"
			ladspaOut = true
		}
	}
	outPort := "Out"
	if ladspaOut {
		outPort = "Output"
	}
	first := filters[0].name
	return "# Auto-generated by Arctis Sound Manager — DO NOT EDIT\n" +
		confVersionHeader() + "\n" +
		fmt.Sprintf("# Channel: %s  |  Band slots: %d  |  Macros: %d\n", channel, nSlots, nMacros) +
		"context.modules = [\n  { name = libpipewire-module-filter-chain\n    flags = [ nofail ]\n    args = {\n" +
		`      node.description = "` + e.channelNodeDescription(channel) + `"` + "\n" +
		"      filter.graph = {\n        nodes = [\n" + strings.Join(nodes, "\n") + "\n        ]\n" +
		"        links = [\n" + strings.Join(links, "\n") + "\n        ]\n" +
		`        inputs  = [ "` + first + `_L:In"  "` + first + `_R:In" ]` + "\n" +
		`        outputs = [ "` + lastL + ":" + outPort + `"  "` + lastR + ":" + outPort + `" ]` + "\n      }\n" +
		"      capture.props = {\n" +
		`        node.name         = "` + sinkName + `"` + "\n" +
		"        media.class       = " + e.mediaClassFor(channel) + "\n" +
		"        priority.session  = 1000\n        audio.channels = 2\n" +
		"        audio.position = [ " + position + " ]\n      }\n" +
		"      playback.props = {\n" +
		`        node.name           = "effect_output.sonar-` + channel + `-eq"` + "\n" +
		targetLines(target) + autoconnectLines(ownsLink) +
		"        node.dont-fallback  = true\n        node.linger         = true\n" +
		pauseOnIdle(channel) +
		"        audio.channels      = 2\n" +
		"        audio.position      = [ " + position + " ]\n      }\n    }\n  }\n]\n"
}
