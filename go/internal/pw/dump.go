package pw

import (
	"bytes"
	"encoding/json"
	"io"
	"sort"
	"strconv"
	"strings"
)

// Dump is a pw-dump payload: one decoded JSON object per graph object.
// A JSON null "info" reads as empty, like Python's `.get("info") or {}`.
type Dump []map[string]any

const (
	typeNode = "PipeWire:Interface:Node"
	typePort = "PipeWire:Interface:Port"
	typeLink = "PipeWire:Interface:Link"
)

func objType(o map[string]any) string { s, _ := o["type"].(string); return s }
func objInfo(o map[string]any) map[string]any {
	m, _ := o["info"].(map[string]any)
	return m
}
func objProps(o map[string]any) map[string]any {
	m, _ := objInfo(o)["props"].(map[string]any)
	return m
}
func objID(o map[string]any) (int64, bool) { return asID(o["id"]) }
func str(m map[string]any, k string) string {
	s, _ := m[k].(string)
	return s
}

// decodeDump decodes one JSON document into a Dump; ok is false when it is
// not a JSON array.
func decodeValue(dec *json.Decoder) (any, error) {
	var v any
	if err := dec.Decode(&v); err != nil {
		return nil, err
	}
	return normalize(v), nil
}

// toDump keeps one entry per array element; an element that is not an
// object becomes a nil map, which every lookup reads as empty (Python would
// raise on it).
func toDump(v any) (Dump, bool) {
	arr, ok := v.([]any)
	if !ok {
		return nil, false
	}
	d := make(Dump, 0, len(arr))
	for _, e := range arr {
		m, _ := e.(map[string]any)
		d = append(d, m)
	}
	return d, true
}

// ParseDump is json.loads of pw-dump output, falling back to
// ParsePwDumpOutput for concatenated documents. ok is false when nothing
// usable was found.
func ParseDump(text []byte) (Dump, bool) {
	dec := json.NewDecoder(bytes.NewReader(text))
	dec.UseNumber()
	v, err := decodeValue(dec)
	if err == nil {
		// json.loads rejects trailing data.
		if _, err2 := dec.Token(); err2 == io.EOF {
			if obj, ok := v.(map[string]any); ok {
				// json.loads hands back the object; iterating it yields its
				// keys, none of which is a graph object.
				return make(Dump, len(obj)), true
			}
			return toDump(v)
		}
	}
	return ParsePwDumpOutput(text)
}

// ParsePwDumpOutput is _parse_pw_dump_output: walk every concatenated JSON
// document and return the largest array.
func ParsePwDumpOutput(text []byte) (Dump, bool) {
	var best Dump
	found := false
	rest := text
	for {
		rest = bytes.TrimLeft(rest, " \t\r\n")
		if len(rest) == 0 {
			break
		}
		dec := json.NewDecoder(bytes.NewReader(rest))
		dec.UseNumber()
		v, err := decodeValue(dec)
		if err != nil {
			break
		}
		if d, ok := toDump(v); ok && (!found || len(d) > len(best)) {
			best, found = d, true
		}
		rest = rest[dec.InputOffset():]
	}
	return best, found
}

// PwDumpOrNone runs pw-dump; ok is false when the graph could not be read.
func (t *Tools) PwDumpOrNone() (Dump, bool) {
	r, err := t.run(3, nil, "pw-dump")
	if err != nil {
		t.log().Warn("pw-dump failed", "err", err)
		return nil, false
	}
	d, ok := ParseDump(r.Stdout)
	if !ok {
		t.log().Warn("pw-dump failed: unparseable output")
	}
	return d, ok
}

// PwDump is PwDumpOrNone with an unreadable graph flattened to empty.
func (t *Tools) PwDump() Dump {
	d, _ := t.PwDumpOrNone()
	if d == nil {
		d = Dump{}
	}
	return d
}

// nodeIndex is _index_nodes_by_name: every Node id per node.name.
type nodeIndex map[string][]int64

