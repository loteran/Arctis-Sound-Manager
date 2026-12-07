// Package profile loads the device YAML files the Python daemon uses
// (src/arctis_sound_manager/devices/*.yaml, overridden by
// ~/.config/arctis_manager/devices/*.yaml) without changing their format.
package profile

import (
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"sort"
	"strings"

	"gopkg.in/yaml.v3"
)

// Token is one entry of a device_init or update_sequence frame: a literal byte
// or a symbolic reference ('value', 'status.request', 'settings.<name>').
type Token struct {
	Byte   int
	Symbol string
}

func (t Token) IsByte() bool { return t.Symbol == "" }

type Padding struct {
	Length  int
	AtStart bool
	Filler  byte
}

// ResponseMapping maps fields of a reply frame to byte offsets.
type ResponseMapping struct {
	StartsWith *int
	Fields     map[string]int
	// Derived fields: name -> (op, offsets), e.g. max over two bytes.
	Derived map[string]Derived
}

type Derived struct {
	Op      string
	Offsets []int
	// if_connected: {value, status, connected, reduce, otherwise}
	Spec map[string]any
}

type Status struct {
	Request         int
	ResponseMapping []ResponseMapping
	Representation  map[string][]string
	// RepresentationOrder: the categories in YAML order.
	RepresentationOrder []string
	ExtraRequests       []int
}

// Parser describes how a raw status byte turns into a display value.
type Parser struct {
	Type    string
	PercMin int
	PercMax int
	RoundTo int
	On      int
	Off     int
	Values  map[int]any
}

type Setting struct {
	Name           string
	Section        string
	Type           string
	Default        any
	UpdateSequence []Token
	// Everything else in the YAML entry (min, max, labels, values...), passed
	// through to the GUI untouched and in YAML order.
	Extra      map[string]any
	extraOrder []string
}

// Config is the setting as GetSettings' settings_config carries it, in the
// same key order as Python's ConfigSetting.to_dict().
func (s Setting) Config() *OrderedMap {
	m := &OrderedMap{M: map[string]any{}}
	m.Set("type", s.Type)
	m.Set("default_value", s.Default)
	m.Set("section", s.Section)
	for _, k := range s.extraOrder {
		m.Set(k, s.Extra[k])
	}
	return m
}

// ProbeQuery is one probe_queries entry: a read-only query for diagnostics.
type ProbeQuery struct {
	Name     string
	Frame    []int
	Feature  bool
	Size     int
	ReportID int
	Fields   *OrderedMap
}

// Readback is one settings_readback entry: a query whose reply carries the
// device's current setting values.
type Readback struct {
	Request []byte
	Prefix  []byte
	// name -> [offset] or [state_offset, level_offset]
	Mapping       map[string][]int
	Feature       bool
	ReportID      int
	Size          int
	SkipIfAllZero []int
	Silent        bool
}

// HexBytes spells an int the way a status starts_with is read: 0x20 -> 20,
// 0x0620 -> 06 20.
func HexBytes(v int) []byte {
	h := fmt.Sprintf("%02x", v)
	if len(h)%2 != 0 {
		h = "0" + h
	}
	out := make([]byte, len(h)/2)
	for i := range out {
		fmt.Sscanf(h[2*i:2*i+2], "%02x", &out[i])
	}
	return out
}

func (r Readback) Matches(frame []byte) bool {
	return len(frame) >= len(r.Prefix) && string(frame[:len(r.Prefix)]) == string(r.Prefix)
}

// Values is SettingsReadback.values_from.
func (r Readback) Values(frame []byte) map[string]int {
	out := map[string]int{}
	n := len(frame)
	if len(r.SkipIfAllZero) == 2 {
		first, last := r.SkipIfAllZero[0], r.SkipIfAllZero[1]
		if first >= 0 && last < n && first <= last {
			zero := true
			for _, b := range frame[first : last+1] {
				if b != 0 {
					zero = false
				}
			}
			if zero {
				return out
			}
		}
	}
	for name, offs := range r.Mapping {
		switch len(offs) {
		case 1:
			if offs[0] < n {
				out[name] = int(frame[offs[0]])
			}
		case 2:
			if max(offs[0], offs[1]) < n {
				if frame[offs[0]] != 0 {
					out[name] = int(frame[offs[1]])
				} else {
					out[name] = 0
				}
			}
		}
	}
	return out
}

