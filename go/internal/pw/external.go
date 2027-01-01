package pw

import (
	"encoding/json"
	"os"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"

	"gopkg.in/yaml.v3"
)

// Port of external_output.py: Output passthrough, sinks stuck in
// passthrough mode, and widening the external card's profile.

// OutputEQSink is the Output channel's own sink.
const OutputEQSink = "effect_input.sonar-output-eq"

// PassthroughFile is sonar_output_passthrough.json under ConfigDir.
func (t *Tools) PassthroughFile() string {
	return filepath.Join(t.ConfigDir, "sonar_output_passthrough.json")
}

// LoadOutputPassthrough is load_output_passthrough.
func (t *Tools) LoadOutputPassthrough() bool {
	b, err := os.ReadFile(t.PassthroughFile())
	if err != nil {
		return false
	}
	dec := json.NewDecoder(strings.NewReader(string(b)))
	dec.UseNumber()
	var v any
	if dec.Decode(&v) != nil {
		return false
	}
	m, ok := normalize(v).(map[string]any)
	if !ok {
		return false
	}
	return pyTruthy(m["enabled"])
}

// SaveOutputPassthrough is save_output_passthrough.
func (t *Tools) SaveOutputPassthrough(enabled bool) error {
	p := t.PassthroughFile()
	if err := os.MkdirAll(filepath.Dir(p), 0o755); err != nil {
		return err
	}
	return os.WriteFile(p, []byte(`{"enabled": `+strconv.FormatBool(enabled)+`}`), 0o644)
}

type settingCache struct {
	key   string
	value string
}

// ReadExternalOutputSetting is read_external_output_setting, cached on the
// file's mtime and size.
func (t *Tools) ReadExternalOutputSetting() string {
	path := filepath.Join(t.ConfigDir, "settings", "general_settings.yaml")
	st, err := os.Stat(path)
	if err != nil {
		return ""
	}
	key := path + "|" + strconv.FormatInt(st.ModTime().UnixNano(), 10) + "|" + strconv.FormatInt(st.Size(), 10)
	if t.settingCache.key == key {
		return t.settingCache.value
	}
	value := ""
	if b, err := os.ReadFile(path); err == nil {
		var raw any
		if yaml.Unmarshal(b, &raw) == nil {
			if m, ok := raw.(map[string]any); ok {
				value, _ = m["external_output_device"].(string)
			}
		}
	}
	t.settingCache = settingCache{key, value}
	return value
}

// PickExternalSink is pick_external_sink: the saved choice (nick or name,
// or the same device under another profile), else the first non-SteelSeries
// ALSA/Bluetooth sink, HDMI first.
func PickExternalSink(sinks []Sink, setting string) *Sink {
	if setting != "" {
		for i := range sinks {
			if setting == sinks[i].Name || setting == sinks[i].Props["node.nick"] {
				return &sinks[i]
			}
		}
		if renamed := ResolveDeviceName(setting, SinkCandidates(sinks)); renamed != "" {
			return findSink(sinks, func(s Sink) bool { return s.Name == renamed })
		}
		return nil
	}
	var cands []*Sink
	for i := range sinks {
		s := &sinks[i]
		if (strings.HasPrefix(s.Name, "alsa_output") || strings.HasPrefix(s.Name, "bluez_output")) &&
			s.Props["device.vendor.id"] != "0x1038" {
			cands = append(cands, s)
		}
	}
	for _, s := range cands {
		if strings.Contains(strings.ToLower(s.Name), "hdmi") {
			return s
		}
	}
	if len(cands) > 0 {
		return cands[0]
	}
	return nil
}

// PassthroughSinkName is passthrough_sink_name: the device the Output
// channel's apps go to while Passthrough is on; "" when off or absent.
func (t *Tools) PassthroughSinkName(sinks []Sink) string {
	if !t.LoadOutputPassthrough() {
		return ""
	}
	if s := PickExternalSink(sinks, t.ReadExternalOutputSetting()); s != nil {
		return s.Name
	}
	return ""
}

func findSinkNode(data Dump, name string) map[string]any {
	for _, o := range data {
		if objType(o) != typeNode {
			continue
		}
		p := objProps(o)
		if p["media.class"] == "Audio/Sink" && p["node.name"] == name {
			return o
		}
	}
	return nil
}

