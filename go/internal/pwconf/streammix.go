package pwconf

import (
	"fmt"
	"math"
	"math/big"
	"os"
	"strings"
)

const (
	StreamMixConfName   = "sonar-stream-mix.conf"
	StreamMixInputNode  = "effect_input.sonar-stream-mix"
	StreamMixOutputNode = "effect_output.sonar-stream-mix"
	streamMixInputs     = 27
)

// StreamChannels is stream_mix.STREAM_CHANNELS (mixer slot order).
var StreamChannels = []string{"game", "chat", "media", "aux", "mic"}

var streamMixLayout = []struct {
	channel string
	base    int
	pos     []string
}{
	{"game", 0, HesuviChannels}, {"chat", 8, []string{"FL", "FR"}}, {"media", 10, HesuviChannels},
	{"aux", 18, HesuviChannels}, {"mic", 26, []string{"MONO"}},
}

// StreamChannelState is one channel of stream_mix.json.
type StreamChannelState struct {
	Volume int
	Muted  bool
}

// clampVolume is stream_mix._clamp_volume.
func clampVolume(v any) int {
	switch x := v.(type) {
	case Int:
		n, _ := parseIntSat(string(x))
		return clampI(n, 0, 100)
	case float64:
		if math.IsNaN(x) || math.IsInf(x, 0) {
			return 100 // Python raises here
		}
		return clampI(int(math.RoundToEven(x)), 0, 100)
	case int:
		return clampI(x, 0, 100)
	}
	return 100
}

// LoadStreamMix is stream_mix.load_stream_mix.
func (e *Env) LoadStreamMix() map[string]StreamChannelState {
	st := map[string]StreamChannelState{}
	for _, ch := range StreamChannels {
		st[ch] = StreamChannelState{100, false}
	}
	raw, ok := loadJSONObject(e.streamMixStatePath())
	if !ok {
		return st
	}
	for _, ch := range StreamChannels {
		entry, ok := raw.Get(ch, nil).(*Object)
		if !ok {
			continue
		}
		muted, _ := entry.Get("muted", false).(bool)
		st[ch] = StreamChannelState{clampVolume(entry.Get("volume", Int("100"))), muted}
	}
	return st
}

// SaveStreamMixChannel is stream_mix.save_stream_mix_channel (nil = keep).
func (e *Env) SaveStreamMixChannel(channel string, volume *int, muted *bool) {
	if !contains(StreamChannels, channel) {
		e.log().Warn("save_stream_mix_channel: unknown channel", "channel", channel)
		return
	}
	st := e.LoadStreamMix()
	c := st[channel]
	if volume != nil {
		c.Volume = clampI(*volume, 0, 100)
	}
	if muted != nil {
		c.Muted = *muted
	}
	st[channel] = c
	o := NewObject()
	for _, ch := range StreamChannels {
		o.Set(ch, NewObject().Set("volume", st[ch].Volume).Set("muted", st[ch].Muted))
	}
	if err := writeAtomic(e.streamMixStatePath(), JSONDumpsIndent2(o), true); err != nil {
		e.log().Warn("could not save the stream mix state", "err", err)
	}
}

// StreamGain is stream_mix.stream_gain: cubic 0-100 → linear gain.
func StreamGain(volume int, muted bool) float64 {
	if muted {
		return 0.0
	}
	x := float64(clampI(volume, 0, 100)) / 100.0
	// Correctly rounded x**3 (what libm's pow returns for these inputs).
	b := new(big.Float).SetPrec(256).SetFloat64(x)
	b.Mul(b, new(big.Float).SetPrec(256).SetFloat64(x))
	b.Mul(b, new(big.Float).SetPrec(256).SetFloat64(x))
	f, _ := b.Float64()
	return f
}

// StreamMixControls is stream_mix.stream_mix_controls for *st*.
func StreamMixControls(st map[string]StreamChannelState) map[string]float64 {
	out := map[string]float64{}
	for i, ch := range StreamChannels {
		c, ok := st[ch]
		if !ok {
			c = StreamChannelState{100, false}
		}
		g := StreamGain(c.Volume, c.Muted)
		out[fmt.Sprintf("mixL:Gain %d", i+1)] = g
		out[fmt.Sprintf("mixR:Gain %d", i+1)] = g
	}
	return out
}

