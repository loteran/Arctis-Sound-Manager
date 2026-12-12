package pw

import (
	"math"
	"strings"
)

// Port of pactl.py's PulseAudioManager on top of `pactl`.

// Sink selection modes of GetArctisSinks.
const (
	OnlyPhysical = 1
	OnlyVirtual  = 2
	AllSinks     = 3
)

// SteelSeriesVendor is STEELSERIES_VENDOR_ID as a number.
const SteelSeriesVendor = 0x1038

// MixStreamNames is MIX_STREAM_NAMES, in its iteration order.
var MixStreamNames = [][2]string{
	{"game", "Arctis_Game_sink_out"},
	{"chat", "Arctis_Chat_sink_out"},
	{"media", "Arctis_Media_sink_out"},
	{"aux", "Arctis_Aux_sink_out"},
}

// MixToVolume is mix_to_volume: Sonar's x/(2-x) gain as a cubic volume.
func MixToVolume(pct int) float64 {
	x := float64(max(0, min(100, pct))) / 100
	return math.Pow(x/(2-x), 1.0/3)
}

// VolumeToMix is volume_to_mix, the inverse of MixToVolume.
func VolumeToMix(volume float64) int {
	g := math.Pow(math.Max(0, math.Min(1, volume)), 3)
	return int(pyRound(200 * g / (1 + g)))
}

func mixStreams(inputs []SinkInput) map[string][]SinkInput {
	streams := map[string][]SinkInput{}
	byName := map[string]string{}
	for _, cn := range MixStreamNames {
		streams[cn[0]] = nil
		byName[cn[1]] = cn[0]
	}
	for _, si := range inputs {
		if ch, ok := byName[si.Props["node.name"]]; ok {
			streams[ch] = append(streams[ch], si)
		}
	}
	return streams
}

// MixStreamLevels is mix_stream_levels: ChatMix level per channel, nil
// where the channel's loopback is not running.
func MixStreamLevels(inputs []SinkInput) map[string]*int {
	out := map[string]*int{}
	for ch, sis := range mixStreams(inputs) {
		if len(sis) > 0 {
			v := VolumeToMix(VolumeFlat(sis[0].Volume))
			out[ch] = &v
		} else {
			out[ch] = nil
		}
	}
	return out
}

// ApplyMixToStreams is apply_mix_to_streams.
func (t *Tools) ApplyMixToStreams(channelsPct, chatPct int, channels []string) error {
	levels := map[string]int{"chat": chatPct}
	for _, ch := range []string{"game", "media", "aux"} {
		levels[ch] = 100
		for _, c := range channels {
			if c == ch {
				levels[ch] = channelsPct
			}
		}
	}
	inputs, err := t.PulseSinkInputs()
	if err != nil {
		return err
	}
	streams := mixStreams(inputs)
	for _, cn := range MixStreamNames {
		pct := max(0, min(100, levels[cn[0]]))
		for _, si := range streams[cn[0]] {
			if VolumeToMix(VolumeFlat(si.Volume)) != pct {
				_ = t.SetSinkInputVolumeAll(si, MixToVolume(pct))
			}
		}
	}
	return nil
}

// SetMix is PulseAudioManager.set_mix; channels is the ChatMix channel
// setting (GeneralSettings.chatmix_channels_or_default()). The error is a
// failed sink-input read, which the Python lets propagate.
func (t *Tools) SetMix(mediaMix, chatMix int, channels []string) error {
	mediaMix = min(mediaMix, 100)
	chatMix = min(chatMix, 100)
	return t.ApplyMixToStreams(mediaMix, chatMix, channels)
}

// PidMatches is _pid_matches; productIDs nil means "any".
func PidMatches(attr string, productIDs []int64) bool {
	if productIDs == nil {
		return true
	}
	if attr == "" {
		return false
	}
	n, ok := pyParseInt(attr, 16)
	if !ok {
		return false
	}
	for _, p := range productIDs {
		if p == n {
			return true
		}
	}
	return false
}

func vendorMatches(s Sink, vendor int64) bool {
	n, ok := pyParseInt(s.Props["device.vendor.id"], 16)
	return ok && n == vendor
}