type OnlineStatus struct {
	Variable string
	Value    any
}

type Profile struct {
	File                 string
	Name                 string
	VendorID             int
	ProductIDs           []int
	Generic              bool
	AudioOnly            bool
	CommandInterface     int
	CommandAltSetting    int
	CommandTransport     string
	CommandReportID      *int
	ListenInterfaces     []int
	Padding              Padding
	DeviceInit           [][]Token
	Status               *Status
	StatusParse          map[string]Parser
	Online               *OnlineStatus
	Settings             []Setting
	SettingsReadback     []Readback
	SettingsReadbackWins bool
	SaveCommand          []int
	SoftwareSidetone     string
	ProbeQueries         []ProbeQuery
	// StatusPollInterval in seconds; 0 = never polled after connect.
	StatusPollInterval       float64
	TimeBetweenCommandsMs    int
	InitSleepMs              int
	RadioReconnectProbeDelay int
	HardwareEq               map[string]any
	// ChannelLabel overrides the name in the channel descriptions (#208).
	ChannelLabel string
	// AudioProductIDs are the PIDs of the audio-only USB device (#365).
	AudioProductIDs []int
	// ShutdownCommands are sent before the device is released.
	ShutdownCommands [][]Token
	// SpatialEngine is audio.spatial_engine (default "hesuvi").
	SpatialEngine string
	// AlsaHeadroom is the WirePlumber headroom quirk (#105); nil = none.
	AlsaHeadroom *int
	// ResetOnResume: always USB-reset after a system resume (#238).
	ResetOnResume bool
	// DialInterfaceIndex / DialInterfaceCandidates: where the ChatMix dial reports.
	DialInterfaceIndex      int
	DialInterfaceCandidates []int
}

// DefaultDirs returns the profile folders in priority order: the user's
// overrides first, then the bundled profiles.
func DefaultDirs(srcDir string) []string {
	cfg := os.Getenv("XDG_CONFIG_HOME")
	if cfg == "" {
		home, _ := os.UserHomeDir()
		cfg = filepath.Join(home, ".config")
	}
	return []string{filepath.Join(cfg, "arctis_manager", "devices"), srcDir}
}

// LoadAll reads every *.yaml in dirs. Invalid files are skipped and reported
// in errs, exactly like the Python loader: one bad override must not take the
// other headsets down with it.
func LoadAll(dirs []string) (profiles []*Profile, errs []error) {
	for _, dir := range dirs {
		files, _ := filepath.Glob(filepath.Join(dir, "*.yaml"))
		sort.Strings(files)
		for _, f := range files {
			p, err := LoadFile(f)
			if err != nil {
				errs = append(errs, fmt.Errorf("%s: %w", f, err))
				continue
			}
			profiles = append(profiles, p)
		}
	}
	return profiles, errs
}

// Match returns the first profile claiming vid:pid.
func Match(profiles []*Profile, vid, pid int) *Profile {
	for _, p := range profiles {
		if p.VendorID != vid {
			continue
		}
		for _, id := range p.ProductIDs {
			if id == pid {
				return p
			}
		}
	}
	return nil
}

