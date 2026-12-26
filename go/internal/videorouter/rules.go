// Package videorouter is the port of scripts/video_router.py, the asm-router
// user service: enforce routing_overrides.json, learn manual moves, auto-route
// new apps onto the Arctis channels, steer recorders onto channel monitors,
// and keep the headset card on a working profile.
package videorouter

import (
	"bytes"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
	"unicode/utf8"

	"github.com/loteran/arctis-sound-manager/go/internal/pw"
	"github.com/loteran/arctis-sound-manager/go/internal/pwconf"
	"github.com/loteran/arctis-sound-manager/go/internal/pyfmt"
)

// Timings (seconds), as in the Python.
const (
	EventTimeout   = 5.0  // EVENT_TIMEOUT
	EventDebounce  = 0.15 // EVENT_DEBOUNCE
	NativeInterval = 5.0  // NATIVE_INTERVAL
	FlapWindow     = 30.0 // _FLAP_WINDOW
	FlapThreshold  = 3    // _FLAP_THRESHOLD
	StabilityDelay = 2.0  // _STABILITY_DELAY
)

// ExeName is the name singleton.acquire looks for (the console script).
const ExeName = "asm-router"

// ClientName is the pulsectl client name.
const ClientName = "arctis-video-router"

// ArctisVirtualSinks is ARCTIS_VIRTUAL_SINKS (fragments, tested with `in`).
var ArctisVirtualSinks = []string{"Arctis_Game", "Arctis_Chat", "Arctis_Media", "effect_input.sonar"}

// ChannelSinks is _CHANNEL_SINKS.
var ChannelSinks = map[string]string{"game": "Arctis_Game", "chat": "Arctis_Chat", "media": "Arctis_Media"}

var channelSinkValues = map[string]bool{"Arctis_Game": true, "Arctis_Chat": true, "Arctis_Media": true}

// InternalSinkRemap is _INTERNAL_SINK_REMAP.
var InternalSinkRemap = map[string]string{
	"effect_input.sonar-game-eq":                     "Arctis_Game",
	"effect_input.sonar-chat-eq":                     "Arctis_Chat",
	"effect_input.sonar-media-eq":                    "Arctis_Media",
	"effect_input.virtual-surround-7.1-hesuvi":       "Arctis_Game",
	"effect_input.virtual-surround-7.1-hesuvi-media": "Arctis_Media",
}

var internalSinksNotSaveable = map[string]bool{
	"effect_input.sonar-output-eq": true,
	"effect_input.sonar-micro-eq":  true,
}

var gameBinaries = map[string]bool{"wine64-preloader": true, "wine-preloader": true, "wine": true,
	"wine64": true, "proton": true, "gamescope": true, "reaper": true}

var browserApps = map[string]bool{"Firefox": true, "Chromium": true, "Google Chrome": true, "Brave": true,
	"Vivaldi": true, "Opera": true, "Microsoft Edge": true, "Zen Browser": true, "LibreWolf": true,
	"Waterfox": true, "Tor Browser": true, "Floorp": true, "Mullvad Browser": true, "Thorium": true,
	"Chrome": true, "Ungoogled Chromium": true}

var chatApps = map[string]bool{"WEBRTC VoiceEngine": true, "Discord": true, "TeamSpeak": true,
	"Mumble": true, "Element": true, "Signal": true}

var gameRecorders = map[string]bool{"steam": true, "gpu-screen-recorder": true}

var asmEffectPrefixes = []string{"effect_input.sonar-", "effect_input.virtual-surround-"}

const monitorSuffix = ".monitor"

func containsAny(s string, frags []string) bool {
	for _, f := range frags {
		if strings.Contains(s, f) {
			return true
		}
	}
	return false
}

// IsPhysicalArctis is _is_physical_arctis.
func IsPhysicalArctis(name string) bool {
	return strings.Contains(name, "SteelSeries_Arctis") && !strings.HasPrefix(name, "Arctis_")
}

// IsAsmChannel is _is_asm_channel: one of ASM's channels, not the hardware.
func IsAsmChannel(name string) bool {
	if name == "" || IsPhysicalArctis(name) {
		return false
	}
	return containsAny(name, ArctisVirtualSinks) || strings.HasPrefix(name, "effect_input.")
}

