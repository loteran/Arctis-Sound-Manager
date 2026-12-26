package bugreport

import (
	"fmt"
	"sort"
	"strings"
	"time"

	"github.com/loteran/arctis-sound-manager/go/internal/pwconf"
	"github.com/loteran/arctis-sound-manager/go/internal/pyfmt"
)

var arctisPatterns = []string{"arctis", "1038", "steelseries"}

// Node names ASM creates or drives (_ASM_NODE_FRAGMENTS).
var asmNodeFragments = []string{"Arctis_", "sonar-", "virtual-surround", "effect_input", "effect_output"}

// A real device is never one of ours (_DEVICE_PREFIXES).
var devicePrefixes = []string{"alsa_output.", "alsa_input.", "bluez_output.", "bluez_input."}

// _ROUTING_PROPS.
var routingProps = []string{"target.object", "node.target", "node.passive", "node.pause-on-idle", "node.linger", "node.autoconnect"}

// IsAsmNode is _is_asm_node.
func IsAsmNode(name string) bool {
	for _, p := range devicePrefixes {
		if strings.HasPrefix(name, p) {
			return false
		}
	}
	for _, f := range asmNodeFragments {
		if strings.Contains(name, f) {
			return true
		}
	}
	return false
}

// pwObjects is _pw_objects: the parsed pw-dump, or nil.
func (s *Sys) pwObjects() []any {
	if _, ok := s.which("pw-dump"); !ok {
		return nil
	}
	return ParsePwDump(s.runOut([]string{"pw-dump"}, 8*time.Second))
}

// ParsePwDump is json.loads(raw) when it is a list, else nil.
func ParsePwDump(raw string) []any {
	v, err := pwconf.JSONLoads(raw)
	if err != nil {
		return nil
	}
	l, ok := v.([]any)
	if !ok {
		return nil
	}
	if l == nil {
		l = []any{}
	}
	return l
}

func obj(v any) *pwconf.Object {
	o, _ := v.(*pwconf.Object)
	return o
}

// get is d.get(k, def); or is `a or b`.
func get(o *pwconf.Object, k string, def any) any { return o.Get(k, def) }

func or(a, b any) any {
	if pwconf.Truthy(a) {
		return a
	}
	return b
}

// infoProps is (obj.get('info') or {}), (info.get('props') or {}).
func infoProps(o *pwconf.Object) (*pwconf.Object, *pwconf.Object) {
	info := obj(or(get(o, "info", nil), nil))
	props := obj(or(get(info, "props", nil), nil))
	return info, props
}

type gnode struct {
	id, state, class, name, extra string
}