func LoadFile(path string) (*Profile, error) {
	raw, err := os.ReadFile(path)
	if err != nil {
		return nil, err
	}
	var root yaml.Node
	if err := yaml.Unmarshal(raw, &root); err != nil {
		return nil, err
	}
	ordered, err := fromNode(&root)
	if err != nil {
		return nil, err
	}
	doc, _ := plain(ordered).(map[string]any)
	dev, ok := doc["device"].(map[string]any)
	if !ok {
		return nil, fmt.Errorf("missing 'device' section")
	}
	p := &Profile{File: path}
	p.Name = str(dev["name"])
	if p.Name == "" {
		return nil, fmt.Errorf("'device.name' must be specified and non-empty")
	}
	p.VendorID = num(dev["vendor_id"])
	p.ProductIDs = ints(dev["product_ids"])
	p.Generic = boolean(dev["generic"])
	p.AudioOnly = boolean(dev["audio_only"])
	p.CommandTransport = strOr(dev["command_transport"], "interrupt")
	if v, ok := dev["command_report_id"]; ok && v != nil {
		id := num(v)
		p.CommandReportID = &id
	}
	p.CommandInterface, p.CommandAltSetting = -1, -1
	if ci := ints(dev["command_interface_index"]); len(ci) == 2 {
		p.CommandInterface, p.CommandAltSetting = ci[0], ci[1]
	}
	p.ListenInterfaces = ints(dev["listen_interface_indexes"])
	p.DialInterfaceCandidates = ints(dev["dial_interface_candidates"])
	if v, ok := dev["dial_interface_index"]; ok {
		p.DialInterfaceIndex = num(v)
	} else if len(p.ListenInterfaces) > 0 {
		p.DialInterfaceIndex = p.ListenInterfaces[0]
	}
	p.TimeBetweenCommandsMs = num(dev["time_between_commands_ms"])
	p.InitSleepMs = num(dev["init_sleep_length_ms"])
	p.RadioReconnectProbeDelay = num(dev["radio_reconnect_probe_delay_ms"])
	if eq, ok := dev["hardware_eq"].(map[string]any); ok {
		p.HardwareEq = eq
	}
	p.ChannelLabel = str(dev["channel_label"])
	p.ResetOnResume = boolean(dev["reset_on_resume"])
	p.AudioProductIDs = ints(dev["audio_product_ids"])
	p.SpatialEngine = "hesuvi"
	if audio, ok := dev["audio"].(map[string]any); ok {
		if se, ok := audio["spatial_engine"].(string); ok {
			p.SpatialEngine = se
		}
	}
	if v, ok := dev["alsa_headroom"]; ok && v != nil {
		h := num(v)
		p.AlsaHeadroom = &h
	}
	if sc, ok := dev["shutdown_commands"].([]any); ok {
		for _, c := range sc {
			toks, err := tokens(c)
			if err != nil {
				return nil, fmt.Errorf("shutdown_commands: %w", err)
			}
			p.ShutdownCommands = append(p.ShutdownCommands, toks)
		}
	}

	if !p.Generic {
		if p.VendorID == 0 {
			return nil, fmt.Errorf("'device.vendor_id' must be specified and non-zero")
		}
		if len(p.ProductIDs) == 0 {
			return nil, fmt.Errorf("'device.product_ids' must be a non-empty list")
		}
	}

	pad, ok := dev["command_padding"].(map[string]any)
	if !ok {
		return nil, fmt.Errorf("'device.command_padding' must be specified")
	}
	p.Padding = Padding{
		Length:  num(pad["length"]),
		AtStart: str(pad["position"]) == "start",
		Filler:  byte(num(pad["filler"])),
	}

	for _, frame := range list(dev["device_init"]) {
		toks, err := tokens(frame)
		if err != nil {
			return nil, fmt.Errorf("device_init: %w", err)
		}
		p.DeviceInit = append(p.DeviceInit, toks)
	}

	if st, ok := dev["status"].(map[string]any); ok && len(st) > 0 {
		s := &Status{Request: num(st["request"]), ExtraRequests: ints(st["extra_requests"])}
		for _, m := range list(st["response_mapping"]) {
			mm, _ := m.(map[string]any)
			rm := ResponseMapping{Fields: map[string]int{}, Derived: map[string]Derived{}}
			if sw, ok := mm["starts_with"]; ok {
				v := num(sw)
				rm.StartsWith = &v
			} else if _, untagged := mm["reply_to"]; !untagged {
				zero := 0
				rm.StartsWith = &zero
			}
			for k, v := range mm {
				if k == "starts_with" || k == "reply_to" {
					continue
				}
				switch vv := v.(type) {
				case map[string]any:
					for op, offs := range vv {
						if op == "if_connected" {
							spec, _ := offs.(map[string]any)
							rm.Derived[k] = Derived{Op: op, Spec: spec}
							continue
						}
						rm.Derived[k] = Derived{Op: op, Offsets: ints(offs)}
					}
				case bool:
				default:
					rm.Fields[k] = num(vv)
				}
			}
			s.ResponseMapping = append(s.ResponseMapping, rm)
		}
		s.Representation = map[string][]string{}
		if rep := ordered.(*OrderedMap).Map("device").Map("status").Map("representation"); rep != nil {
			for _, k := range rep.Keys {
				s.RepresentationOrder = append(s.RepresentationOrder, k)
				s.Representation[k] = []string{}
				for _, n := range list(rep.M[k]) {
					s.Representation[k] = append(s.Representation[k], str(n))
				}
			}
		}
		p.Status = s
	}

	p.StatusParse = map[string]Parser{}
	if sp, ok := dev["status_parse"].(map[string]any); ok {
		for name, raw := range sp {
			m, _ := raw.(map[string]any)
			pr := Parser{
				Type: str(m["type"]), PercMin: num(m["perc_min"]), PercMax: num(m["perc_max"]),
				RoundTo: num(m["round_to"]), On: num(m["on"]), Off: num(m["off"]),
			}
			if vals, ok := m["values"].(map[string]any); ok {
				pr.Values = map[int]any{}
				for k, v := range vals {
					pr.Values[num(k)] = v
				}
			}
			p.StatusParse[name] = pr
		}
	}

	if ol, ok := dev["online_status"].(map[string]any); ok {
		p.Online = &OnlineStatus{Variable: str(ol["status_variable"]), Value: ol["online_value"]}
	}

	p.SettingsReadbackWins = boolean(dev["settings_readback_wins"])
	// save_command: the frame that stores the headset's settings in its flash
	// (sent once a change made here has settled), so a readback that wins at
	// the next connect finds what was chosen here and not the old value.
	// software_sidetone: the sidetone setting whose level ASM also plays
	// through PipeWire (mic → headset), for firmware sidetone too quiet to hear.
	p.SoftwareSidetone = str(dev["software_sidetone"])
	if v, ok := dev["save_command"]; ok && v != nil {
		if n, ok := toIntAny(v); ok {
			p.SaveCommand = []int{n}
		} else {
			p.SaveCommand = ints(v)
		}
	}
	if qs := ordered.(*OrderedMap).Map("device"); qs != nil {
		for _, q := range list(plainKeepOrder(qs.M["probe_queries"])) {
			qm, _ := q.(*OrderedMap)
			if qm == nil {
				continue
			}
			frame := ints(plain(qm.M["frame"]))
			if len(frame) == 0 {
				continue
			}
			pq := ProbeQuery{Frame: frame, Size: 64, ReportID: frame[0], Fields: &OrderedMap{M: map[string]any{}}}
			pq.Name = str(qm.M["name"])
			if pq.Name == "" || qm.M["name"] == nil {
				pq.Name = fmt.Sprintf("0x%02x", frame[len(frame)-1])
			}
			pq.Feature = str(qm.M["reply"]) == "feature"
			if v := num(qm.M["size"]); v != 0 {
				pq.Size = v
			}
			if v, ok := qm.M["report_id"]; ok {
				pq.ReportID = num(v)
			}
			if f, ok := qm.M["fields"].(*OrderedMap); ok {
				for _, k := range f.Keys {
					if l, isList := f.M[k].([]any); isList {
						pq.Fields.Set(k, ints(l))
					} else {
						pq.Fields.Set(k, num(f.M[k]))
					}
				}
			}
			p.ProbeQueries = append(p.ProbeQueries, pq)
		}
	}
	p.StatusPollInterval = 2.0
	if st, ok := dev["status"].(map[string]any); ok {
		if v, ok := st["poll_interval_s"]; ok {
			f := fnum(v)
			switch {
			case f <= 0:
				f = 0
			case f < 0.5:
				f = 0.5
			}
			p.StatusPollInterval = f
		}
	}
	for _, rb := range list(dev["settings_readback"]) {
		m, _ := rb.(map[string]any)
		r := Readback{Prefix: HexBytes(num(m["starts_with"])), Mapping: map[string][]int{},
			Silent: boolean(m["silent"]), SkipIfAllZero: ints(m["skip_if_all_zero"])}
		if l, isList := m["request"].([]any); isList {
			for _, b := range l {
				r.Request = append(r.Request, byte(num(b)))
			}
		} else {
			r.Request = HexBytes(num(m["request"]))
		}
		if mp, ok := m["mapping"].(map[string]any); ok {
			for k, v := range mp {
				if _, isList := v.([]any); isList {
					r.Mapping[k] = ints(v)
				} else {
					r.Mapping[k] = []int{num(v)}
				}
			}
		}
		switch str(m["reply"]) {
		case "", "frame":
		case "feature":
			if m["report_id"] == nil || m["size"] == nil {
				return nil, fmt.Errorf("settings_readback with reply: feature needs report_id and size")
			}
			r.Feature, r.ReportID, r.Size = true, num(m["report_id"]), num(m["size"])
		default:
			return nil, fmt.Errorf("settings_readback reply must be 'frame' or 'feature', not %q", str(m["reply"]))
		}
		if m["skip_if_all_zero"] != nil && len(r.SkipIfAllZero) != 2 {
			return nil, fmt.Errorf("settings_readback skip_if_all_zero must be [first, last]")
		}
		p.SettingsReadback = append(p.SettingsReadback, r)
	}

	// Settings keep the YAML's order (sections, settings, and every mapping
	// inside them): the GUI lays buttons out in the order it receives them.
	if sections := ordered.(*OrderedMap).Map("device").Map("settings"); sections != nil {
		for _, section := range sections.Keys {
			entries := sections.Map(section)
			if entries == nil {
				continue
			}
			for _, name := range entries.Keys {
				om := entries.Map(name)
				if om == nil {
					continue
				}
				m, _ := plain(om).(map[string]any)
				s := Setting{Name: name, Section: section, Type: str(m["type"]), Default: m["default"], Extra: map[string]any{}}
				switch s.Type {
				case "slider", "toggle", "select", "button_group":
				default:
					continue // unknown type: hidden, like the Python loader
				}
				seq, err := tokens(m["update_sequence"])
				if err != nil {
					return nil, fmt.Errorf("setting %s: %w", name, err)
				}
				s.UpdateSequence = seq
				for _, k := range om.Keys {
					if k != "default" && k != "type" && k != "update_sequence" {
						s.Extra[k] = om.M[k]
						s.extraOrder = append(s.extraOrder, k)
					}
				}
				p.Settings = append(p.Settings, s)
			}
		}
	}
	return p, nil
}

