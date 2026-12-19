// Package streamguard is the port of stream_guard.py (which audio sources
// may reach a screen-share capture node) and scripts/stream_guard.py (the
// asm-stream-guard service: pw-mon as a wake signal, pw-dump, pw-link -d).
package streamguard

import (
	"errors"
	"fmt"
	"io/fs"
	"math"
	"os"
	"path/filepath"
	"strings"
	"unicode/utf8"

	"github.com/loteran/arctis-sound-manager/go/internal/pw"
	"github.com/loteran/arctis-sound-manager/go/internal/pwconf"
	"github.com/loteran/arctis-sound-manager/go/internal/pyfmt"
	"github.com/loteran/arctis-sound-manager/go/internal/session"
)

// ChannelSinks is CHANNEL_SINKS: logical channel -> the node names that
// represent it (virtual sink and its filter-chain input). Shared with
// session, which copied it.
var ChannelSinks = session.ChannelSinks

// DefaultCaptureNodes is DEFAULT_CAPTURE_NODES.
var DefaultCaptureNodes = []string{"discord_capture"}

// DefaultChannels is DEFAULT_CHANNELS.
var DefaultChannels = []string{"game"}

const (
	linkType = "PipeWire:Interface:Link"
	nodeType = "PipeWire:Interface:Node"
)

// ConfigFile is CONFIG_FILE for home.
func ConfigFile(home string) string {
	return filepath.Join(home, ".config", "arctis_manager", "stream_guard.json")
}

// PidFile is scripts/stream_guard._PID_FILE for home.
func PidFile(home string) string {
	return filepath.Join(home, ".config", "arctis_manager", "stream_guard.pid")
}

// GuardConfig is which channels are allowed on the stream.
type GuardConfig struct {
	Enabled  bool
	Channels []string
}

// NewGuardConfig is GuardConfig(enabled, channels): unknown channel names
// are dropped, order kept.
func NewGuardConfig(enabled bool, channels []string) GuardConfig {
	kept := []string{}
	for _, c := range channels {
		if _, ok := ChannelSinks[c]; ok {
			kept = append(kept, c)
		}
	}
	return GuardConfig{Enabled: enabled, Channels: kept}
}

// DefaultConfig is GuardConfig().
func DefaultConfig() GuardConfig { return NewGuardConfig(true, DefaultChannels) }

// AllowedSinks is allowed_sinks(): node names whose audio may reach the
// capture node.
func (c GuardConfig) AllowedSinks() map[string]bool {
	out := map[string]bool{}
	for _, ch := range c.Channels {
		for _, n := range ChannelSinks[ch] {
			out[n] = true
		}
	}
	return out
}

// ToDict is to_dict(), key order kept.
func (c GuardConfig) ToDict() *pwconf.Object {
	chans := make([]any, len(c.Channels))
	for i, ch := range c.Channels {
		chans[i] = ch
	}
	return pwconf.NewObject().Set("enabled", c.Enabled).Set("channels", chans)
}

// Equal is __eq__.
func (c GuardConfig) Equal(o GuardConfig) bool {
	if c.Enabled != o.Enabled || len(c.Channels) != len(o.Channels) {
		return false
	}
	for i := range c.Channels {
		if c.Channels[i] != o.Channels[i] {
			return false
		}
	}
	return true
}

// String is __repr__.
func (c GuardConfig) String() string {
	parts := make([]string, len(c.Channels))
	for i, ch := range c.Channels {
		parts[i] = pyfmt.ReprString(ch)
	}
	tup := "(" + strings.Join(parts, ", ")
	if len(parts) == 1 {
		tup += ","
	}
	return fmt.Sprintf("GuardConfig(enabled=%s, channels=%s)", PyBool(c.Enabled), tup+")")
}

// ErrUnhashable is the TypeError GuardConfig raises on a list or object
// among the configured channels (`c in CHANNEL_SINKS`).
var ErrUnhashable = errors.New("TypeError: unhashable type")