// AudioGraph is _audio_graph(objects).
func AudioGraph(objects []any) string {
	if objects == nil {
		return "(pw-dump unavailable or unparseable — install pipewire-utils?)"
	}
	names := map[string]string{}
	var nodes []gnode
	for _, v := range objects {
		o := obj(v)
		if pyStr(get(o, "type", nil)) != "PipeWire:Interface:Node" || o == nil {
			continue
		}
		info, props := infoProps(o)
		name := pyStr(or(get(props, "node.name", nil), get(props, "device.name", "?")))
		id := pyStr(get(o, "id", pwconf.Int("-1")))
		names[id] = name
		mclass := pyStr(get(props, "media.class", ""))
		if !strings.Contains(mclass, "Audio") {
			continue
		}
		extra := ""
		wanted := []string{"target.object", "node.target"}
		if IsAsmNode(name) {
			wanted = routingProps
		}
		var kept []string
		for _, k := range wanted {
			if v, ok := propsGet(props, k); ok {
				kept = append(kept, k+"="+pyStr(v))
			}
		}
		if owner, ok := propsGet(props, "client.id"); ok && owner != nil {
			kept = append(kept, "client.id="+pyStr(owner))
		}
		if len(kept) > 0 {
			app := get(props, "application.name", nil)
			label := ""
			if pwconf.Truthy(app) && !IsAsmNode(name) {
				label = "app=" + pyStr(app) + " "
			}
			extra = "  [" + label + strings.Join(kept, " ") + "]"
		}
		nodes = append(nodes, gnode{id, pyStr(get(info, "state", "?")), mclass, name, extra})
	}

	type glink struct{ id, state, src, dst string }
	var links []glink
	for _, v := range objects {
		o := obj(v)
		if o == nil || pyStr(get(o, "type", nil)) != "PipeWire:Interface:Link" {
			continue
		}
		info := obj(or(get(o, "info", nil), nil))
		lookup := func(k string) string {
			if n, ok := names[pyStr(get(info, k, nil))]; ok {
				return n
			}
			return "?"
		}
		links = append(links, glink{pyStr(get(o, "id", pwconf.Int("-1"))), pyStr(get(info, "state", "?")), lookup("output-node-id"), lookup("input-node-id")})
	}

	dupes := map[string][]string{}
	for _, n := range nodes {
		if IsAsmNode(n.name) || strings.Contains(n.class, "Sink") || strings.Contains(n.class, "Source") {
			dupes[n.name] = append(dupes[n.name], n.id)
		}
	}
	var dupNames []string
	for n, ids := range dupes {
		if len(ids) > 1 {
			dupNames = append(dupNames, n)
		}
	}
	sort.Strings(dupNames)

	var out []string
	if len(dupNames) > 0 {
		out = append(out, "-- ⚠️ DUPLICATE NODE NAMES (every route through these is ambiguous) --")
		for _, name := range dupNames {
			ids := append([]string(nil), dupes[name]...)
			sortIDs(ids)
			out = append(out, fmt.Sprintf("       %s  ->  ids %s", name, strings.Join(ids, ", ")))
		}
		out = append(out,
			"       Cross-reference client.id below: one owning process per",
			"       copy means the same config is loaded twice (a second",
			"       filter-chain instance, or filters loaded by the pipewire",
			"       daemon itself on top of filter-chain.service).",
			"")
	}

	out = append(out, "-- audio nodes (id, state, class, name) --")
	if len(nodes) > 0 {
		sort.SliceStable(nodes, func(i, j int) bool { return nodes[i].name < nodes[j].name })
		for _, n := range nodes {
			mark := ""
			if IsAsmNode(n.name) {
				mark = " <-- ASM"
			}
			out = append(out, rjust(n.id, 6)+"  "+ljust(n.state, 10)+" "+ljust(n.class, 22)+" "+n.name+mark+n.extra)
		}
	} else {
		out = append(out, "(no audio nodes — PipeWire sees no audio devices at all)")
	}
	out = append(out, "", "-- links (id, state, source -> destination) --")
	if len(links) > 0 {
		sort.SliceStable(links, func(i, j int) bool {
			if links[i].dst != links[j].dst {
				return links[i].dst < links[j].dst
			}
			return links[i].src < links[j].src
		})
		for _, l := range links {
			out = append(out, rjust(l.id, 6)+"  "+ljust(l.state, 10)+" "+l.src+"  ->  "+l.dst)
		}
	} else {
		out = append(out, "(no links — nothing is connected to anything)")
	}
	return strings.Join(out, "\n")
}

func propsGet(o *pwconf.Object, k string) (any, bool) {
	if o == nil {
		return nil, false
	}
	v, ok := o.M[k]
	return v, ok
}

// sortIDs sorts numeric ids numerically (they are ints in Python).
func sortIDs(ids []string) {
	sort.SliceStable(ids, func(i, j int) bool {
		a, aok := pyInt(ids[i])
		b, bok := pyInt(ids[j])
		if aok && bok {
			return a < b
		}
		return ids[i] < ids[j]
	})
}

