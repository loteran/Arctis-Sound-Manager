package pw

import (
	"fmt"
	"regexp"
	"sort"
	"strconv"
	"strings"
)

const (
	linkDenied   = "not permitted"
	linkNotFound = "no such file or directory"
	linkExists   = "file exists"
	// PermRepairRetryS is how often a refused pair/node may be repaired.
	PermRepairRetryS = 60.0
	// PwPermRWXML is PW_PERM_RWXML in octal, as pw-cli parses it.
	PwPermRWXML = "0730"
	// SonarOutputNode is the Sonar Output chain's playback node.
	SonarOutputNode = "effect_output.sonar-output-eq"
)

var asmOwnedNodes = []string{"Arctis_", "effect_input.sonar-", "effect_output.sonar-",
	"effect_input.virtual-surround", "effect_output.virtual-surround"}

func asmOwned(name string) bool {
	for _, p := range asmOwnedNodes {
		if strings.HasPrefix(name, p) {
			return true
		}
	}
	return false
}

func linkErr(r Result) string { return pyStrip(pyDecode(r.Stderr)) }

func linkExistsOK(r Result, del bool) Result {
	if !del && r.Code != 0 && strings.Contains(strings.ToLower(linkErr(r)), linkExists) {
		r.Code = 0
	}
	return r
}

// PwLink is _pw_link: `pw-link [-d] OUT IN`, retried through the host on
// ENOENT inside a container (#181). err is a Python exception escaping.
func (t *Tools) PwLink(out, in string, del bool) (Result, error) {
	t.init()
	argv := []string{"pw-link"}
	if del {
		argv = append(argv, "-d")
	}
	argv = append(argv, out, in)
	prefix := t.HostExec
	var hostArgv []string
	if len(prefix) > 0 {
		hostArgv = append(append([]string{}, prefix...), argv...)
		if t.PipewireConfigName != "" {
			hostArgv = append(append(append([]string{}, prefix...), "env",
				"PIPEWIRE_CONFIG_NAME="+t.PipewireConfigName), argv...)
		}
	}
	if len(prefix) > 0 && t.hostLinkWorks {
		r, err := t.run(3, nil, hostArgv...)
		if err != nil {
			return r, err
		}
		return linkExistsOK(r, del), nil
	}
	r, err := t.run(3, nil, argv...)
	if err != nil {
		return r, err
	}
	r = linkExistsOK(r, del)
	if len(prefix) == 0 || !strings.Contains(strings.ToLower(linkErr(r)), linkNotFound) {
		return r, nil
	}
	pair := [2]string{out, in}
	if !t.hostLinkLogged[pair] {
		t.hostLinkLogged[pair] = true
		t.log().Warn("pw-link inside the container could not see the ports; linked from the host instead (#181)", "out", out, "in", in)
	}
	h, err := t.run(3, nil, hostArgv...)
	if err != nil {
		return r, nil
	}
	h = linkExistsOK(h, del)
	if h.Code == 0 && !strings.Contains(strings.ToLower(linkErr(h)), linkNotFound) {
		t.hostLinkWorks = true
		return h, nil
	}
	if h.Code == 0 {
		h.Code = 1
	}
	return h, nil
}

// nodeOwner is _node_owner: (client id, node name); hasOwner false when the
// daemon owns the node or it is unknown.
func nodeOwner(nodeID int64, data Dump) (string, bool, string) {
	for _, o := range data {
		if objType(o) != typeNode {
			continue
		}
		if id, ok := objID(o); !ok || id != nodeID {
			continue
		}
		props := objProps(o)
		owner, has := props["client.id"]
		name := str(props, "node.name")
		if !has || owner == nil {
			return "", false, name
		}
		return pyStr(owner), true, name
	}
	return "", false, ""
}