// Setting returns the named setting, or nil.
// Accepts is ConfigSetting.accepts: only the bounds the profile states.
func (s Setting) Accepts(v int) bool {
	if lo, ok := s.Extra["min"]; ok {
		if _, isInt := toIntAny(lo); isInt && v < num(lo) {
			return false
		}
	}
	if hi, ok := s.Extra["max"]; ok {
		if _, isInt := toIntAny(hi); isInt && v > num(hi) {
			return false
		}
	}
	if vm, ok := s.Extra["values_mapping"].(*OrderedMap); ok && vm != nil && len(vm.Keys) > 0 && vm.intKeys {
		_, ok := vm.M[fmt.Sprint(v)]
		return ok
	}
	return true
}

// Hidden: a value kept only to be written inside another frame.
func (s Setting) Hidden() bool { b, _ := s.Extra["hidden"].(bool); return b }

func toIntAny(v any) (int, bool) {
	switch x := v.(type) {
	case int:
		return x, true
	case int64:
		return int(x), true
	case uint64:
		return int(x), true
	}
	return 0, false
}

// DefaultInt is the profile default when it is an int, else 0.
func (p *Profile) DefaultInt(name string) int {
	if s := p.Setting(name); s != nil {
		if n, ok := toIntAny(s.Default); ok {
			return n
		}
	}
	return 0
}