// PwClients is _pw_clients(objects).
func PwClients(objects []any) string {
	if objects == nil {
		return "(pw-dump unavailable)"
	}
	var rows []string
	for _, v := range objects {
		o := obj(v)
		if o == nil || pyStr(get(o, "type", nil)) != "PipeWire:Interface:Client" {
			continue
		}
		_, props := infoProps(o)
		var sec []string
		if props != nil {
			for _, k := range props.Keys {
				if strings.HasPrefix(k, "pipewire.sec.") {
					sec = append(sec, k+"="+pyStr(props.M[k]))
				}
			}
		}
		row := rjust(pyStr(get(o, "id", pwconf.Int("-1"))), 6) + "  " +
			"access=" + ljust(pyStr(get(props, "pipewire.access", "?")), 14) + " " +
			pyStr(or(get(props, "application.process.binary", nil), get(props, "application.name", "?")))
		if len(sec) > 0 {
			row += "  [" + strings.Join(sec, " ") + "]"
		}
		rows = append(rows, row)
	}
	if len(rows) == 0 {
		return "(no clients — pw-dump returned none)"
	}
	sort.Strings(rows)
	return strings.Join(rows, "\n")
}

// arctisPwNodes is _arctis_pw_nodes(objects).
func (s *Sys) arctisPwNodes(objects []any) string {
	if objects == nil {
		objects = s.pwObjects()
	}
	if objects != nil {
		return ArctisNodes(objects)
	}
	raw := s.runOut([]string{"pactl", "list", "sinks"}, 5*time.Second)
	var kept []string
	for _, b := range splitSinkBlocks(raw) {
		lb := strings.ToLower(b)
		for _, p := range arctisPatterns {
			if strings.Contains(lb, p) {
				kept = append(kept, b)
				break
			}
		}
	}
	return strip(strings.Join(kept, "\n"))
}

// splitSinkBlocks is re.split(r'\n(?=Sink #)', raw).
func splitSinkBlocks(raw string) []string {
	var out []string
	for {
		i := strings.Index(raw, "\nSink #")
		if i < 0 {
			return append(out, raw)
		}
		out = append(out, raw[:i])
		raw = raw[i+1:]
	}
}

// ArctisNodes is the pw-dump half of _arctis_pw_nodes.
func ArctisNodes(objects []any) string {
	var lines []string
	for _, v := range objects {
		blob := strings.ToLower(dumpsCompact(v))
		match := false
		for _, p := range arctisPatterns {
			if strings.Contains(blob, p) {
				match = true
				break
			}
		}
		if !match {
			continue
		}
		o := obj(v)
		info, props := infoProps(o)
		lines = append(lines, fmt.Sprintf("id=%s state=%s name=%s class=%s desc=%s",
			pyStr(get(o, "id", nil)),
			pyStr(get(info, "state", "?")),
			pyStr(or(get(props, "node.name", nil), get(props, "device.name", "?"))),
			pyStr(get(props, "media.class", "?")),
			pyStr(or(get(props, "node.description", nil), get(props, "device.description", "")))))
	}
	return strings.Join(lines, "\n")
}

// dumpsCompact is json.dumps(v) (ensure_ascii, ", "/": " separators).
func dumpsCompact(v any) string {
	switch x := v.(type) {
	case nil:
		return "null"
	case bool:
		if x {
			return "true"
		}
		return "false"
	case pwconf.Int:
		return pyRepr(x)
	case float64:
		return pyfmt.Dumps(x)
	case string:
		return pyfmt.JSONString(x)
	case []any:
		parts := make([]string, len(x))
		for i, e := range x {
			parts[i] = dumpsCompact(e)
		}
		return "[" + strings.Join(parts, ", ") + "]"
	case *pwconf.Object:
		parts := make([]string, 0, x.Len())
		for _, k := range x.Keys {
			parts = append(parts, pyfmt.JSONString(k)+": "+dumpsCompact(x.M[k]))
		}
		return "{" + strings.Join(parts, ", ") + "}"
	}
	return pyfmt.Dumps(v)
}
