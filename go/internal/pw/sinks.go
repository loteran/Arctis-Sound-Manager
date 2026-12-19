package pw

import (
	"regexp"
	"strings"
)

// SteelSeriesVendorID is the device.vendor.id string of SteelSeries devices.
const SteelSeriesVendorID = "0x1038"

var genericAppNames = map[string]bool{
	"WEBRTC VoiceEngine": true, "AudioStream": true, "Playback": true, "audio stream": true,
	"Chromium": true, "cras": true, "libcanberra": true, "speech-dispatcher": true,
}

// AppOverrideKey is app_override_key: "name|binary" for generic engine
// names (#108), else name.
func AppOverrideKey(name, binary string) string {
	if genericAppNames[name] && binary != "" {
		return name + "|" + binary
	}
	return name
}

var nickSuffix = regexp.MustCompile(` #\d+$`)

// UnstableNicks is unstable_nicks: nicks whose base several sinks share.
func UnstableNicks(sinks []Sink) map[string]bool {
	groups := map[string]int{}
	var nicks []string
	for _, s := range sinks {
		if nick := s.Props["node.nick"]; nick != "" {
			nicks = append(nicks, nick)
			groups[nickSuffix.ReplaceAllString(nick, "")]++
		}
	}
	out := map[string]bool{}
	for _, n := range nicks {
		if groups[nickSuffix.ReplaceAllString(n, "")] > 1 {
			out[n] = true
		}
	}
	return out
}

// SinkIdentity is sink_identity: the id a setting stores for s.
func SinkIdentity(s Sink, unstable map[string]bool) string {
	nodeName := s.Props["node.name"]
	if nodeName == "" {
		nodeName = s.Name
	}
	nick := s.Props["node.nick"]
	if (nick == "" || unstable[nick]) && nodeName != "" {
		return nodeName
	}
	if nick != "" {
		return nick
	}
	return nodeName
}

// MigrateUnstableSinkIDs is migrate_unstable_sink_ids. values maps a
// setting to its saved value ("" for None).
func MigrateUnstableSinkIDs(values map[string]string, sinks []Sink) map[string]string {
	unstable := UnstableNicks(sinks)
	out := map[string]string{}
	for key, value := range values {
		if value == "" || !unstable[value] {
			continue
		}
		var owners []Sink
		for _, s := range sinks {
			if s.Props["node.nick"] == value {
				owners = append(owners, s)
			}
		}
		if len(owners) != 1 {
			continue
		}
		nodeName := owners[0].Props["node.name"]
		if nodeName == "" {
			nodeName = owners[0].Name
		}
		if nodeName != "" {
			out[key] = nodeName
		}
	}
	return out
}

func firstNonEmpty(ss ...string) string {
	for _, s := range ss {
		if s != "" {
			return s
		}
	}
	return ""
}

// SinkLabel is sink_label: what a picker shows for s.
func SinkLabel(s Sink, unstable map[string]bool) string {
	nick := s.Props["node.nick"]
	if unstable[nick] {
		return firstNonEmpty(s.Props["node.description"], s.Description, nick)
	}
	return firstNonEmpty(s.Props["node.description"], nick, s.Description, s.Props["node.name"], s.Name)
}

// IsExternalOutputSink is is_external_output_sink.
func IsExternalOutputSink(s Sink, allowHeadset bool) bool {
	if !strings.HasPrefix(s.Name, "alsa_output") && !strings.HasPrefix(s.Name, "bluez_output") {
		return false
	}
	if allowHeadset {
		return true
	}
	if strings.Contains(s.Name, "SteelSeries") {
		return false
	}
	return s.Props["device.vendor.id"] != SteelSeriesVendorID
}

var profileWords = regexp.MustCompile(`(stereo|mono|surround-?\d*|multichannel)`)

// ProfileFamily is profile_family: the profile with its layout blanked.
func ProfileFamily(profile string) string { return profileWords.ReplaceAllString(profile, "*") }

// DeviceIdentity is device_identity: (card, connector family) of an
// ALSA/Bluetooth sink name; ok false for anything else.
func DeviceIdentity(nodeName string) ([2]string, bool) {
	if !strings.HasPrefix(nodeName, "alsa_output.") && !strings.HasPrefix(nodeName, "bluez_output.") {
		return [2]string{}, false
	}
	i := strings.LastIndex(nodeName, ".")
	card, suffix := nodeName[:i], nodeName[i+1:]
	if card == "" || suffix == "" {
		return [2]string{}, false
	}
	return [2]string{card, ProfileFamily(suffix)}, true
}

// ResolveDeviceName is resolve_device_name over (node.name, node.nick)
// candidates; "" when absent or ambiguous.
func ResolveDeviceName(target string, candidates [][2]string) string {
	var cands [][2]string
	for _, c := range candidates {
		if c[0] != "" {
			cands = append(cands, c)
		}
	}
	if target == "" {
		return ""
	}
	for _, c := range cands {
		if c[0] == target {
			return target
		}
	}
	var byNick []string
	for _, c := range cands {
		if c[1] != "" && c[1] == target {
			byNick = append(byNick, c[0])
		}
	}
	if len(byNick) == 1 {
		return byNick[0]
	}
	if ident, ok := DeviceIdentity(target); ok {
		var same []string
		for _, c := range cands {
			if id2, ok := DeviceIdentity(c[0]); ok && id2 == ident {
				same = append(same, c[0])
			}
		}
		if len(same) == 1 {
			return same[0]
		}
	}
	return ""
}

// SinkCandidates is sink_candidates: (name, nick) of pulse sinks.
func SinkCandidates(sinks []Sink) [][2]string {
	out := make([][2]string, 0, len(sinks))
	for _, s := range sinks {
		out = append(out, [2]string{s.Name, s.Props["node.nick"]})
	}
	return out
}

// IsAsmSink is _is_asm_sink.
func IsAsmSink(name string) bool {
	if name == "" {
		return false
	}
	return strings.HasPrefix(name, "Arctis_") || strings.Contains(name, "SteelSeries") || strings.Contains(name, "Arctis")
}
