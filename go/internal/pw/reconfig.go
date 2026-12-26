package pw

import (
	"os"
	"path/filepath"
	"strconv"
	"strings"
)

// Port of audio_reconfig.py: keep apps on their channel across a graph
// rebuild, and the window marker that tells the router not to record moves.

// DefaultReconfigWindowS is DEFAULT_WINDOW_S.
const DefaultReconfigWindowS = 25.0

const reconfigCloseTailS = 3.0

var channelOf = map[string]string{
	"Arctis_Game": "Arctis_Game", "Arctis_Chat": "Arctis_Chat",
	"Arctis_Media": "Arctis_Media", "Arctis_Aux": "Arctis_Aux",
	"effect_input.sonar-game-eq":  "Arctis_Game",
	"effect_input.sonar-chat-eq":  "Arctis_Chat",
	"effect_input.sonar-media-eq": "Arctis_Media",
	"effect_input.sonar-aux-eq":   "Arctis_Aux",
}

// ReconfigMarkerPath is _marker_path: $XDG_RUNTIME_DIR/arctis_manager/
// audio_reconfig, else ~/.config/arctis_manager/.audio_reconfig.
func ReconfigMarkerPath(xdgRuntimeDir, home string) string {
	if xdgRuntimeDir != "" {
		return filepath.Join(xdgRuntimeDir, "arctis_manager", "audio_reconfig")
	}
	return filepath.Join(home, ".config", "arctis_manager", ".audio_reconfig")
}

// ParseExpiry is the parsing half of _read_expiry.
func ParseExpiry(raw string) (float64, bool) {
	s := strings.ReplaceAll(pyStrip(raw), "_", "")
	f, err := strconv.ParseFloat(s, 64)
	if err != nil {
		if ne, ok := err.(*strconv.NumError); !ok || ne.Err != strconv.ErrRange {
			return 0, false
		}
	}
	return f, true
}

func readExpiry(path string) (float64, bool) {
	b, err := os.ReadFile(path)
	if err != nil {
		return 0, false
	}
	return ParseExpiry(string(b))
}

func formatExpiry(e float64) string { return strconv.FormatFloat(e, 'f', 3, 64) + "\n" }

// ReconfigBegin is begin(): open (or extend) the window at path.
func (t *Tools) ReconfigBegin(path string, durationS float64) error {
	t.init()
	expiry := t.Clock.Wall() + durationS
	if cur, ok := readExpiry(path); ok && cur > expiry {
		return nil
	}
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		return err
	}
	return os.WriteFile(path, []byte(formatExpiry(expiry)), 0o644)
}

// ReconfigEnd is end(): close the window, leaving a short tail.
func (t *Tools) ReconfigEnd(path string) error {
	t.init()
	cur, ok := readExpiry(path)
	if !ok {
		return nil
	}
	tail := t.Clock.Wall() + reconfigCloseTailS
	if cur <= tail {
		return nil
	}
	return os.WriteFile(path, []byte(formatExpiry(tail)), 0o644)
}

// ReconfigInProgress is in_progress(now); now <= 0 uses the clock.
func (t *Tools) ReconfigInProgress(path string, now float64) bool {
	t.init()
	e, ok := readExpiry(path)
	if !ok {
		return false
	}
	if now <= 0 {
		now = t.Clock.Wall()
	}
	return now < e
}

// StreamIdentity is _stream_identity: the app key a snapshot entry uses;
// "" for ASM's own plumbing or a nameless stream.
func StreamIdentity(props map[string]string) string {
	name := props["application.name"]
	binary := props["application.process.binary"]
	if name == "" && binary == "" {
		return ""
	}
	switch binary {
	case "pipewire", "pw-loopback", "pw-cli":
		return ""
	}
	media := props["media.name"]
	for _, tag := range []string{"EQ output", "Virtual Surround", "Sonar"} {
		if strings.Contains(media, tag) {
			return ""
		}
	}
	return AppOverrideKey(firstNonEmpty(name, binary), binary)
}

// ReconfigSnapshot is audio_reconfig.snapshot_channel_streams.
func (t *Tools) ReconfigSnapshot() map[string]string {
	placed := map[string]string{}
	sinks, err := t.PulseSinks()
	if err != nil {
		return map[string]string{}
	}
	nameOf := map[int64]string{}
	for _, s := range sinks {
		nameOf[s.Index] = s.Name
	}
	inputs, err := t.PulseSinkInputs()
	if err != nil {
		return map[string]string{}
	}
	for _, si := range inputs {
		sinkName := nameOf[si.Sink]
		ch, ok := channelOf[sinkName]
		if !ok && sinkName == OutputEQSink {
			ch, ok = sinkName, true
		}
		if !ok {
			continue
		}
		if key := StreamIdentity(si.Props); key != "" {
			placed[key] = ch
		}
	}
	return placed
}

// ReconfigRestore is audio_reconfig.restore_channel_streams.
func (t *Tools) ReconfigRestore(placed map[string]string, timeoutS float64) int {
	t.init()
	if len(placed) == 0 {
		return 0
	}
	overrides := t.LoadOverrides()
	wanted := map[string]bool{}
	for _, v := range placed {
		if strings.HasPrefix(v, "Arctis_") {
			wanted[v] = true
		}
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
		present := map[string]bool{}
		for _, x := range sinks {
			present[x.Name] = true
		}
		pending := false
		for n := range wanted {
			if !present[n] {
				pending = true
			}
		}
		if !pending || t.Clock.Monotonic() >= deadline {
			break
		}
		t.Clock.Sleep(0.2)
	}
	indexOf := map[string]int64{}
	for _, s := range sinks {
		indexOf[s.Name] = s.Index
	}
	inputs, err := t.PulseSinkInputs()
	if err != nil {
		return moved
	}
	for _, si := range inputs {
		key := StreamIdentity(si.Props)
		target, ok := placed[key]
		if key == "" || !ok || overrides.Has(key) {
			continue
		}
		idx, ok := indexOf[target]
		if !ok || si.Sink == idx {
			continue
		}
		if t.MoveSinkInput(si.Index, idx) == nil {
			moved++
		}
	}
	return moved
}

// AudioReconfiguration is the audio_reconfiguration context manager: run
// body with the channels held in place. restore false keeps the router
// window but moves nothing back.
func (t *Tools) AudioReconfiguration(markerPath string, durationS float64, restore bool, body func(placed map[string]string)) {
	placed := map[string]string{}
	if restore {
		placed = t.ReconfigSnapshot()
	}
	_ = t.ReconfigBegin(markerPath, durationS)
	defer func() {
		if restore {
			t.ReconfigRestore(placed, 8.0)
			t.ReapplyRoutingOverrides(6.0)
		}
		_ = t.ReconfigEnd(markerPath)
	}()
	body(placed)
}