// SinkListWrapper is sink_list_wrapper: up to 15 attempts, 1 s apart.
func (t *Tools) SinkListWrapper() []Sink {
	t.init()
	for attempt := 0; attempt < 15; attempt++ {
		s, err := t.PulseSinks()
		if err == nil {
			return s
		}
		t.Clock.Sleep(1)
	}
	return []Sink{}
}

// ClassifyArctisSinks is the pure part of get_arctis_sinks_classified.
func ClassifyArctisSinks(all []Sink, vendor int64, productIDs []int64) (game, chat *Sink) {
	var sinks []Sink
	for _, s := range all {
		if vendorMatches(s, vendor) && PidMatches(s.Props["device.product.id"], productIDs) {
			sinks = append(sinks, s)
		}
	}
	if len(sinks) == 0 {
		return nil, nil
	}
	find := func(suffix string, channels int) *Sink {
		for i := range sinks {
			if strings.HasSuffix(sinks[i].Props["node.name"], suffix) {
				return &sinks[i]
			}
		}
		for i := range sinks {
			if sinks[i].ChannelCount == channels {
				return &sinks[i]
			}
		}
		return nil
	}
	game = find("pro-output-1", 2)
	chat = find("pro-output-0", 1)
	if game == nil && len(sinks) >= 2 {
		game = &sinks[1]
	}
	if chat == nil {
		chat = &sinks[0]
	}
	if game == nil {
		game = chat
	}
	return game, chat
}

// GetArctisSinksClassified is get_arctis_sinks_classified: (game, chat).
func (t *Tools) GetArctisSinksClassified(vendor int64, productIDs []int64) (game, chat *Sink) {
	return ClassifyArctisSinks(t.SinkListWrapper(), vendor, productIDs)
}

// FilterArctisSinks is the pure part of get_arctis_sinks.
func FilterArctisSinks(sinks []Sink, mode int, vendor int64, productIDs []int64) []Sink {
	var physical, virtual []Sink
	for _, s := range sinks {
		if vendorMatches(s, vendor) && PidMatches(s.Props["device.product.id"], productIDs) {
			physical = append(physical, s)
		}
	}
	for _, s := range sinks {
		if n := s.Props["node.name"]; n == "Arctis_Game" || n == "Arctis_Chat" {
			virtual = append(virtual, s)
		}
	}
	switch mode {
	case OnlyPhysical:
		return physical
	case OnlyVirtual:
		return virtual
	}
	return append(physical, virtual...)
}

// GetArctisSinks is get_arctis_sinks.
func (t *Tools) GetArctisSinks(mode int, vendor int64, productIDs []int64) []Sink {
	return FilterArctisSinks(t.SinkListWrapper(), mode, vendor, productIDs)
}

var asmSinkFragments = []string{
	"Arctis_Game", "Arctis_Chat", "Arctis_Media",
	"effect_input.sonar-game-eq", "effect_input.sonar-chat-eq",
	"effect_input.sonar-media-eq", "effect_input.sonar-output-eq",
	"effect_input.virtual-surround-7.1-hesuvi",
}

// StreamIsWhereTheUserPutIt is _stream_is_where_the_user_put_it. bad is
// true where Python raises (a pin that is not a string): the caller then
// stops migrating, as redirect_audio's except does.
func StreamIsWhereTheUserPutIt(si SinkInput, currentName string, overrides Overrides) (put, bad bool) {
	if overrides.Len() == 0 {
		return false, false
	}
	app := si.Props["application.name"]
	pinned := overrides.M[AppOverrideKey(app, si.Props["application.process.binary"])]
	if !pyTruthy(pinned) {
		pinned = overrides.M[app]
	}
	if !pyTruthy(pinned) {
		return false, false
	}
	s, ok := pinned.(string)
	if !ok {
		return false, true
	}
	return strings.Contains(currentName, s), false
}