// PassthroughState is passthrough_state: "none", "active" or "stuck".
func PassthroughState(data Dump, sinkName string) string {
	node := findSinkNode(data, sinkName)
	if node == nil {
		return "none"
	}
	params, _ := objInfo(node)["params"].(map[string]any)
	pcs, _ := params["PortConfig"].([]any)
	inPT := false
	for _, e := range pcs {
		m, ok := e.(map[string]any)
		if !ok {
			continue
		}
		dir := ""
		if v, has := m["direction"]; has {
			dir = pyStr(v)
		}
		mode := ""
		if v, has := m["mode"]; has {
			mode = pyStr(v)
		}
		if strings.ToLower(dir) == "input" && strings.ToLower(mode) == "passthrough" {
			inPT = true
			break
		}
	}
	if !inPT {
		return "none"
	}
	names := map[string]string{}
	for _, o := range data {
		if objType(o) == typeNode {
			names[idKey(o["id"])] = str(objProps(o), "node.name")
		}
	}
	nid := idKey(node["id"])
	for _, l := range data {
		if objType(l) != typeLink {
			continue
		}
		info := objInfo(l)
		if idKey(info["input-node-id"]) != nid {
			continue
		}
		if !IsAsmInternalStream(names[idKey(info["output-node-id"])]) {
			return "active"
		}
	}
	return "stuck"
}

const (
	resetFirstBackoffS = 15.0
	resetMaxBackoffS   = 300.0
	silenceBytes       = 19200
)

// SilenceArgv is _play_silence's pw-cat command line.
func SilenceArgv(sink string) []string {
	return []string{"pw-cat", "-p", "--raw", "--target", sink, "--rate", "48000",
		"--channels", "2", "--format", "s16", "-"}
}

// ResetStuckSinks is reset_stuck_sinks: a short WirePlumber-routed
// silence for each sink of names left in passthrough mode, with backoff.
func (t *Tools) ResetStuckSinks(data Dump, names []string) int {
	t.init()
	now := t.Clock.Monotonic()
	set := map[string]bool{}
	for _, n := range names {
		if n != "" {
			set[n] = true
		}
	}
	done := 0
	for _, name := range sortedKeys(set) {
		if PassthroughState(data, name) != "stuck" {
			delete(t.resetState, name)
			continue
		}
		st, seen := t.resetState[name]
		delay := resetFirstBackoffS
		if seen {
			delay = st[1]
			if now-st[0] < delay {
				continue
			}
		}
		t.resetState[name] = [2]float64{now, min(delay*2, resetMaxBackoffS)}
		if _, err := t.run(3, make([]byte, silenceBytes), SilenceArgv(name)...); err == nil {
			done++
		}
	}
	return done
}

// DestroyLinksFrom is destroy_links_from: destroy every link leaving
// nodeName. Returns how many.
func (t *Tools) DestroyLinksFrom(data Dump, nodeName string) int {
	ids := map[string]bool{}
	for _, o := range data {
		if objType(o) == typeNode && objProps(o)["node.name"] == nodeName {
			ids[idKey(o["id"])] = true
		}
	}
	destroyed := 0
	for _, o := range data {
		if objType(o) != typeLink {
			continue
		}
		if ids[idKey(objInfo(o)["output-node-id"])] {
			if _, err := t.run(2, nil, "pw-cli", "destroy", pyStr(o["id"])); err == nil {
				destroyed++
			}
		}
	}
	return destroyed
}

var surroundDigits = regexp.MustCompile(`surround-?(\d)(\d)`)

// ProfileChannels is profile_channels; ok false when the name does not say.
func ProfileChannels(profile string) (int, bool) {
	out := ""
	found := false
	for _, p := range strings.Split(profile, "+") {
		if strings.HasPrefix(p, "output:") {
			out, found = p, true
			break
		}
	}
	if !found {
		return 0, false
	}
	if m := surroundDigits.FindStringSubmatch(out); m != nil {
		return int(m[1][0]-'0') + int(m[2][0]-'0'), true
	}
	switch {
	case strings.Contains(out, "surround"):
		return 6, true
	case strings.Contains(out, "stereo"):
		return 2, true
	case strings.Contains(out, "mono"):
		return 1, true
	}
	return 0, false
}

// PickWiderProfile is pick_wider_profile over (name, usable) profiles; ""
// when nothing wider in the active profile's family is available.
func PickWiderProfile(profiles []CardProfile, active string) string {
	current, ok := ProfileChannels(active)
	if !ok || strings.Contains(active, "iec958") {
		return ""
	}
	family := ProfileFamily(active)
	best, bestCh := "", current
	for _, p := range profiles {
		if !p.Available || p.Name == active || strings.Contains(p.Name, "iec958") {
			continue
		}
		ch, ok := ProfileChannels(p.Name)
		if !ok || ProfileFamily(p.Name) != family {
			continue
		}
		if ch > bestCh {
			best, bestCh = p.Name, ch
		}
	}
	return best
}