func indexNodesByName(data Dump) nodeIndex {
	idx := nodeIndex{}
	for _, o := range data {
		if !strings.HasSuffix(objType(o), "Node") {
			continue
		}
		name := str(objProps(o), "node.name")
		if name != "" {
			id, _ := objID(o)
			idx[name] = append(idx[name], id)
		}
	}
	return idx
}

// resolveUnique is _resolve_unique_node_id: ok only for exactly one node.
func (t *Tools) resolveUnique(idx nodeIndex, name, caller string) (int64, bool) {
	ids := idx[name]
	if len(ids) > 1 {
		s := append([]int64(nil), ids...)
		sort.Slice(s, func(i, j int) bool { return s[i] < s[j] })
		t.log().Error(caller+": refusing to link: duplicate node.name in the graph", "name", name, "ids", s)
		return 0, false
	}
	if len(ids) == 0 {
		return 0, false
	}
	return ids[0], true
}

// ResolveUniqueNodeID resolves name to exactly one node id in data.
func ResolveUniqueNodeID(data Dump, name string) (int64, bool) {
	ids := indexNodesByName(data)[name]
	if len(ids) != 1 {
		return 0, false
	}
	return ids[0], true
}

// Ports is an insertion-ordered audio.channel -> port id map (a Python dict).
type Ports struct {
	Keys []string
	IDs  map[string]int64
}

func (p *Ports) set(k string, v int64) {
	if p.IDs == nil {
		p.IDs = map[string]int64{}
	}
	if _, ok := p.IDs[k]; !ok {
		p.Keys = append(p.Keys, k)
	}
	p.IDs[k] = v
}

func (p Ports) Len() int { return len(p.Keys) }

// NodePorts is _node_ports: audio.channel -> port id for node's ports in
// direction ("in"/"out"), skipping ports with no channel or "UNK".
func NodePorts(data Dump, nodeID int64, direction string) Ports {
	var p Ports
	for _, o := range data {
		if !strings.HasSuffix(objType(o), "Port") {
			continue
		}
		props := objProps(o)
		if id, ok := asID(props["node.id"]); !ok || id != nodeID {
			continue
		}
		if d, ok := props["port.direction"].(string); !ok || d != direction {
			continue
		}
		ch := str(props, "audio.channel")
		if ch == "" || ch == "UNK" {
			continue
		}
		id, _ := objID(o)
		p.set(ch, id)
	}
	return p
}

// PwNodeExists reports whether a node named name is in data.
func PwNodeExists(name string, data Dump) bool {
	for _, o := range data {
		if !strings.HasSuffix(objType(o), "Node") {
			continue
		}
		if v, ok := objProps(o)["node.name"].(string); ok && v == name {
			return true
		}
	}
	return false
}

// NodeInputChannelCount is node_input_channel_count; ok false for unknown.
func (t *Tools) NodeInputChannelCount(name string, data Dump) (int, bool) {
	t.init()
	if data == nil {
		data = t.PwDump()
	}
	id, ok := t.resolveUnique(indexNodesByName(data), name, "node_input_channel_count")
	if !ok {
		return 0, false
	}
	n := NodePorts(data, id, "in").Len()
	return n, n > 0
}

// SinkHasMultichannelStream is sink_has_multichannel_stream.
func (t *Tools) SinkHasMultichannelStream(sinkName string, data Dump) bool {
	t.init()
	if data == nil {
		data = t.PwDump()
	}
	sinkID, ok := t.resolveUnique(indexNodesByName(data), sinkName, "sink_has_multichannel_stream")
	if !ok {
		return false
	}
	sources := map[string]bool{}
	for _, o := range data {
		if !strings.HasSuffix(objType(o), "Link") {
			continue
		}
		if id, ok := asID(objInfo(o)["input-node-id"]); ok && id == sinkID {
			sources[idKey(objInfo(o)["output-node-id"])] = true
		}
	}
	for _, o := range data {
		if !sources[idKey(o["id"])] {
			continue
		}
		params, _ := objInfo(o)["params"].(map[string]any)
		fmts, _ := params["Format"].([]any)
		for _, f := range fmts {
			fm, ok := f.(map[string]any)
			if !ok {
				continue
			}
			if ch, ok := asNum(fm["channels"]); ok && ch > 2 {
				return true
			}
		}
	}
	return false
}