func portOwner(portID int64, data Dump) (string, bool, string) {
	for _, o := range data {
		if objType(o) != typePort {
			continue
		}
		if id, ok := objID(o); !ok || id != portID {
			continue
		}
		v := objProps(o)["node.id"]
		if v == nil {
			return "", false, ""
		}
		n, ok := pyInt(v)
		if !ok {
			return "", false, ""
		}
		return nodeOwner(n, data)
	}
	return "", false, ""
}

func portNodeID(portID int64, data Dump) (int64, bool) {
	for _, o := range data {
		if objType(o) == typePort {
			if id, ok := objID(o); ok && id == portID {
				v, has := objProps(o)["node.id"]
				if !has {
					return 0, false
				}
				return pyInt(v)
			}
		}
	}
	return 0, false
}

// GrantLinkPermissions is grant_link_permissions (#181): raise the ASM-owned
// clients at both ends of a refused link to rwxml. True when the caller
// should retry the link.
func (t *Tools) GrantLinkPermissions(outPort, inPort int64) bool {
	t.init()
	key := [2]int64{outPort, inPort}
	now := t.Clock.Monotonic()
	if last, ok := t.permRepair[key]; ok && now-last < PermRepairRetryS {
		return false
	}
	t.permRepair[key] = now
	if !t.Run.LookPath("pw-cli") {
		return false
	}
	data := t.PwDump()
	owners := map[string]bool{}
	for _, p := range []int64{outPort, inPort} {
		owner, has, name := portOwner(p, data)
		if !has {
			continue
		}
		if !asmOwned(name) {
			continue
		}
		owners[owner] = true
	}
	if len(owners) == 0 {
		return false
	}
	var objects []int64
	if id, ok := portNodeID(outPort, data); ok {
		objects = append(objects, id)
	}
	if id, ok := portNodeID(inPort, data); ok {
		objects = append(objects, id)
	}
	objects = append(objects, outPort, inPort)
	granted := t.grantOwnersRWXML(owners, "link", objects)
	if granted {
		t.log().Warn("Link was refused by PipeWire; granted link permission and retrying (#181)")
	}
	return granted
}

var pwCliRegistryRace = regexp.MustCompile(`\bno global \d+|\bunknown resource \d+ op:`)
var pwCliPermLine = regexp.MustCompile(`^\s*(default|\d+):\s*([rwxml-]{5})\s*$`)

// ParsePermissions parses `pw-cli get-permissions` output.
func ParsePermissions(stdout string) map[string]string {
	perms := map[string]string{}
	for _, line := range pySplitlines(stdout) {
		if m := pwCliPermLine.FindStringSubmatch(line); m != nil {
			perms[m[1]] = m[2]
		}
	}
	return perms
}

func (t *Tools) readPermissions(owner string) map[string]string {
	r, err := t.run(5, nil, "pw-cli", "--", "get-permissions", owner)
	if err != nil {
		return map[string]string{}
	}
	return ParsePermissions(pyDecode(r.Stdout))
}

func (t *Tools) grantTookEffect(owner string, objects []int64) bool {
	perms := t.readPermissions(owner)
	if len(perms) == 0 {
		return true
	}
	keys := []string{"default"}
	if len(objects) > 0 {
		keys = keys[:0]
		for _, o := range objects {
			keys = append(keys, itoa(o))
		}
	}
	var missing []string
	for _, k := range keys {
		p, ok := perms[k]
		if !ok {
			p = perms["default"]
		}
		if !strings.Contains(p, "r") {
			missing = append(missing, k)
		}
	}
	if len(missing) > 0 {
		t.log().Warn("Permission grant did not take effect (#181)", "client", owner, "objects", missing)
		return false
	}
	return true
}

func filteredErr(r Result) string {
	var lines []string
	for _, l := range pySplitlines(pyDecode(r.Stderr)) {
		if pyStrip(l) != "" && !pwCliRegistryRace.MatchString(l) {
			lines = append(lines, l)
		}
	}
	return strings.Join(lines, "\n")
}

func dedupe(ids []int64) []int64 {
	seen := map[int64]bool{}
	var out []int64
	for _, i := range ids {
		if !seen[i] {
			seen[i] = true
			out = append(out, i)
		}
	}
	return out
}