// LoadConfig is load_config(path): the default on any problem reading the
// file, never "guard off". The error is the TypeError the Python lets
// escape for an unhashable channel entry.
func LoadConfig(path string, log *Logger) (GuardConfig, error) {
	b, err := os.ReadFile(path)
	if err != nil {
		if errors.Is(err, fs.ErrNotExist) {
			return DefaultConfig(), nil
		}
		log.Warningf("Unreadable %s (%s) — falling back to defaults", path, err)
		return DefaultConfig(), nil
	}
	if !utf8.Valid(b) {
		log.Warningf("Unreadable %s (%s) — falling back to defaults", path, "invalid UTF-8")
		return DefaultConfig(), nil
	}
	raw, err := pwconf.JSONLoads(string(b))
	if err != nil {
		log.Warningf("Unreadable %s (%s) — falling back to defaults", path, err)
		return DefaultConfig(), nil
	}
	obj, ok := raw.(*pwconf.Object)
	if !ok {
		log.Warningf("Malformed %s (expected an object) — falling back to defaults", path)
		return DefaultConfig(), nil
	}
	var channels []string
	switch cv := obj.Get("channels", nil).(type) {
	case []any:
		for _, e := range cv {
			switch x := e.(type) {
			case []any, *pwconf.Object:
				return GuardConfig{}, ErrUnhashable
			case string:
				channels = append(channels, x)
			}
		}
	default:
		if _, has := obj.M["channels"]; has {
			log.Warningf("Malformed 'channels' in %s — falling back to defaults", path)
		}
		channels = DefaultChannels
	}
	return NewGuardConfig(pwconf.Truthy(obj.Get("enabled", true)), channels), nil
}

// SaveConfig is save_config: atomic write through <name>.tmp.
func SaveConfig(cfg GuardConfig, path string) error {
	if err := os.MkdirAll(filepath.Dir(path), 0o777); err != nil {
		return err
	}
	tmp := strings.TrimSuffix(path, filepath.Ext(path)) + ".tmp"
	if err := os.WriteFile(tmp, []byte(pwconf.JSONDumpsIndent2(cfg.ToDict())), 0o666); err != nil {
		return err
	}
	return os.Rename(tmp, path)
}

// ── pw-dump helpers ─────────────────────────────────────────────────────────

func info(o map[string]any) map[string]any { m, _ := o["info"].(map[string]any); return m }
func props(o map[string]any) map[string]any {
	m, _ := info(o)["props"].(map[string]any)
	return m
}
func isInt(v any) (int64, bool) { i, ok := v.(int64); return i, ok }

// hashInt is v as a key equal to an int in a Python set/dict: an int, an
// integral float or a bool.
func hashInt(v any) (int64, bool) {
	switch x := v.(type) {
	case int64:
		return x, true
	case float64:
		if x == math.Trunc(x) && !math.IsInf(x, 0) {
			return int64(x), true
		}
	case bool:
		if x {
			return 1, true
		}
		return 0, true
	}
	return 0, false
}

func unhashable(v any) bool {
	switch v.(type) {
	case []any, map[string]any:
		return true
	}
	return false
}

func truthy(v any) bool { return pyfmt.Truthy(v) }

// link is one _index_links entry.
type link struct{ id, out, in int64 }

// indexNodes is _index_nodes: node id -> node.name (any truthy value).
func indexNodes(dump pw.Dump) map[int64]any {
	nodes := map[int64]any{}
	for _, o := range dump {
		if s, _ := o["type"].(string); s != nodeType {
			continue
		}
		id, ok := isInt(o["id"])
		name := props(o)["node.name"]
		if ok && truthy(name) {
			nodes[id] = name
		}
	}
	return nodes
}

// indexLinks is _index_links.
func indexLinks(dump pw.Dump) []link {
	var links []link
	for _, o := range dump {
		if s, _ := o["type"].(string); s != linkType {
			continue
		}
		p := props(o)
		id, ok1 := isInt(o["id"])
		out, ok2 := isInt(p["link.output.node"])
		in, ok3 := isInt(p["link.input.node"])
		if ok1 && ok2 && ok3 {
			links = append(links, link{id, out, in})
		}
	}
	return links
}