// idKey is a hashable stand-in for a Python value used as a set member.
func idKey(v any) string {
	if id, ok := asID(v); ok {
		if _, isBool := v.(bool); !isBool {
			return "i" + strconv.FormatInt(id, 10)
		}
	}
	if v == nil {
		return "None"
	}
	return "s" + pyStr(v)
}

func asNum(v any) (float64, bool) {
	switch x := v.(type) {
	case int64:
		return float64(x), true
	case float64:
		return x, true
	}
	return 0, false
}

// IsAsmInternalStream reports whether nodeName is one of ASM's own chain
// nodes (or a SteamOS device loopback), never an application.
func IsAsmInternalStream(nodeName string) bool {
	for _, p := range []string{"effect_output.", "effect_input.", ClipStreamPrefix,
		"alsa_loopback_stream.", "alsa_loopback_device."} {
		if strings.HasPrefix(nodeName, p) {
			return true
		}
	}
	switch nodeName {
	case "Arctis_Game_sink_out", "Arctis_Chat_sink_out", "Arctis_Media_sink_out", "Arctis_Aux_sink_out":
		return true
	}
	return false
}

// ClipStreamPrefix is the node.name prefix of the clip recorder's streams.
const ClipStreamPrefix = "asm-clip-"

// NativeStream is one entry of get_native_streams.
type NativeStream struct {
	ID       int64          `json:"id"`
	AppName  string         `json:"app_name"`
	PID      string         `json:"pid"`
	Props    map[string]any `json:"props"`
	SinkName *string        `json:"sink_name"`
	SinkID   *int64         `json:"sink_id"`
}

// GetNativeStreams is get_native_streams: native (non pipewire-pulse)
// output streams and the sink each is linked to.
func (t *Tools) GetNativeStreams(data Dump) []NativeStream {
	if data == nil {
		data = t.PwDump()
	}
	return NativeStreams(data)
}

// NativeStreams is the pure part of GetNativeStreams.
func NativeStreams(data Dump) []NativeStream {
	sinks := map[string]string{}
	var order []string
	streams := map[string]*NativeStream{}
	for _, o := range data {
		props := objProps(o)
		oidV := any(int64(-1))
		if v, ok := o["id"]; ok {
			oidV = v
		}
		mc := props["media.class"]
		if mc == "Audio/Sink" {
			n, _ := props["node.name"].(string)
			sinks[idKey(oidV)] = n
		}
		if mc == "Stream/Output/Audio" {
			if props["client.api"] == "pipewire-pulse" {
				continue
			}
			if IsAsmInternalStream(str(props, "node.name")) {
				continue
			}
			var app any
			for _, k := range []string{"application.name", "application.process.binary", "node.name"} {
				if pyTruthy(props[k]) {
					app = props[k]
					break
				}
			}
			if app == nil {
				continue
			}
			pid := any("0")
			if v, ok := props["application.process.id"]; ok {
				pid = v
			}
			id, _ := asID(oidV)
			k := idKey(oidV)
			if _, seen := streams[k]; !seen {
				order = append(order, k)
			}
			streams[k] = &NativeStream{ID: id, AppName: pyStr(app), PID: pyStr(pid), Props: props}
		}
	}
	for _, o := range data {
		if objType(o) != typeLink {
			continue
		}
		info := objInfo(o)
		src, dst := any(int64(-1)), any(int64(-1))
		if v, ok := info["output-node-id"]; ok {
			src = v
		}
		if v, ok := info["input-node-id"]; ok {
			dst = v
		}
		s, ok := streams[idKey(src)]
		name, ok2 := sinks[idKey(dst)]
		if ok && ok2 {
			n := name
			id, _ := asID(dst)
			s.SinkName, s.SinkID = &n, &id
		}
	}
	out := make([]NativeStream, 0, len(order))
	for _, k := range order {
		out = append(out, *streams[k])
	}
	return out
}