// RedirectAudio is redirect_audio: make output the default sink (pulse and
// pw-metadata) and migrate streams off ASM's sinks onto it.
func (t *Tools) RedirectAudio(output string) {
	t.init()
	var sinks []Sink
	var sink *Sink
	const attempts = 5
	for attempt := 1; attempt <= attempts; attempt++ {
		sinks = t.SinkListWrapper()
		for i := range sinks {
			if sinks[i].Props["node.nick"] == output || sinks[i].Props["node.name"] == output {
				sink = &sinks[i]
				break
			}
		}
		if sink != nil {
			break
		}
		if attempt < attempts {
			t.Clock.Sleep(0.4)
		}
	}
	if sink == nil {
		t.log().Warn("redirect_audio: sink not found", "sink", output)
		return
	}
	_ = t.SetDefaultSink(sink.Name)
	target := firstNonEmpty(sink.Props["node.name"], sink.Name)
	if target != "" && t.Run.LookPath("pw-metadata") {
		payload := `{"name": ` + pyJSONString(target) + `}`
		for _, key := range []string{"default.configured.audio.sink", "default.audio.sink"} {
			_, _ = t.run(3, nil, "pw-metadata", "0", key, payload)
		}
	}
	overrides := t.LoadOverrides()
	byIndex := map[int64]*Sink{}
	for i := range sinks {
		byIndex[sinks[i].Index] = &sinks[i]
	}
	inputs, err := t.PulseSinkInputs()
	if err != nil {
		return
	}
	for _, si := range inputs {
		cur := byIndex[si.Sink]
		if cur == nil || cur.Index == sink.Index {
			continue
		}
		curName := firstNonEmpty(cur.Props["node.name"], cur.Name)
		put, bad := StreamIsWhereTheUserPutIt(si, curName, overrides)
		if bad {
			return
		}
		if put {
			continue
		}
		for _, f := range asmSinkFragments {
			if strings.Contains(curName, f) {
				_ = t.MoveSinkInput(si.Index, sink.Index)
				break
			}
		}
	}
}

// GetDefaultDevice is get_default_device: the sink whose node.name is the
// server's default sink.
func (t *Tools) GetDefaultDevice() *Sink {
	info, err := t.PulseServerInfo()
	if err != nil || info.DefaultSinkName == nil {
		return nil
	}
	for _, s := range t.SinkListWrapper() {
		if s.Props["node.name"] == *info.DefaultSinkName {
			s := s
			return &s
		}
	}
	return nil
}

// PhysicalSources is the pure part of get_physical_source.
func PhysicalSources(sources []Sink, vendor int64, productIDs []int64) *Sink {
	for _, s := range sources {
		if vendorMatches(s, vendor) && PidMatches(s.Props["device.product.id"], productIDs) &&
			s.Props["device.class"] != "monitor" {
			s := s
			return &s
		}
	}
	return nil
}

// GetPhysicalSource is get_physical_source: the device's first microphone.
func (t *Tools) GetPhysicalSource(vendor int64, productIDs []int64) *Sink {
	t.init()
	var sources []Sink
	for attempts := 15; attempts > 0; {
		s, err := t.PulseSources()
		if err == nil {
			sources = s
			break
		}
		attempts--
		t.Clock.Sleep(1)
	}
	return PhysicalSources(sources, vendor, productIDs)
}

// HasSource is has_source.
func (t *Tools) HasSource(nodeName string) bool {
	sources, err := t.PulseSources()
	if err != nil {
		return false
	}
	for _, s := range sources {
		if s.Props["node.name"] == nodeName {
			return true
		}
	}
	return false
}

// SetSinkVolumeByNode is set_sink_volume_by_node.
func (t *Tools) SetSinkVolumeByNode(nodeName string, pct int) bool {
	pct = max(0, min(100, pct))
	for _, s := range t.SinkListWrapper() {
		if s.Props["node.name"] == nodeName {
			return t.SetSinkVolumeAll(s, float64(pct)/100) == nil
		}
	}
	return false
}

// SourceOption is one (node.name, label) of MicroSourceOptions.
type SourceOption struct {
	ID   string `json:"id"`
	Name string `json:"name"`
}

// MicroSourceOptions is micro_source_options: real inputs that can feed
// the Sonar Micro EQ.
func MicroSourceOptions(sources []Sink) []SourceOption {
	out := []SourceOption{}
	seen := map[string]bool{}
	for _, s := range sources {
		n := s.Props["node.name"]
		if n == "" || strings.HasSuffix(n, ".monitor") ||
			s.Props["media.class"] == "Audio/Source/Virtual" ||
			s.Props["device.class"] == "monitor" ||
			strings.HasPrefix(n, "effect_") || strings.Contains(n, "sonar-") {
			continue
		}
		name := firstNonEmpty(s.Props["node.description"], s.Description, n)
		if !seen[n] {
			seen[n] = true
			out = append(out, SourceOption{n, name})
		}
	}
	return out
}