func inStrings(v any, set []string) bool {
	s, ok := v.(string)
	if !ok {
		return false
	}
	for _, x := range set {
		if x == s {
			return true
		}
	}
	return false
}

// LinksToCut is links_to_cut: ids of links into a capture node whose source
// neither is an allowed channel sink nor feeds one. The error is the
// TypeError of an unhashable node name met in the allowed-sink test.
func LinksToCut(dump pw.Dump, allowedSinks map[string]bool, captureNodes []string) ([]int64, error) {
	if captureNodes == nil {
		captureNodes = DefaultCaptureNodes
	}
	names := indexNodes(dump)
	capture := map[int64]bool{}
	for id, n := range names {
		if inStrings(n, captureNodes) {
			capture[id] = true
		}
	}
	if len(capture) == 0 {
		return []int64{}, nil
	}
	links := indexLinks(dump)
	allowed := map[int64]bool{}
	for id, n := range names {
		if unhashable(n) {
			return nil, ErrUnhashable
		}
		if s, ok := n.(string); ok && allowedSinks[s] {
			allowed[id] = true
		}
	}
	feeds := map[int64]bool{}
	for _, l := range links {
		if allowed[l.in] {
			feeds[l.out] = true
		}
	}
	doomed := []int64{}
	for _, l := range links {
		if !capture[l.in] || capture[l.out] {
			continue
		}
		if allowed[l.out] || feeds[l.out] {
			continue
		}
		doomed = append(doomed, l.id)
	}
	return doomed, nil
}

// LinkPorts is link_ports: each id's (output port, input port), from the
// same dump, in the order of linkIDs; ids without usable ports are skipped.
func LinkPorts(dump pw.Dump, linkIDs []int64) [][2]int64 {
	wanted := map[int64]bool{}
	for _, id := range linkIDs {
		wanted[id] = true
	}
	pairs := map[int64][2]int64{}
	for _, o := range dump {
		if s, _ := o["type"].(string); s != linkType {
			continue
		}
		id, ok := hashInt(o["id"])
		if !ok || !wanted[id] {
			continue
		}
		p := props(o)
		out, ok1 := isInt(p["link.output.port"])
		in, ok2 := isInt(p["link.input.port"])
		if ok1 && ok2 {
			pairs[id] = [2]int64{out, in}
		}
	}
	out := [][2]int64{}
	for _, id := range linkIDs {
		if p, ok := pairs[id]; ok {
			out = append(out, p)
		}
	}
	return out
}

// pyStr is str(v) of a decoded pw-dump value.
func pyStr(v any) string {
	switch x := v.(type) {
	case nil:
		return "None"
	case string:
		return x
	case bool:
		return PyBool(x)
	case int64:
		return fmt.Sprint(x)
	case float64:
		return pyfmt.Float(x)
	}
	return pyfmt.Repr(v)
}

// DescribeCut is describe_cut: "source -> capture" labels for logging.
func DescribeCut(dump pw.Dump, linkIDs []int64) []string {
	names := indexNodes(dump)
	byID := map[int64]link{}
	for _, l := range indexLinks(dump) {
		byID[l.id] = l
	}
	label := func(id int64, ok bool) string {
		if !ok {
			return "#None"
		}
		if n, has := names[id]; has {
			return pyStr(n)
		}
		return fmt.Sprintf("#%d", id)
	}
	out := make([]string, 0, len(linkIDs))
	for _, id := range linkIDs {
		l, ok := byID[id]
		out = append(out, label(l.out, ok)+" -> "+label(l.in, ok))
	}
	return out
}

// CaptureNodePresent is scripts/stream_guard.capture_node_present.
func CaptureNodePresent(dump pw.Dump) bool {
	for _, o := range dump {
		if s, _ := o["type"].(string); s != nodeType {
			continue
		}
		if inStrings(props(o)["node.name"], DefaultCaptureNodes) {
			return true
		}
	}
	return false
}