// GenerateStreamMixConf is generate_stream_mix_conf (outputPath "" = live).
func (e *Env) GenerateStreamMixConf(outputPath string) (string, error) {
	if outputPath == "" {
		outputPath = e.StreamMixConfPath()
	}
	st := e.LoadStreamMix()
	const I = "          "
	var nodes, links []string
	cp := func(n string) { nodes = append(nodes, I+"{ type = builtin  label = copy  name = "+n+" }") }
	for _, cpx := range [][2]string{{"game", "g"}, {"media", "m"}, {"aux", "a"}} {
		prefix := cpx[1]
		for _, pos := range HesuviChannels {
			cp(prefix + pos)
		}
		for _, sd := range downmixGains {
			var g []string
			for i, s := range sd.srcs {
				g = append(g, fmt.Sprintf(`"Gain %d" = %s`, i+1, pyRepr(s.g)))
			}
			nodes = append(nodes, I+"{ type = builtin  label = mixer  name = "+prefix+"mix"+sd.side+"  control = { "+strings.Join(g, "  ")+" } }")
			for i, s := range sd.srcs {
				links = append(links, fmt.Sprintf(`%s{ output = "%s%s:Out"  input = "%smix%s:In %d" }`, I, prefix, s.ch, prefix, sd.side, i+1))
			}
		}
	}
	cp("chatL")
	cp("chatR")
	cp("mic")
	for _, side := range []string{"L", "R"} {
		var g []string
		for i, ch := range StreamChannels {
			g = append(g, fmt.Sprintf(`"Gain %d" = %s`, i+1, pyFixed(StreamGain(st[ch].Volume, st[ch].Muted), 6)))
		}
		nodes = append(nodes, I+"{ type = builtin  label = mixer  name = mix"+side+"  control = { "+strings.Join(g, "  ")+" } }")
		feeds := map[string]string{"game": "gmix" + side, "chat": "chat" + side, "media": "mmix" + side, "aux": "amix" + side, "mic": "mic"}
		for i, ch := range StreamChannels {
			links = append(links, fmt.Sprintf(`%s{ output = "%s:Out"  input = "mix%s:In %d" }`, I, feeds[ch], side, i+1))
		}
	}
	bySource := map[string][]string{"chat": {`"chatL:In"`, `"chatR:In"`}, "mic": {`"mic:In"`}}
	for _, cpx := range [][2]string{{"game", "g"}, {"media", "m"}, {"aux", "a"}} {
		for _, p := range HesuviChannels {
			bySource[cpx[0]] = append(bySource[cpx[0]], `"`+cpx[1]+p+`:In"`)
		}
	}
	var inputs []string
	for _, l := range streamMixLayout {
		inputs = append(inputs, bySource[l.channel]...)
	}
	device := ""
	if e.deviceAttached() {
		device = e.channelLabel()
	}
	desc := "Arctis Stream Mix"
	if device != "" {
		desc = device + " Stream Mix"
	}
	var positions []string
	for n := range streamMixInputs {
		positions = append(positions, fmt.Sprintf("AUX%d", n))
	}
	text := "# Auto-generated by Arctis Sound Manager — DO NOT EDIT\n" +
		confVersionHeader() + "\n" +
		"# Streamer mode mix: Game, Chat, Media, Aux, Mic -> stereo Audio/Source\n" +
		"context.modules = [\n  { name = libpipewire-module-filter-chain\n    flags = [ nofail ]\n    args = {\n" +
		"      node.description = \"" + desc + "\"\n" +
		"      media.name       = \"" + desc + "\"\n" +
		"      filter.graph = {\n        nodes = [\n" + strings.Join(nodes, "\n") + "\n        ]\n" +
		"        links = [\n" + strings.Join(links, "\n") + "\n        ]\n" +
		"        inputs  = [ " + strings.Join(inputs, " ") + " ]\n" +
		"        outputs = [ \"mixL:Out\" \"mixR:Out\" ]\n      }\n" +
		"      capture.props = {\n" +
		"        node.name          = \"" + StreamMixInputNode + "\"\n" +
		"        media.class        = Audio/Sink/Internal\n" +
		"        node.autoconnect   = false\n        node.pause-on-idle = false\n        node.linger        = true\n" +
		fmt.Sprintf("        audio.channels     = %d\n", streamMixInputs) +
		"        audio.position     = [ " + strings.Join(positions, " ") + " ]\n      }\n" +
		"      playback.props = {\n" +
		"        node.name          = \"" + StreamMixOutputNode + "\"\n" +
		"        node.description   = \"" + desc + "\"\n" +
		"        media.class        = Audio/Source\n" +
		"        node.autoconnect   = false\n        node.pause-on-idle = false\n        node.linger        = true\n" +
		"        audio.channels     = 2\n        audio.position     = [ FL FR ]\n      }\n    }\n  }\n]\n"
	if err := WriteConf(outputPath, text); err != nil {
		return text, err
	}
	return text, nil
}

// SyncStreamMixConf is sync_stream_mix_conf: make the conf's presence match
// streamer mode (enabled nil = Env.StreamerMode). True when it created or
// removed the file (the caller owes filter-chain one restart).
func (e *Env) SyncStreamMixConf(enabled *bool) bool {
	on := e.StreamerMode
	if enabled != nil {
		on = *enabled
	}
	if e.safeModeActive() {
		return false
	}
	path := e.StreamMixConfPath()
	if on && !exists(path) {
		if _, err := e.GenerateStreamMixConf(""); err != nil {
			e.log().Warn("sync_stream_mix_conf", "err", err)
			return false
		}
		return true
	}
	if !on && exists(path) {
		if err := os.Remove(path); err != nil {
			e.log().Warn("sync_stream_mix_conf", "err", err)
			return false
		}
		return true
	}
	return false
}