func (t *Tools) grantOwnersRWXML(owners map[string]bool, context string, objects []int64) bool {
	sorted := make([]string, 0, len(owners))
	for o := range owners {
		sorted = append(sorted, o)
	}
	sort.Strings(sorted)
	objs := dedupe(objects)
	granted := false
	for _, owner := range sorted {
		ownerGranted := false
		r, err := t.run(5, nil, "pw-cli", "--", "permissions", owner, "-1", PwPermRWXML)
		if err != nil {
			t.log().Warn("could not grant permissions", "context", context, "client", owner, "err", err)
			continue
		}
		if r.Code == 0 && filteredErr(r) == "" {
			ownerGranted = true
		}
		for _, id := range objs {
			r, err := t.run(5, nil, "pw-cli", "--", "permissions", owner, itoa(id), PwPermRWXML)
			if err != nil {
				continue
			}
			if r.Code == 0 && filteredErr(r) == "" {
				ownerGranted = true
			}
		}
		if ownerGranted && t.grantTookEffect(owner, objs) {
			granted = true
		}
	}
	return granted
}

// GrantPropsPermissions is grant_props_permissions (#181), for a refused
// set-param on nodeName. data nil runs pw-dump.
func (t *Tools) GrantPropsPermissions(nodeName string, data Dump) bool {
	t.init()
	now := t.Clock.Monotonic()
	if last, ok := t.permRepairProps[nodeName]; ok && now-last < PermRepairRetryS {
		return false
	}
	t.permRepairProps[nodeName] = now
	if !t.Run.LookPath("pw-cli") {
		return false
	}
	if data == nil {
		data = t.PwDump()
	}
	if !asmOwned(nodeName) {
		return false
	}
	var nodeID int64
	found := false
	for _, o := range data {
		if objType(o) != typeNode {
			continue
		}
		if v, ok := objProps(o)["node.name"].(string); ok && v == nodeName {
			nodeID, _ = objID(o)
			found = true
			break
		}
	}
	if !found {
		return false
	}
	owner, has, _ := nodeOwner(nodeID, data)
	if !has {
		return false
	}
	granted := t.grantOwnersRWXML(map[string]bool{owner: true}, "props", []int64{nodeID})
	if granted {
		t.log().Warn("set-param was refused by PipeWire; granted permission and retrying (#181)", "node", nodeName, "client", owner)
	}
	return granted
}

// ApplyForceQuantum is apply_force_quantum: clock.force-quantum, 0 releases.
func (t *Tools) ApplyForceQuantum(quantum int) bool {
	if !t.Run.LookPath("pw-metadata") {
		return false
	}
	r, err := t.run(5, nil, "pw-metadata", "-n", "settings", "0", "clock.force-quantum", strconv.Itoa(quantum))
	if err != nil {
		t.log().Warn("Could not set clock.force-quantum", "quantum", quantum, "err", err)
		return false
	}
	if r.Code != 0 {
		t.log().Warn("pw-metadata clock.force-quantum failed", "quantum", quantum, "stderr", pyStrip(pyDecode(r.Stderr)))
		return false
	}
	return true
}

// ParseXrunCounts parses `pw-top -b -n 1` output: ERR column per node whose
// name contains one of fragments.
func ParseXrunCounts(stdout string, fragments []string) map[string]int64 {
	counts := map[string]int64{}
	for _, line := range pySplitlines(stdout) {
		f := pySplit(line)
		if len(f) < 10 {
			continue
		}
		name := f[len(f)-1]
		match := false
		for _, frag := range fragments {
			if strings.Contains(name, frag) {
				match = true
				break
			}
		}
		if !match {
			continue
		}
		if n, ok := pyParseInt(f[8], 10); ok {
			counts[name] = n
		}
	}
	return counts
}

