// Package loopback ports loopback_manager.py: the pw-loopback processes that
// implement the Arctis virtual sinks (Game / Chat / Media / Aux), the orphan
// sweep that keeps a crashed daemon's survivors from doubling them, and the
// spec/decision logic of core_loopbacks.py (see core.go).
package loopback

import "fmt"

// Spec is LoopbackSpec: everything needed to run one pw-loopback sink.
type Spec struct {
	Channel      string `json:"channel"`       // registry key: game, chat, media, aux
	CaptureName  string `json:"capture_name"`  // node.name apps see (Audio/Sink)
	PlaybackName string `json:"playback_name"` // hidden output node
	Target       string `json:"target"`        // target.object / node.target
	Description  string `json:"description"`   // node.description
	Surround     bool   `json:"surround"`      // 7.1 instead of stereo
}

// SinkDef is one row of DEFAULT_SINKS.
type SinkDef struct {
	Channel, CaptureName, PlaybackName, SonarTarget, Description string
}

// DefaultSinks mirrors DEFAULT_SINKS (aux last on purpose, #209).
var DefaultSinks = []SinkDef{
	{"game", "Arctis_Game", "Arctis_Game_sink_out", "effect_input.sonar-game-eq", "Game"},
	{"chat", "Arctis_Chat", "Arctis_Chat_sink_out", "effect_input.sonar-chat-eq", "Chat"},
	{"media", "Arctis_Media", "Arctis_Media_sink_out", "effect_input.sonar-media-eq", "Media"},
	{"aux", "Arctis_Aux", "Arctis_Aux_sink_out", "effect_input.sonar-aux-eq", "Aux"},
}

// OptionalChannels is OPTIONAL_CHANNELS.
var OptionalChannels = []string{"aux"}

// IsOptional reports whether channel is in OptionalChannels.
func IsOptional(channel string) bool {
	for _, c := range OptionalChannels {
		if c == channel {
			return true
		}
	}
	return false
}

// MakeSpecs is make_specs: Sonar mode targets each channel's EQ input; simple
// mode targets the physical outputs (chat → physicalChat, the rest →
// physicalGame). Aux only exists when asked for. Surround only into an 8ch EQ
// (Sonar mode, not Chat).
func MakeSpecs(sonar bool, physicalGame, physicalChat, deviceName string, aux bool) []Spec {
	var specs []Spec
	for _, s := range DefaultSinks {
		if IsOptional(s.Channel) && !aux {
			continue
		}
		var target string
		switch {
		case sonar:
			target = s.SonarTarget
		case s.Channel == "chat":
			target = physicalChat
		default:
			target = physicalGame
		}
		specs = append(specs, Spec{
			Channel:      s.Channel,
			CaptureName:  s.CaptureName,
			PlaybackName: s.PlaybackName,
			Target:       target,
			Description:  deviceName + " " + s.Description,
			Surround:     sonar && s.Channel != "chat",
		})
	}
	return specs
}

// BuildArgv is _build_pw_loopback_argv with the executable passed in.
func BuildArgv(exe string, s Spec) []string {
	channels, position := 2, "[FL FR]"
	if s.Surround {
		channels, position = 8, "[FL FR FC LFE RL RR SL SR]"
	}
	capture := fmt.Sprintf("node.name=%s node.description=\"%s\" media.class=Audio/Sink"+
		" audio.channels=%d audio.position=%s",
		s.CaptureName, s.Description, channels, position)
	playback := fmt.Sprintf("node.name=%s node.description=\"%s\" audio.channels=%d"+
		" audio.position=%s stream.dont-remix=false target.object=\"%s\" node.target=\"%s\""+
		" state.restore-target=false node.dont-fallback=true node.autoconnect=false"+
		" node.linger=true latency.msec=50",
		s.PlaybackName, s.Description, channels, position, s.Target, s.Target)
	return []string{exe, "--capture-props=" + capture, "--playback-props=" + playback}
}