// HasHardwareEq is core_eq.has_hardware_eq: a command or a format declared.
func (p *Profile) HasHardwareEq() bool {
	if p.HardwareEq == nil {
		return false
	}
	return len(list(p.HardwareEq["command"])) > 0 || str(p.HardwareEq["format"]) != ""
}

// HardwareEqRangeDB is hardware_eq.range_db (default 10).
func (p *Profile) HardwareEqRangeDB() int {
	if p.HardwareEq != nil {
		if v, ok := p.HardwareEq["range_db"]; ok {
			return num(v)
		}
	}
	return 10
}

func (p *Profile) Setting(name string) *Setting {
	for i := range p.Settings {
		if p.Settings[i].Name == name {
			return &p.Settings[i]
		}
	}
	return nil
}

func tokens(v any) ([]Token, error) {
	var out []Token
	for _, e := range list(v) {
		switch x := e.(type) {
		case string:
			if strings.HasPrefix(x, "0x") || strings.HasPrefix(x, "0X") {
				out = append(out, Token{Byte: num(x)})
			} else {
				out = append(out, Token{Symbol: x})
			}
		case int, int64, uint64, float64:
			out = append(out, Token{Byte: num(x)})
		default:
			return nil, fmt.Errorf("invalid frame entry %v", e)
		}
	}
	return out, nil
}

// OrderedMap is a YAML mapping that remembers its key order and marshals to
// JSON in that order.
type OrderedMap struct {
	Keys []string
	M    map[string]any
	// intKeys: every key came from a YAML integer.
	intKeys bool
}