// GetXrunCounts is get_xrun_counts; empty means "no information".
func (t *Tools) GetXrunCounts(fragments []string) map[string]int64 {
	if !t.Run.LookPath("pw-top") {
		return map[string]int64{}
	}
	r, err := t.run(10, nil, "pw-top", "-b", "-n", "1")
	if err != nil || r.Code != 0 {
		return map[string]int64{}
	}
	return ParseXrunCounts(pyDecode(r.Stdout), fragments)
}

// QuiesceFilterChain is quiesce_filter_chain: destroy every link touching
// an effect_input./effect_output. node. Returns how many.
func (t *Tools) QuiesceFilterChain() int {
	data := t.PwDump()
	if len(data) == 0 {
		return 0
	}
	fc := map[string]bool{}
	for _, o := range data {
		if objType(o) != typeNode {
			continue
		}
		n := pyStr(objProps(o)["node.name"])
		if _, has := objProps(o)["node.name"]; !has {
			n = ""
		}
		if strings.HasPrefix(n, "effect_input.") || strings.HasPrefix(n, "effect_output.") {
			fc[idKey(o["id"])] = true
		}
	}
	if len(fc) == 0 {
		return 0
	}
	destroyed := 0
	for _, o := range data {
		if objType(o) != typeLink {
			continue
		}
		info := objInfo(o)
		if fc[idKey(info["output-node-id"])] || fc[idKey(info["input-node-id"])] {
			if _, err := t.run(2, nil, "pw-cli", "destroy", pyStr(o["id"])); err == nil {
				destroyed++
			}
		}
	}
	return destroyed
}

// UnlinkLastHopInto is unlink_last_hop_into (#180): destroy every link
// whose input node is one of targetNames. data nil runs pw-dump.
func (t *Tools) UnlinkLastHopInto(targetNames []string, data Dump) int {
	if data == nil {
		data = t.PwDump()
	}
	if len(data) == 0 {
		return 0
	}
	targets := map[string]bool{}
	for _, n := range targetNames {
		if n != "" {
			targets[n] = true
		}
	}
	if len(targets) == 0 {
		return 0
	}
	ids := map[string]bool{}
	for _, o := range data {
		if objType(o) == typeNode {
			if n, ok := objProps(o)["node.name"].(string); ok && targets[n] {
				ids[idKey(o["id"])] = true
			}
		}
	}
	if len(ids) == 0 {
		return 0
	}
	destroyed := 0
	for _, o := range data {
		if objType(o) != typeLink {
			continue
		}
		if ids[idKey(objInfo(o)["input-node-id"])] {
			if _, err := t.run(2, nil, "pw-cli", "destroy", pyStr(o["id"])); err == nil {
				destroyed++
			}
		}
	}
	return destroyed
}

// Control is one filter-chain control value ("bq0:Gain" -> 6.0).
type Control struct {
	Key   string
	Value float64
}

// FilterParams renders set_filter_controls' params list.
func FilterParams(controls []Control) string {
	parts := make([]string, len(controls))
	for i, c := range controls {
		parts[i] = `"` + c.Key + `" ` + pyFloatRepr(c.Value)
	}
	return strings.Join(parts, " ")
}

// SetFilterControls is set_filter_controls: one `pw-cli set-param` on the
// filter-chain node nodeName, with one permission-repair retry (#181).
func (t *Tools) SetFilterControls(nodeName string, controls []Control) bool {
	if len(controls) == 0 {
		return true
	}
	t.init()
	data := t.PwDump()
	var nodeID int64
	found := false
	for _, o := range data {
		if !strings.HasSuffix(objType(o), "Node") {
			continue
		}
		if v, ok := objProps(o)["node.name"].(string); ok && v == nodeName {
			nodeID, _ = objID(o)
			found = true
			break
		}
	}
	if !found {
		return false
	}
	params := FilterParams(controls)
	argv := []string{"pw-cli", "set-param", itoa(nodeID), "Props", "{ params = [ " + params + " ] }"}
	r, err := t.run(3, nil, argv...)
	if err != nil {
		return false
	}
	errS := pyStrip(pyDecode(r.Stderr))
	if strings.Contains(strings.ToLower(errS), linkDenied) {
		if t.GrantPropsPermissions(nodeName, data) {
			r, err = t.run(3, nil, argv...)
			if err != nil {
				return false
			}
			errS = pyStrip(pyDecode(r.Stderr))
		}
	}
	if r.Code != 0 || strings.Contains(strings.ToLower(errS), "error") {
		t.log().Warn("set_filter_controls: pw-cli set-param failed", "node", nodeName, "params", params, "err", errS)
		return false
	}
	return true
}

