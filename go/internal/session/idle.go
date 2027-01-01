// Package session is idle_detect.py (whole-graph idle classification off
// pw-dump) and desktop_session.py (MPRIS now-playing and lock/idle presence
// over D-Bus).
package session

import (
	"encoding/json"
	"math"
	"sort"

	"github.com/loteran/arctis-sound-manager/go/internal/pyfmt"
)

// ChannelSinks is stream_guard.CHANNEL_SINKS (copied: stream_guard is not
// ported here). Keep in sync with whoever ports stream_guard.
var ChannelSinks = map[string][]string{
	"game":  {"Arctis_Game", "effect_input.sonar-game-eq"},
	"chat":  {"Arctis_Chat", "effect_input.sonar-chat-eq"},
	"media": {"Arctis_Media", "effect_input.sonar-media-eq"},
	"aux":   {"Arctis_Aux", "effect_input.sonar-aux-eq"},
}

const (
	nodeType    = "PipeWire:Interface:Node"
	linkType    = "PipeWire:Interface:Link"
	streamClass = "Stream/Output/Audio"
)

func sinkToChannel() map[string]string {
	m := map[string]string{}
	for ch, names := range ChannelSinks {
		for _, n := range names {
			m[n] = ch
		}
	}
	return m
}

func dict(v any) map[string]any {
	m, _ := v.(map[string]any)
	return m
}

// pyIntID is isinstance(v, int) for a node id (bool counts, as in Python).
func pyIntID(v any) (int, bool) {
	switch x := v.(type) {
	case float64:
		// encoding/json without UseNumber: integral floats were ints.
		if x == math.Trunc(x) && !math.IsInf(x, 0) {
			return int(x), true
		}
		return 0, false
	}
	return pyfmt.AsInt(v, true)
}

// numKey: a link's node reference as a lookup key into int-keyed maps.
// Python's `5.0 in {5}` is True, so any integral number matches.
func numKey(v any) (int, bool) {
	switch x := v.(type) {
	case float64:
		if x == math.Trunc(x) && !math.IsInf(x, 0) {
			return int(x), true
		}
		return 0, false
	case json.Number:
		if n, err := x.Int64(); err == nil {
			return int(n), true
		}
		if f, err := x.Float64(); err == nil && f == math.Trunc(f) {
			return int(f), true
		}
		return 0, false
	}
	return pyfmt.AsInt(v, true)
}

// ActiveChannels is active_channels(dump): the channels (sorted) with at
// least one running, non-virtual client stream linked straight into one of
// their sinks. dump is pw-dump's decoded JSON array (decode with UseNumber
// for exact int/float fidelity; plain float64 works for real dumps).
func ActiveChannels(dump []any) []string {
	if len(dump) == 0 {
		return []string{}
	}
	s2c := sinkToChannel()
	nodeName := map[int]string{}
	nodeState := map[int]any{}
	streams := map[int]bool{}
	for _, o := range dump {
		obj := dict(o)
		if obj["type"] != nodeType {
			continue
		}
		id, ok := pyIntID(obj["id"])
		if !ok {
			continue
		}
		info := dict(obj["info"])
		props := dict(info["props"])
		if name, ok := props["node.name"].(string); ok && name != "" {
			nodeName[id] = name
		}
		nodeState[id] = info["state"]
		if props["media.class"] == streamClass && !pyfmt.Truthy(props["node.virtual"]) {
			streams[id] = true
		}
	}
	active := map[string]bool{}
	for _, o := range dump {
		obj := dict(o)
		if obj["type"] != linkType {
			continue
		}
		props := dict(dict(obj["info"])["props"])
		out, ok := numKey(props["link.output.node"])
		if !ok || !streams[out] {
			continue
		}
		in, _ := numKey(props["link.input.node"])
		var name string
		if _, isKey := numKey(props["link.input.node"]); isKey {
			name = nodeName[in]
		}
		ch, ok := s2c[name]
		if !ok {
			continue
		}
		if nodeState[out] == "running" {
			active[ch] = true
		}
	}
	res := make([]string, 0, len(active))
	for ch := range active {
		res = append(res, ch)
	}
	sort.Strings(res)
	return res
}

// Idle transitions.
const (
	TransitionNone    = "none"
	TransitionCut     = "cut"
	TransitionRestore = "restore"
)

// IdleTracker is idle_detect.IdleTracker. Not safe for concurrent use (the
// watchdog drives it from one loop, as in Python).
type IdleTracker struct {
	IdleAfterS             float64
	minTransitionIntervalS float64
	maxTransitionsPerHour  int
	State                  string // "active" | "idle"
	Disarmed               bool
	lastActiveAt           *float64
	lastTransitionAt       float64
	recentTransitions      []float64
}

// NewIdleTracker with Python's defaults is NewIdleTracker(600, 60, 4).
func NewIdleTracker(idleAfterS, minTransitionIntervalS float64, maxTransitionsPerHour int) *IdleTracker {
	return &IdleTracker{IdleAfterS: idleAfterS, minTransitionIntervalS: minTransitionIntervalS,
		maxTransitionsPerHour: maxTransitionsPerHour, State: "active", lastTransitionAt: math.Inf(-1)}
}

// DefaultIdleTracker is IdleTracker() with its default arguments.
func DefaultIdleTracker() *IdleTracker { return NewIdleTracker(600.0, 60.0, 4) }

// Feed is feed(now, any_active): "cut", "restore" or "none".
func (t *IdleTracker) Feed(now float64, anyActive bool) string {
	if t.Disarmed {
		return TransitionNone
	}
	if anyActive {
		at := now
		t.lastActiveAt = &at
		if t.State == "idle" {
			return t.transition(now, "active", TransitionRestore)
		}
		return TransitionNone
	}
	if t.State == "active" {
		if t.lastActiveAt == nil {
			at := now
			t.lastActiveAt = &at
			return TransitionNone
		}
		if now-*t.lastActiveAt >= t.IdleAfterS {
			return t.transition(now, "idle", TransitionCut)
		}
	}
	return TransitionNone
}

// Wake is wake(now): leaves idle without counting a transition; true when a
// cut was in force.
func (t *IdleTracker) Wake(now float64) bool {
	at := now
	t.lastActiveAt = &at
	if t.Disarmed || t.State != "idle" {
		return false
	}
	t.State = "active"
	t.lastTransitionAt = now
	return true
}

func (t *IdleTracker) transition(now float64, newState, kind string) string {
	if kind == TransitionCut && now-t.lastTransitionAt < t.minTransitionIntervalS {
		return TransitionNone
	}
	kept := t.recentTransitions[:0:0]
	for _, x := range t.recentTransitions {
		if now-x < 3600.0 {
			kept = append(kept, x)
		}
	}
	t.recentTransitions = append(kept, now)
	if len(t.recentTransitions) > t.maxTransitionsPerHour {
		t.Disarmed = true
		t.State = "active"
		return TransitionNone
	}
	t.State = newState
	t.lastTransitionAt = now
	return kind
}