var channelSinks = map[string]string{
	"Arctis_Game": "game", "Arctis_Chat": "chat", "Arctis_Media": "media",
	"Arctis_Aux": "aux", "effect_input.sonar-output-eq": "output",
}

// PlayingChannels is playing_channels: the ASM channels a running app
// stream is linked into. ok false when the graph could not be read.
func (t *Tools) PlayingChannels(data Dump) (map[string]bool, bool) {
	if data == nil {
		d, ok := t.PwDumpOrNone()
		if !ok {
			return nil, false
		}
		data = d
	}
	return PlayingChannelsOf(data), true
}

// PlayingChannelsOf is the pure part of PlayingChannels.
func PlayingChannelsOf(data Dump) map[string]bool {
	sinks := map[string]string{}
	running := map[string]bool{}
	for _, o := range data {
		if objType(o) != typeNode {
			continue
		}
		info := objInfo(o)
		props := objProps(o)
		mc := str(props, "media.class")
		name := str(props, "node.name")
		oid := any(int64(-1))
		if v, ok := o["id"]; ok {
			oid = v
		}
		if ch, ok := channelSinks[name]; mc == "Audio/Sink" && ok {
			sinks[idKey(oid)] = ch
		} else if mc == "Audio/Sink" && IsExternalOutputSink(Sink{Name: name, Props: stringProps(props)}, false) {
			sinks[idKey(oid)] = "output"
		} else if mc == "Stream/Output/Audio" && info["state"] == "running" && !IsAsmInternalStream(name) {
			running[idKey(oid)] = true
		}
	}
	channels := map[string]bool{}
	for _, o := range data {
		if objType(o) != typeLink {
			continue
		}
		info := objInfo(o)
		if running[idKey(info["output-node-id"])] {
			if ch := sinks[idKey(info["input-node-id"])]; ch != "" {
				channels[ch] = true
			}
		}
	}
	return channels
}

// stringProps keeps the string-valued properties (pw-dump props hold
// numbers and bools too; the predicates fed with them only read strings).
func stringProps(m map[string]any) map[string]string {
	out := make(map[string]string, len(m))
	for k, v := range m {
		if s, ok := v.(string); ok {
			out[k] = s
		}
	}
	return out
}

// LoopbackLinkTarget is loopback_link_target: node.name of the node the
// playback node playbackName is linked into ("" when none or ambiguous).
func (t *Tools) LoopbackLinkTarget(playbackName string, data Dump) (string, bool) {
	t.init()
	if data == nil {
		data = t.PwDump()
	}
	names := map[string]string{}
	for _, o := range data {
		if !strings.HasSuffix(objType(o), "Node") {
			continue
		}
		if n := str(objProps(o), "node.name"); n != "" {
			names[idKey(o["id"])] = n
		}
	}
	pid, ok := t.resolveUnique(indexNodesByName(data), playbackName, "loopback_link_target")
	if !ok {
		return "", false
	}
	for _, o := range data {
		if !strings.HasSuffix(objType(o), "Link") {
			continue
		}
		props := objProps(o)
		out, in := props["link.output.node"], props["link.input.node"]
		if out == nil || in == nil {
			continue
		}
		if id, ok := asID(out); ok && id == pid {
			n, ok := names[idKey(in)]
			return n, ok
		}
	}
	return "", false
}

// NodeCandidates is node_candidates: (name, nick) of the Audio/Sink nodes.
func NodeCandidates(data Dump) [][2]string {
	var out [][2]string
	for _, o := range data {
		props := objProps(o)
		if props["media.class"] == "Audio/Sink" && pyTruthy(props["node.name"]) {
			out = append(out, [2]string{pyStr(props["node.name"]), str(props, "node.nick")})
		}
	}
	return out
}