// IsArctisCard is is_arctis_card.
func IsArctisCard(c Card) bool {
	v := c.Props["device.vendor.id"]
	return strings.Contains(c.Name, "SteelSeries") || v == "0x1038" || v == "1038"
}

// usableProfiles is [(p.name, _profile_usable(card, p))]. With pulsectl the
// port half of _profile_usable never filters anything: str() of its
// EnumValue direction is "<EnumValue direction=output>", never "output", so
// the port list is always empty and a profile is usable iff available.
func usableProfiles(c Card) []CardProfile { return c.Profiles }

// WidenCardProfiles is widen_card_profiles: switch the cards behind
// destinations to their widest available profile. Returns (sink name
// before the switch, new profile) pairs; err is a pulse failure.
func (t *Tools) WidenCardProfiles(destinations []string, data Dump) ([][2]string, error) {
	t.init()
	changed := [][2]string{}
	sinks, err := t.PulseSinks()
	if err != nil {
		return changed, err
	}
	cards, err := t.PulseCards()
	if err != nil {
		return changed, err
	}
	seen := map[int64]bool{}
	for _, dest := range destinations {
		sink := findSink(sinks, func(s Sink) bool { return dest == s.Name || dest == s.Props["node.nick"] })
		if sink == nil {
			if renamed := ResolveDeviceName(dest, SinkCandidates(sinks)); renamed != "" {
				sink = findSink(sinks, func(s Sink) bool { return s.Name == renamed })
			}
		}
		if sink == nil {
			continue
		}
		card := CardOf(*sink, cards)
		if card == nil || seen[card.Index] || IsArctisCard(*card) {
			continue
		}
		seen[card.Index] = true
		best := PickWiderProfile(usableProfiles(*card), card.ActiveProfile)
		if best == "" || t.profileAttempts[[2]string{card.Name, best}] {
			continue
		}
		if data != nil && PassthroughState(data, sink.Name) == "active" {
			continue
		}
		t.profileAttempts[[2]string{card.Name, best}] = true
		if err := t.SetCardProfile(card.Index, best); err != nil {
			return changed, err
		}
		changed = append(changed, [2]string{sink.Name, best})
	}
	return changed, nil
}

const profileCheckIntervalS = 30.0

// EnsureMaxChannels is ensure_max_channels. maxChannels is
// GeneralSettings.external_max_channels; follow is _follow_sink_rename
// (regenerating the Output conf belongs to the filter-chain owner).
func (t *Tools) EnsureMaxChannels(destinations []string, data Dump, force, maxChannels bool, follow func(oldNames []string)) bool {
	t.init()
	now := t.Clock.Monotonic()
	if !force && now-t.lastProfileCheck < profileCheckIntervalS {
		return false
	}
	t.lastProfileCheck = now
	var dests []string
	for _, d := range destinations {
		if d != "" {
			dests = append(dests, d)
		}
	}
	if len(dests) == 0 || !maxChannels {
		return false
	}
	changed, err := t.WidenCardProfiles(dests, data)
	if err != nil {
		return false
	}
	if len(changed) > 0 && follow != nil {
		old := make([]string, len(changed))
		for i, c := range changed {
			old[i] = c[0]
		}
		follow(old)
	}
	return len(changed) > 0
}

// EnsureMaxChannelsPass is ensure_max_channels_pass: the rate limit comes
// before destinations (external_destinations) is evaluated.
func (t *Tools) EnsureMaxChannelsPass(data Dump, maxChannels bool, destinations func() []string, follow func([]string)) bool {
	t.init()
	if t.Clock.Monotonic()-t.lastProfileCheck < profileCheckIntervalS {
		return false
	}
	if !maxChannels {
		return false
	}
	return t.EnsureMaxChannels(destinations(), data, false, maxChannels, follow)
}

// ExternalDestinations is external_destinations: the configured external
// output and every channel destination, minus the headset's own outputs.
func ExternalDestinations(physicalGame, physicalChat, configured string, channelDestinations []string) []string {
	physical := map[string]bool{physicalGame: true, physicalChat: true, "": true}
	seen := []string{}
	for _, n := range append([]string{configured}, channelDestinations...) {
		if n == "" || physical[n] {
			continue
		}
		dup := false
		for _, s := range seen {
			if s == n {
				dup = true
			}
		}
		if !dup {
			seen = append(seen, n)
		}
	}
	return seen
}