// OverrideTarget is _override_target: the value saved for a manual move
// onto name; ok is false for "do not record".
func OverrideTarget(name string) (string, bool) {
	if internalSinksNotSaveable[name] {
		return "", false
	}
	if r, ok := InternalSinkRemap[name]; ok {
		return r, true
	}
	return name, true
}

// pyStr is str(v) for a decoded JSON or pw-dump value.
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
	case float64:
		return pyfmt.Float(x)
	case pwconf.Int:
		s := strings.TrimLeft(string(x), "-0")
		if s == "" {
			return "0"
		}
		return string(x)
	case []any:
		parts := make([]string, len(x))
		for i, e := range x {
			if s, ok := e.(string); ok {
				parts[i] = pyfmt.ReprString(s)
			} else {
				parts[i] = pyStr(e)
			}
		}
		return "[" + strings.Join(parts, ", ") + "]"
	case *pwconf.Object:
		if x.Len() == 0 {
			return "{}"
		}
		return fmt.Sprint(x.M)
	}
	return fmt.Sprint(v)
}

func truthy(v any) bool {
	switch x := v.(type) {
	case pwconf.Int, *pwconf.Object:
		return pwconf.Truthy(x)
	}
	return pyfmt.Truthy(v)
}

func unhashable(v any) bool {
	switch v.(type) {
	case []any, map[string]any, *pwconf.Object:
		return true
	}
	return false
}

func strMap(m map[string]string) map[string]any {
	out := make(map[string]any, len(m))
	for k, v := range m {
		out[k] = v
	}
	return out
}

// errType stands for the TypeError/AttributeError the Python raises on a
// malformed value; the tick aborts as it does there.
var errType = errors.New("TypeError")

// PidLaunchedBySteam is _pid_launched_by_steam: the process's environment
// carries a non-zero SteamGameId.
func (r *Router) PidLaunchedBySteam(pid string) bool {
	n, ok := pyfmt.Int(pid)
	if !ok {
		r.Log.Debugf("Steam launch detection: cannot read /proc/%s/environ: %s", pid,
			fmt.Sprintf("ValueError(\"invalid literal for int() with base 10: %s\")", pyfmt.ReprString(pid)))
		return false
	}
	b, err := os.ReadFile(filepath.Join(r.procRoot(), strconv.Itoa(n), "environ"))
	if err != nil {
		r.Log.Debugf("Steam launch detection: cannot read /proc/%s/environ: %s", pid, err)
		return false
	}
	for _, e := range bytes.Split(b, []byte{0}) {
		if bytes.HasPrefix(e, []byte("SteamGameId=")) {
			_, v, _ := bytes.Cut(e, []byte("="))
			v = bytes.Trim(v, " \t\n\r\x0b\x0c")
			return len(v) > 0 && string(v) != "0"
		}
	}
	return false
}

// AutoRoute is _auto_route: an Arctis sink for an app by heuristics, "".
func (r *Router) AutoRoute(app string, props map[string]any) string {
	if b, ok := props["application.process.binary"].(string); ok && gameBinaries[b] {
		return "Arctis_Game"
	}
	if browserApps[app] {
		return "Arctis_Media"
	}
	if chatApps[app] {
		return "Arctis_Chat"
	}
	pid := props["pipewire.sec.pid"]
	if !truthy(pid) {
		pid = props["application.process.id"]
	}
	if truthy(pid) && r.PidLaunchedBySteam(pyStr(pid)) {
		return "Arctis_Game"
	}
	return ""
}

// DontReconnect is _dont_reconnect.
func DontReconnect(props map[string]any) bool {
	v, ok := props["node.dont-reconnect"]
	if !ok {
		return false
	}
	if s, ok := v.(string); ok {
		switch strings.ToLower(pyfmt.Strip(s)) {
		case "true", "1", "yes":
			return true
		}
		return false
	}
	return truthy(v)
}