func (o *OrderedMap) Set(k string, v any) {
	if _, ok := o.M[k]; !ok {
		o.Keys = append(o.Keys, k)
	}
	o.M[k] = v
}

// Map returns the nested mapping at k, or nil (nil-safe for chaining).
func (o *OrderedMap) Get(k string) (any, bool) {
	if o == nil {
		return nil, false
	}
	v, ok := o.M[k]
	return v, ok
}

func (o *OrderedMap) Map(k string) *OrderedMap {
	if o == nil {
		return nil
	}
	m, _ := o.M[k].(*OrderedMap)
	return m
}

func (o *OrderedMap) MarshalJSON() ([]byte, error) {
	buf := []byte{'{'}
	for i, k := range o.Keys {
		if i > 0 {
			buf = append(buf, ',')
		}
		kb, _ := json.Marshal(k)
		vb, err := json.Marshal(o.M[k])
		if err != nil {
			return nil, err
		}
		buf = append(append(append(buf, kb...), ':'), vb...)
	}
	return append(buf, '}'), nil
}

// fromNode converts a YAML node, keeping mapping order. Integer keys
// (`0x01: -12_db`) become their decimal string, which is what Python's
// json.dumps sends the GUI for the same YAML.
func fromNode(n *yaml.Node) (any, error) {
	switch n.Kind {
	case yaml.DocumentNode:
		if len(n.Content) == 0 {
			return nil, nil
		}
		return fromNode(n.Content[0])
	case yaml.AliasNode:
		return fromNode(n.Alias)
	case yaml.MappingNode:
		m := &OrderedMap{M: map[string]any{}, intKeys: true}
		for i := 0; i+1 < len(n.Content); i += 2 {
			var key any
			if err := n.Content[i].Decode(&key); err != nil {
				return nil, err
			}
			if _, isInt := toIntAny(key); !isInt {
				m.intKeys = false
			}
			v, err := fromNode(n.Content[i+1])
			if err != nil {
				return nil, err
			}
			m.Set(fmt.Sprint(key), v)
		}
		return m, nil
	case yaml.SequenceNode:
		out := make([]any, 0, len(n.Content))
		for _, c := range n.Content {
			v, err := fromNode(c)
			if err != nil {
				return nil, err
			}
			out = append(out, v)
		}
		return out, nil
	default:
		var v any
		err := n.Decode(&v)
		return v, err
	}
}

// plainKeepOrder returns v unchanged (lists of *OrderedMap stay ordered).
func plainKeepOrder(v any) any { return v }

// plain drops the ordering: OrderedMap -> map[string]any, recursively.
func plain(v any) any {
	switch x := v.(type) {
	case *OrderedMap:
		out := make(map[string]any, len(x.Keys))
		for _, k := range x.Keys {
			out[k] = plain(x.M[k])
		}
		return out
	case []any:
		out := make([]any, len(x))
		for i, e := range x {
			out[i] = plain(e)
		}
		return out
	}
	return v
}

func sortedKeys(m map[string]any) []string {
	keys := make([]string, 0, len(m))
	for k := range m {
		keys = append(keys, k)
	}
	sort.Strings(keys)
	return keys
}

func list(v any) []any {
	l, _ := v.([]any)
	return l
}

func ints(v any) []int {
	var out []int
	for _, e := range list(v) {
		out = append(out, num(e))
	}
	return out
}

func num(v any) int {
	switch x := v.(type) {
	case int:
		return x
	case int64:
		return int(x)
	case uint64:
		return int(x)
	case float64:
		return int(x)
	case string:
		var n int
		if strings.HasPrefix(strings.ToLower(x), "0x") {
			fmt.Sscanf(x[2:], "%x", &n)
		} else {
			fmt.Sscanf(x, "%d", &n)
		}
		return n
	}
	return 0
}

func str(v any) string {
	s, _ := v.(string)
	return s
}

func strOr(v any, def string) string {
	if s := str(v); s != "" {
		return s
	}
	return def
}

func fnum(v any) float64 {
	switch x := v.(type) {
	case float64:
		return x
	case int:
		return float64(x)
	case int64:
		return float64(x)
	case uint64:
		return float64(x)
	}
	return 0
}

func boolean(v any) bool {
	b, _ := v.(bool)
	return b
}
