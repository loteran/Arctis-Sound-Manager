package pw

import (
	"bytes"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"sort"
	"strings"
)

// Overrides is routing_overrides.json ({app key: sink name}) in file
// order. Values are kept as decoded JSON: a non-string value makes the
// Python fail part-way, and that is reproduced where it matters.
type Overrides struct {
	Keys []string
	M    map[string]any
}

func (o Overrides) Len() int { return len(o.Keys) }

// Get is the string value for k, "" when absent or not a string.
func (o Overrides) Get(k string) string { s, _ := o.M[k].(string); return s }

func (o Overrides) Has(k string) bool { _, ok := o.M[k]; return ok }

// badValues reports values that are not strings, and among them
// unhashable ones (lists, objects).
func (o Overrides) badValues() (nonString, unhashable bool) {
	for _, v := range o.M {
		switch v.(type) {
		case string:
		case []any, map[string]any:
			nonString, unhashable = true, true
		default:
			nonString = true
		}
	}
	return
}

// ParseOverrides decodes routing_overrides.json; anything but a JSON
// object reads as empty.
func ParseOverrides(b []byte) Overrides {
	o := Overrides{M: map[string]any{}}
	keys, vals, err := orderedObject(b)
	if err != nil {
		return Overrides{M: map[string]any{}}
	}
	for _, k := range keys {
		dec := json.NewDecoder(bytes.NewReader(vals[k]))
		dec.UseNumber()
		var v any
		if dec.Decode(&v) == nil {
			o.Keys = append(o.Keys, k)
			o.M[k] = normalize(v)
		}
	}
	return o
}

// OverridesPath is routing_overrides.json under ConfigDir.
func (t *Tools) OverridesPath() string { return filepath.Join(t.ConfigDir, "routing_overrides.json") }

// LoadOverrides is _load_overrides.
func (t *Tools) LoadOverrides() Overrides {
	b, err := os.ReadFile(t.OverridesPath())
	if err != nil {
		return Overrides{M: map[string]any{}}
	}
	return ParseOverrides(b)
}

// effectRemap maps a stale override on an internal EQ input to its channel.
var effectRemap = map[string]string{
	"effect_input.sonar-game-eq":  "Arctis_Game",
	"effect_input.sonar-chat-eq":  "Arctis_Chat",
	"effect_input.sonar-media-eq": "Arctis_Media",
}

func remap(n string) string {
	if r, ok := effectRemap[n]; ok {
		return r
	}
	return n
}

// ReapplyRoutingOverrides is reapply_routing_overrides: wait (up to
// timeoutS) for the Arctis_* targets, then move each pinned app back.
// Returns how many streams were moved.
func (t *Tools) ReapplyRoutingOverrides(timeoutS float64) int {
	t.init()
	overrides := t.LoadOverrides()
	if overrides.Len() == 0 {
		return 0
	}
	nonString, unhashable := overrides.badValues()
	if unhashable {
		return 0 // Python: TypeError building the wanted set, raised to the caller
	}
	wanted := map[string]bool{}
	for _, k := range overrides.Keys {
		wanted[remap(overrides.Get(k))] = true
	}
	moved := 0
	deadline := t.Clock.Monotonic() + timeoutS
	var sinks []Sink
	for {
		s, err := t.PulseSinks()
		if err != nil {
			return moved
		}
		sinks = s
		if nonString {
			return moved // Python: AttributeError on n.startswith, caught
		}
		present := map[string]bool{}
		for _, x := range sinks {
			present[x.Name] = true
		}
		pending := false
		for n := range wanted {
			if strings.HasPrefix(n, "Arctis_") && !present[n] {
				pending = true
			}
		}
		if !pending || t.Clock.Monotonic() >= deadline {
			break
		}
		t.Clock.Sleep(0.2)
	}
	nameToIndex := map[string]int64{}
	for _, s := range sinks {
		nameToIndex[s.Name] = s.Index
	}
	inputs, err := t.PulseSinkInputs()
	if err != nil {
		return moved
	}
	passthrough := t.PassthroughSinkName(sinks)
	for _, appKey := range overrides.Keys {
		sinkName := overrides.Get(appKey)
		if passthrough != "" && sinkName == OutputEQSink {
			sinkName = passthrough
		}
		target := remap(sinkName)
		idx, ok := nameToIndex[target]
		if !ok {
			if renamed := ResolveDeviceName(target, SinkCandidates(sinks)); renamed != "" {
				target = renamed
				idx, ok = nameToIndex[renamed]
			}
		}
		if !ok {
			t.log().Warn(fmt.Sprintf("Override target '%s' for '%s' not found — skipping", target, appKey))
			continue
		}
		appName, appBinary, sep := strings.Cut(appKey, "|")
		for _, si := range inputs {
			siApp := si.Props["application.name"]
			siBin := si.Props["application.process.binary"]
			if sep {
				if siApp != appName || (appBinary != "" && siBin != appBinary) {
					continue
				}
			} else if siApp != appKey && siBin != appKey {
				continue
			}
			if si.Sink == idx {
				continue
			}
			if err := t.MoveSinkInput(si.Index, idx); err == nil {
				moved++
				t.log().Info(fmt.Sprintf("Reapplied override: '%s' -> %s", appKey, target))
			} else {
				t.log().Warn(fmt.Sprintf("Failed to move '%s' -> %s: %v", appKey, target, err))
			}
		}
	}
	return moved
}