// SetFilterGain is set_filter_gain: one control.
func (t *Tools) SetFilterGain(nodeName, control string, value float64) bool {
	return t.SetFilterControls(nodeName, []Control{{control, value}})
}

// RelinkLoopbackPlayback is relink_loopback_playback: target.node and
// target.object metadata for the playback node.
func (t *Tools) RelinkLoopbackPlayback(playbackName, targetName string, data Dump) bool {
	t.init()
	if data == nil {
		data = t.PwDump()
	}
	idx := indexNodesByName(data)
	pid, okP := t.resolveUnique(idx, playbackName, "relink_loopback_playback")
	tid, okT := t.resolveUnique(idx, targetName, "relink_loopback_playback target")
	if !okP || !okT {
		return false
	}
	r, err := t.run(3, nil, "pw-metadata", itoa(pid), "target.node", itoa(tid))
	if err != nil || r.Code != 0 {
		return false
	}
	r, err = t.run(3, nil, "pw-metadata", itoa(pid), "target.object", targetName)
	return err == nil && r.Code == 0
}

// MoveNativeStream is move_native_stream: target.node metadata.
func (t *Tools) MoveNativeStream(streamNodeID int64, targetSinkName string, data Dump) bool {
	if data == nil {
		data = t.PwDump()
	}
	var targetID int64
	found := false
	for _, o := range data {
		props := objProps(o)
		if props["media.class"] == "Audio/Sink" && str(props, "node.name") == targetSinkName {
			targetID, _ = objID(o)
			found = true
			break
		}
	}
	if !found {
		return false
	}
	r, err := t.run(3, nil, "pw-metadata", itoa(streamNodeID), "target.node", itoa(targetID))
	return err == nil && r.Code == 0
}

var canonicalOrder = []string{"FL", "FR", "FC", "LFE", "RL", "RR", "SL", "SR", "RC", "MONO"}

// channelLess orders channel names as _channel_sort_key does.
func channelLess(a, b string) bool {
	ka, kb := channelKey(a), channelKey(b)
	if ka.rank != kb.rank {
		return ka.rank < kb.rank
	}
	if ka.n != kb.n {
		return ka.n < kb.n
	}
	return ka.s < kb.s
}

type chKey struct {
	rank int
	n    int64
	s    string
}

func channelKey(c string) chKey {
	for i, x := range canonicalOrder {
		if x == c {
			return chKey{0, int64(i), c}
		}
	}
	if strings.HasPrefix(c, "AUX") && isDigits(c[3:]) {
		n, _ := strconv.ParseInt(c[3:], 10, 64)
		return chKey{1, n, c}
	}
	return chKey{2, 0, c}
}

// isDigits is str.isdigit() for ASCII (non-empty, all 0-9).
func isDigits(s string) bool {
	if s == "" {
		return false
	}
	for _, r := range s {
		if r < '0' || r > '9' {
			return false
		}
	}
	return true
}

var surroundFold = [][2]string{{"SL", "RL"}, {"SR", "RR"}, {"RL", "SL"}, {"RR", "SR"}}