// ExplicitPinTarget is _explicit_pin_target: the foreign virtual sink a
// stream's target.object / node.target names, "" when none.
func ExplicitPinTarget(props map[string]any, sinkMap map[string]int64) string {
	t := props["target.object"]
	if !truthy(t) {
		t = props["node.target"]
	}
	s, ok := t.(string)
	if !ok {
		return ""
	}
	if _, present := sinkMap[s]; !present {
		return ""
	}
	for _, p := range []string{"Arctis_", "effect_input.", "alsa_output.", "bluez_output."} {
		if strings.HasPrefix(s, p) {
			return ""
		}
	}
	if IsPhysicalArctis(s) {
		return ""
	}
	return s
}

// IsGameRecorder is _is_game_recorder.
func IsGameRecorder(props map[string]any) bool {
	for _, k := range []string{"application.name", "application.process.binary"} {
		if s, ok := props[k].(string); ok && gameRecorders[strings.ToLower(pyfmt.Strip(s))] {
			return true
		}
	}
	return false
}

// IsDeadOverrideTarget is _is_dead_override_target.
func IsDeadOverrideTarget(target any, present map[string]bool) bool {
	s, ok := target.(string)
	if !ok || !strings.HasPrefix(s, "effect_input.") {
		return false
	}
	for _, p := range asmEffectPrefixes {
		if strings.HasPrefix(s, p) {
			return false
		}
	}
	return !present[s]
}

// PruneDeadOverrides is _prune_dead_overrides: overrides without the dead
// entries (a new object when any is dropped), and the dropped keys.
func PruneDeadOverrides(o *pwconf.Object, present map[string]bool) (*pwconf.Object, []string) {
	var dead []string
	for _, k := range o.Keys {
		if pw.IsAsmInternalStream(k) || IsDeadOverrideTarget(o.M[k], present) {
			dead = append(dead, k)
		}
	}
	if len(dead) == 0 {
		return o, nil
	}
	drop := map[string]bool{}
	for _, k := range dead {
		drop[k] = true
	}
	n := pwconf.NewObject()
	for _, k := range o.Keys {
		if !drop[k] {
			n.Set(k, o.M[k])
		}
	}
	return n, dead
}

// ExpectedCardProfile is _expected_card_profile; ok is false for None.
func ExpectedCardProfile(c pw.Card) (string, bool) {
	var profiles, stereoIO []string
	for _, p := range c.Profiles {
		if p.Name == "off" {
			continue
		}
		profiles = append(profiles, p.Name)
		if strings.HasPrefix(p.Name, "output:analog-stereo") && strings.Contains(p.Name, "+input:") {
			stereoIO = append(stereoIO, p.Name)
		}
	}
	if len(stereoIO) == 1 {
		return stereoIO[0], true
	}
	if len(profiles) == 1 {
		return profiles[0], true
	}
	return "", false
}

// LiveChannelSinks is live_channel_sinks: the channel sinks whose own output
// device (channel_output_devices.json) is in the graph. The error is the
// exception the Python lets escape on a malformed file.
func LiveChannelSinks(path string, present map[string]bool) (map[string]bool, error) {
	live := map[string]bool{}
	b, err := os.ReadFile(path)
	if err != nil || !utf8.Valid(b) {
		return live, nil
	}
	v, err := pwconf.JSONLoads(string(b))
	if err != nil {
		return live, nil
	}
	if !truthy(v) {
		return live, nil
	}
	prefs, ok := v.(*pwconf.Object)
	if !ok {
		return nil, errType
	}
	cands := make([][2]string, 0, len(present))
	for n := range present {
		cands = append(cands, [2]string{n, ""})
	}
	sort.Slice(cands, func(i, j int) bool { return cands[i][0] < cands[j][0] })
	for _, ch := range prefs.Keys {
		sink, ok := ChannelSinks[ch]
		target := prefs.M[ch]
		if !ok || !truthy(target) {
			continue
		}
		ts, isStr := target.(string)
		if !isStr {
			return nil, errType
		}
		if IsPhysicalArctis(ts) {
			continue
		}
		if present[ts] || pw.ResolveDeviceName(ts, cands) != "" {
			live[sink] = true
		}
	}
	return live, nil
}

// IsMonitorSource is _is_monitor_source.
func IsMonitorSource(name string) bool { return strings.HasSuffix(name, monitorSuffix) }