func streamKey(props map[string]string) string {
	return AppOverrideKey(props["application.name"], props["application.process.binary"])
}

// SnapshotChannelStreams is pw_utils.snapshot_channel_streams: {app key:
// Arctis_* sink} for every app stream on an ASM channel now.
func (t *Tools) SnapshotChannelStreams() map[string]string {
	snap := map[string]string{}
	sinks, err := t.PulseSinks()
	if err != nil {
		return snap
	}
	names := map[int64]string{}
	for _, s := range sinks {
		names[s.Index] = s.Name
	}
	inputs, err := t.PulseSinkInputs()
	if err != nil {
		return snap
	}
	for _, si := range inputs {
		switch si.Props["application.process.binary"] {
		case "", "pipewire", "pw-loopback":
			continue
		}
		if sink := names[si.Sink]; strings.HasPrefix(sink, "Arctis_") {
			snap[streamKey(si.Props)] = sink
		}
	}
	return snap
}

// RestoreChannelStreams is pw_utils.restore_channel_streams: put the apps
// of snapshot back on their channel once it exists again.
func (t *Tools) RestoreChannelStreams(snapshot map[string]string, timeoutS float64) int {
	t.init()
	if len(snapshot) == 0 {
		return 0
	}
	pinned := t.LoadOverrides()
	moved := 0
	deadline := t.Clock.Monotonic() + timeoutS
	var sinks []Sink
	var byName map[string]int64
	for {
		s, err := t.PulseSinks()
		if err != nil {
			return moved
		}
		sinks = s
		byName = map[string]int64{}
		for _, x := range sinks {
			byName[x.Name] = x.Index
		}
		all := true
		for _, v := range snapshot {
			if _, ok := byName[v]; !ok {
				all = false
			}
		}
		if all || t.Clock.Monotonic() >= deadline {
			break
		}
		t.Clock.Sleep(0.2)
	}
	names := map[int64]string{}
	for _, s := range sinks {
		names[s.Index] = s.Name
	}
	inputs, err := t.PulseSinkInputs()
	if err != nil {
		return moved
	}
	for _, si := range inputs {
		key := streamKey(si.Props)
		target, ok := snapshot[key]
		if !ok || pinned.Has(key) {
			continue
		}
		idx, ok := byName[target]
		if !ok {
			continue
		}
		if IsAsmSink(names[si.Sink]) {
			continue
		}
		if t.MoveSinkInput(si.Index, idx) == nil {
			moved++
		}
	}
	return moved
}

// ReclaimMisroutedStreams is reclaim_misrouted_streams: move app streams
// off non-ASM outputs onto the ASM default/Game/headset sink. Returns the
// count and the app names moved.
func (t *Tools) ReclaimMisroutedStreams() (int, []string) {
	names := []string{}
	sinks, err := t.PulseSinks()
	if err != nil {
		return 0, names
	}
	inputs, err := t.PulseSinkInputs()
	if err != nil {
		return 0, names
	}
	info, err := t.PulseServerInfo()
	if err != nil {
		return 0, names
	}
	var target *Sink
	if d := info.DefaultSinkName; d != nil && *d != "" && IsAsmSink(*d) {
		target = findSink(sinks, func(s Sink) bool { return s.Name == *d })
	}
	if target == nil {
		target = findSink(sinks, func(s Sink) bool { return s.Name == "Arctis_Game" })
	}
	if target == nil {
		target = findSink(sinks, func(s Sink) bool { return IsAsmSink(s.Name) })
	}
	if target == nil {
		return 0, names
	}
	byIndex := map[int64]*Sink{}
	for i := range sinks {
		byIndex[sinks[i].Index] = &sinks[i]
	}
	moved := 0
	for _, si := range inputs {
		binary := si.Props["application.process.binary"]
		app := si.Props["application.name"]
		media := si.Props["media.name"]
		if binary == "" || binary == "pipewire" || binary == "pw-loopback" {
			continue
		}
		if strings.Contains(media, "EQ output") || strings.Contains(media, "Virtual Surround") || strings.Contains(media, "Sonar") {
			continue
		}
		if app == "" {
			continue
		}
		cur := byIndex[si.Sink]
		if cur == nil || IsAsmSink(cur.Name) {
			continue
		}
		if t.MoveSinkInput(si.Index, target.Index) == nil {
			moved++
			names = append(names, firstNonEmpty(app, binary))
		}
	}
	return moved, names
}

func findSink(sinks []Sink, f func(Sink) bool) *Sink {
	for i := range sinks {
		if f(sinks[i]) {
			return &sinks[i]
		}
	}
	return nil
}

// sortedKeys returns m's keys in order (for deterministic iteration).
func sortedKeys[V any](m map[string]V) []string {
	out := make([]string, 0, len(m))
	for k := range m {
		out = append(out, k)
	}
	sort.Strings(out)
	return out
}