// ResolveChannelPairs is _resolve_channel_pairs: name matching (with the
// 7.1->5.1 surround fold), else positional (#129).
func ResolveChannelPairs(out, in Ports) [][2]int64 {
	if out.Len() == 0 || in.Len() == 0 {
		return nil
	}
	var pairs [][2]int64
	for _, ch := range out.Keys {
		if id, ok := in.IDs[ch]; ok {
			pairs = append(pairs, [2]int64{out.IDs[ch], id})
		}
	}
	if len(pairs) > 0 {
		for _, f := range surroundFold {
			_, inOut := out.IDs[f[0]]
			_, inIn := in.IDs[f[0]]
			_, partner := in.IDs[f[1]]
			if inOut && !inIn && partner {
				pairs = append(pairs, [2]int64{out.IDs[f[0]], in.IDs[f[1]]})
			}
		}
		return pairs
	}
	src := append([]string(nil), out.Keys...)
	dst := append([]string(nil), in.Keys...)
	sort.SliceStable(src, func(i, j int) bool { return channelLess(src[i], src[j]) })
	sort.SliceStable(dst, func(i, j int) bool { return channelLess(dst[i], dst[j]) })
	n := min(len(src), len(dst))
	for i := 0; i < n; i++ {
		pairs = append(pairs, [2]int64{out.IDs[src[i]], in.IDs[dst[i]]})
	}
	return pairs
}

// LinkOutcome is ensure_loopback_link's outcome dict.
type LinkOutcome struct {
	Created int `json:"created"`
	Total   int `json:"total"`
	Denied  int `json:"denied"`
}

type portPair struct{ out, in any }

func (p portPair) key() string { return idKey(p.out) + "|" + idKey(p.in) }

// RetargetOutput is retarget_output: relink the Sonar Output chain.
func (t *Tools) RetargetOutput(targetName string, data Dump) bool {
	if targetName == "" {
		return false
	}
	ok, _ := t.EnsureLoopbackLink(SonarOutputNode, targetName, data)
	return ok
}

// EnsureLoopbackLink is ensure_loopback_link: link playbackName's output
// ports to targetName channel-for-channel, tearing down links elsewhere.
// The outcome is nil where Python leaves the dict untouched.
func (t *Tools) EnsureLoopbackLink(playbackName, targetName string, data Dump) (bool, *LinkOutcome) {
	t.init()
	if data == nil {
		data = t.PwDump()
	}
	idx := indexNodesByName(data)
	pid, okP := t.resolveUnique(idx, playbackName, "ensure_loopback_link")
	tid, okT := t.resolveUnique(idx, targetName, "ensure_loopback_link")
	if !okP || !okT {
		return false, nil
	}
	outPorts := NodePorts(data, pid, "out")
	inPorts := NodePorts(data, tid, "in")
	if outPorts.Len() == 0 || inPorts.Len() == 0 {
		t.log().Warn("ensure_loopback_link: no matchable ports", "from", playbackName, "to", targetName)
		return false, nil
	}
	existing := map[string]bool{}
	var stray []portPair
	for _, o := range data {
		if !strings.HasSuffix(objType(o), "Link") {
			continue
		}
		props := objProps(o)
		if id, ok := asID(props["link.output.node"]); !ok || id != pid {
			continue
		}
		pair := portPair{props["link.output.port"], props["link.input.port"]}
		if id, ok := asID(props["link.input.node"]); ok && id == tid {
			existing[pair.key()] = true
		} else {
			stray = append(stray, pair)
		}
	}
	for _, p := range stray {
		if _, err := t.PwLink(pyStr(p.out), pyStr(p.in), true); err != nil {
			return false, nil
		}
	}
	pairs := ResolveChannelPairs(outPorts, inPorts)
	if len(pairs) == 0 {
		return false, nil
	}
	t.logPositional("ensure_loopback_link", playbackName, targetName, outPorts, inPorts)
	ok, linkedAny, created, denied := true, false, 0, 0
	for _, pr := range pairs {
		if existing[portPair{pr[0], pr[1]}.key()] {
			linkedAny = true
			continue
		}
		r, err := t.PwLink(itoa(pr[0]), itoa(pr[1]), false)
		if err != nil {
			return false, nil
		}
		e := linkErr(r)
		if r.Code != 0 && strings.Contains(strings.ToLower(e), linkDenied) {
			if t.GrantLinkPermissions(pr[0], pr[1]) {
				r, err = t.PwLink(itoa(pr[0]), itoa(pr[1]), false)
				if err != nil {
					return false, nil
				}
				e = linkErr(r)
			}
		}
		if r.Code == 0 {
			linkedAny = true
			created++
		} else {
			ok = false
			if strings.Contains(strings.ToLower(e), linkDenied) {
				denied++
			}
			t.log().Warn("ensure_loopback_link: pw-link failed", "out", pr[0], "in", pr[1], "err", e)
		}
	}
	if created > 0 {
		t.log().Info(fmt.Sprintf("ensure_loopback_link: '%s' → '%s' (%d/%d channels linked)",
			playbackName, targetName, created, len(pairs)))
	}
	return linkedAny && ok, &LinkOutcome{Created: created, Total: len(pairs), Denied: denied}
}

func (t *Tools) logPositional(what, outName, inName string, out, in Ports) {
	for _, ch := range out.Keys {
		if _, ok := in.IDs[ch]; ok {
			return
		}
	}
	key := [2]string{outName, inName}
	if !t.positionalSeen[key] {
		t.positionalSeen[key] = true
		t.log().Info(what+": positional fallback (no shared channel names)", "out", outName, "in", inName)
	}
}

// EnsureCaptureLink is ensure_capture_link (#127): feed captureName from
// sourceName, tearing down only links into captureName from elsewhere.
func (t *Tools) EnsureCaptureLink(sourceName, captureName string, data Dump) bool {
	t.init()
	if data == nil {
		data = t.PwDump()
	}
	idx := indexNodesByName(data)
	sid, okS := t.resolveUnique(idx, sourceName, "ensure_capture_link")
	cid, okC := t.resolveUnique(idx, captureName, "ensure_capture_link")
	if !okS {
		return false
	}
	for _, o := range data {
		if strings.HasSuffix(objType(o), "Node") {
			if id, ok := asID(o["id"]); ok && id == sid {
				if str(objProps(o), "media.class") == "Audio/Sink" {
					t.log().Error("ensure_capture_link: refusing to feed the capture from an output's monitor", "capture", captureName, "source", sourceName)
					return false
				}
				break
			}
		}
	}
	if !okC {
		return false
	}
	outPorts := NodePorts(data, sid, "out")
	inPorts := NodePorts(data, cid, "in")
	if outPorts.Len() == 0 || inPorts.Len() == 0 {
		return false
	}
	existing := map[string]bool{}
	var stray []portPair
	for _, o := range data {
		if !strings.HasSuffix(objType(o), "Link") {
			continue
		}
		props := objProps(o)
		if id, ok := asID(props["link.input.node"]); !ok || id != cid {
			continue
		}
		pair := portPair{props["link.output.port"], props["link.input.port"]}
		if id, ok := asID(props["link.output.node"]); ok && id == sid {
			existing[pair.key()] = true
		} else {
			stray = append(stray, pair)
		}
	}
	for _, p := range stray {
		if _, err := t.PwLink(pyStr(p.out), pyStr(p.in), true); err != nil {
			return false
		}
	}
	pairs := ResolveChannelPairs(outPorts, inPorts)
	if len(pairs) == 0 {
		return false
	}
	t.logPositional("ensure_capture_link", sourceName, captureName, outPorts, inPorts)
	ok, linkedAny := true, false
	for _, pr := range pairs {
		if existing[portPair{pr[0], pr[1]}.key()] {
			linkedAny = true
			continue
		}
		r, err := t.PwLink(itoa(pr[0]), itoa(pr[1]), false)
		if err != nil {
			return false
		}
		if r.Code == 0 {
			linkedAny = true
		} else {
			ok = false
		}
	}
	return linkedAny && ok
}
