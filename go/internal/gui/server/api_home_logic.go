package server

// Pure logic of the Channels (hm) page, ported from gui/home_page.py,
// gui/health_strip.py, output_balance.py and gui/channel_outputs.py. No I/O:
// api_home.go feeds these with what pactl / pw-dump / the files return.

import (
	"math"
	"slices"
	"strconv"
	"strings"
	"time"

	"github.com/loteran/arctis-sound-manager/go/internal/pw"
)

// Exact node.name of ASM's virtual channel sinks (constants.py).
const (
	hGameSinkName     = "Arctis_Game"
	hChatSinkName     = "Arctis_Chat"
	hMediaSinkName    = "Arctis_Media"
	hAuxSinkName      = "Arctis_Aux"
	hOutputEQSink     = "effect_input.sonar-output-eq"
	hMicroEQSource    = "effect_output.sonar-micro-eq"
	hSteelSeriesVidID = "0x1038"
)

// hHSink is a pulsectl sink/source as the hm page reads it: pw.Sink plus
// the state and channel names pw.Sink leaves out.
type hHSink struct {
	pw.Sink
	State    string   // "running", "idle", "suspended" (pulsectl's str(state))
	Channels []string // channel_list: front-left, front-right, ...
}

// hPyRound is Python 3's round(x) for a float: half to even.
func hPyRound(x float64) int { return int(math.RoundToEven(x)) }

// ── channel sinks ──────────────────────────────────────────────────────────

func hIsRunning(s hHSink) bool { return s.State == "running" }

// hChannelSinks is _channel_sinks: exact-name matches.
func hChannelSinks(sinks []hHSink, name string) []hHSink {
	var out []hHSink
	for _, s := range sinks {
		if s.Name == name {
			out = append(out, s)
		}
	}
	return out
}

// hChannelSink is _channel_sink: the running duplicate if any.
func hChannelSink(sinks []hHSink, name string) *hHSink {
	return hPickRunning(hChannelSinks(sinks, name))
}

func hPickRunning(c []hHSink) *hHSink {
	for i := range c {
		if hIsRunning(c[i]) {
			return &c[i]
		}
	}
	if len(c) > 0 {
		return &c[0]
	}
	return nil
}

// hHeadsetSink is _headset_sink: the SteelSeries physical output for Master.
func hHeadsetSink(sinks []hHSink) *hHSink {
	var c []hHSink
	for _, s := range sinks {
		if (strings.HasPrefix(s.Name, "alsa_output") || strings.HasPrefix(s.Name, "bluez_output")) &&
			(strings.Contains(s.Name, "SteelSeries") || s.Props["device.vendor.id"] == hSteelSeriesVidID) {
			c = append(c, s)
		}
	}
	return hPickRunning(c)
}

// hExtSink is the Output card's sink: the configured device (node.nick or
// node.name), else the first external output.
func hExtSink(sinks []hHSink, nick string) *hHSink {
	for i := range sinks {
		s := &sinks[i]
		if nick != "" {
			if nick == s.Props["node.nick"] || nick == s.Name {
				return s
			}
		} else if pw.IsExternalOutputSink(s.Sink, false) {
			return s
		}
	}
	return nil
}

func hVolPct(v []float64) int { return hPyRound(pw.VolumeFlat(v) * 100) }

// ── ChatMix bar (#269) ─────────────────────────────────────────────────────

// hChatmixBarToPercentages is chatmix_bar_to_percentages.
func hChatmixBarToPercentages(position int) (int, int) {
	position = max(0, min(100, position))
	if position <= 50 {
		return 100, position * 2
	}
	return (100 - position) * 2, 100
}

// hChatmixPercentagesToBarPosition is chatmix_percentages_to_bar_position.
func hChatmixPercentagesToBarPosition(channelsPct, chatPct int) int {
	channelsPct = max(0, min(100, channelsPct))
	chatPct = max(0, min(100, chatPct))
	if chatPct <= channelsPct {
		return hPyRound(float64(chatPct) / 2)
	}
	return hPyRound(100 - float64(channelsPct)/2)
}

// hChatmixBarPosition is chatmix_bar_position; ok=false is None.
func hChatmixBarPosition(levels map[string]*int, chat *int, channels []string) (int, bool) {
	if chat == nil {
		return 0, false
	}
	sum, n := 0, 0
	for _, ch := range channels {
		if v := levels[ch]; v != nil {
			sum += *v
			n++
		}
	}
	if n == 0 {
		return 0, false
	}
	return hChatmixPercentagesToBarPosition(hPyRound(float64(sum)/float64(n)), *chat), true
}

// ── card row ───────────────────────────────────────────────────────────────

const (
	hCardMinWidthPx = 260
	hCardRowBudget  = 1125
	hCardGap        = 20
)

// hCardMinWidth is card_min_width.
func hCardMinWidth(count int) int {
	if count <= 1 {
		return hCardMinWidthPx
	}
	return min(hCardMinWidthPx, hPyFloorDiv(hCardRowBudget-hCardGap*(count-1), count))
}

func hPyFloorDiv(a, b int) int {
	q := a / b
	if (a%b != 0) && ((a < 0) != (b < 0)) {
		q--
	}
	return q
}

// ── applications ───────────────────────────────────────────────────────────

var hGenericAppNames = map[string]bool{
	"WEBRTC VoiceEngine": true, "AudioStream": true, "Playback": true, "audio stream": true,
	"Chromium": true, "cras": true, "libcanberra": true, "speech-dispatcher": true,
}

// hPyStrip is str.strip() (Unicode whitespace).
func hPyStrip(s string) string { return strings.TrimSpace(s) }

// hFriendlyAppName is HomePage._friendly_app_name.
func hFriendlyAppName(props map[string]string) string {
	name := hPyStrip(props["application.name"])
	if name != "" && !hGenericAppNames[name] {
		return name
	}
	binary := hPyStrip(props["application.process.binary"])
	if i := strings.LastIndex(binary, "/"); i >= 0 {
		binary = binary[i+1:]
	}
	if binary != "" {
		r := []rune(binary)
		return strings.ToUpper(string(r[:1])) + string(r[1:])
	}
	if name != "" {
		return name
	}
	if n := hPyStrip(props["node.name"]); n != "" {
		return n
	}
	return "Audio"
}

// hIconHint is app_icons.icon_hint.
func hIconHint(props map[string]string) [3]string {
	appID := props["pipewire.access.portal.app_id"]
	if appID == "" {
		appID = props["application.id"]
	}
	return [3]string{hPyStrip(props["application.icon_name"]), hPyStrip(props["application.process.binary"]), hPyStrip(appID)}
}

// hPyIntStr is int(str) for a pid property; bad values read as 0.
func hPyIntStr(s string) int {
	n, err := strconv.Atoi(strings.TrimSpace(s))
	if err != nil {
		return 0
	}
	return n
}

// hAppRow is one application on a card: (app_name, si_index, pid, hint).
type hAppRow struct {
	Name string    `json:"name"`
	SI   int64     `json:"si"`
	PID  int       `json:"pid"`
	Hint [3]string `json:"hint"`
}

// hUpdateApps is HomePage._update_apps: the rows a card shows for the
// PulseAudio streams on *sinks*.
func hUpdateApps(inputs []pw.SinkInput, sinks []hHSink) []hAppRow {
	if len(sinks) == 0 {
		return []hAppRow{}
	}
	idx := map[int64]bool{}
	for _, s := range sinks {
		idx[s.Index] = true
	}
	rows := []hAppRow{}
	seen := map[string]bool{}
	for _, si := range inputs {
		if !idx[si.Sink] {
			continue
		}
		if _, ok := si.Props["application.name"]; !ok {
			continue
		}
		name := hFriendlyAppName(si.Props)
		if seen[name] {
			continue
		}
		seen[name] = true
		pid := 0
		if p, ok := si.Props["application.process.id"]; ok {
			pid = hPyIntStr(p)
		}
		rows = append(rows, hAppRow{name, si.Index, pid, hIconHint(si.Props)})
	}
	return rows
}

// hIsAsmInternalNode is HomePage._is_asm_internal_node.
func hIsAsmInternalNode(name string) bool {
	if strings.HasPrefix(name, "effect_output.") || strings.HasPrefix(name, "effect_input.") {
		return true
	}
	switch name {
	case "Arctis_Game_sink_out", "Arctis_Chat_sink_out", "Arctis_Media_sink_out", "Arctis_Aux_sink_out":
		return true
	}
	return false
}

func hAnyStr(v any) string {
	switch x := v.(type) {
	case nil:
		return ""
	case string:
		return x
	case int64:
		return strconv.FormatInt(x, 10)
	case float64:
		return strconv.FormatFloat(x, 'f', -1, 64)
	case bool:
		if x {
			return "True"
		}
		return "False"
	}
	return ""
}

func hAnyTruthy(v any) bool {
	switch x := v.(type) {
	case nil:
		return false
	case string:
		return x != ""
	case int64:
		return x != 0
	case float64:
		return x != 0
	case bool:
		return x
	}
	return true
}

func hAnyInt(v any) int64 {
	switch x := v.(type) {
	case int64:
		return x
	case float64:
		return int64(x)
	case string:
		n, _ := strconv.ParseInt(strings.TrimSpace(x), 10, 64)
		return n
	case bool:
		if x {
			return 1
		}
	}
	return 0
}

// hNativeApps is HomePage._update_native_apps: native PipeWire streams per
// card ("game", "chat", "media", "aux", "ext"). extName is the name of the
// Output card's last known sink ("" = none yet).
func hNativeApps(native []pw.NativeStream, alreadyShown map[string]bool, extName string) map[string][]hAppRow {
	cardMap := map[string]string{
		hGameSinkName: "game", hChatSinkName: "chat", hMediaSinkName: "media", hAuxSinkName: "aux",
		hOutputEQSink: "ext",
	}
	if extName != "" {
		cardMap[extName] = "ext"
	}
	out := map[string][]hAppRow{}
	for _, s := range native {
		if alreadyShown[s.AppName] {
			continue
		}
		nodeName := hAnyStr(s.Props["node.name"])
		if nodeName == "" {
			nodeName = s.AppName
		}
		if hIsAsmInternalNode(nodeName) {
			continue
		}
		sinkName := ""
		if s.SinkName != nil {
			sinkName = *s.SinkName
		}
		card, ok := cardMap[sinkName]
		if !ok {
			continue
		}
		si := s.ID
		if v := s.Props["object.serial"]; hAnyTruthy(v) {
			si = hAnyInt(v)
		}
		pid := int64(0)
		if s.PID != "" {
			pid = hAnyInt(s.PID)
		}
		props := map[string]string{}
		for k, v := range s.Props {
			if str, ok := v.(string); ok {
				props[k] = str
			}
		}
		out[card] = append(out[card], hAppRow{s.AppName, si, int(pid), hIconHint(props)})
	}
	return out
}

// ── other applications ─────────────────────────────────────────────────────

var hInternalBinaries = map[string]bool{"pipewire": true, "pw-loopback": true, "pw-cat": true, "wireplumber": true}
var hInternalMediaHints = []string{"EQ output", "Virtual Surround", "Sonar", "loopback"}

// hChannelSinkIndices is HomePage._channel_sink_indices.
func hChannelSinkIndices(sinks []hHSink, ext *hHSink) map[int64]bool {
	out := map[int64]bool{}
	for _, s := range sinks {
		switch s.Name {
		case hGameSinkName, hChatSinkName, hMediaSinkName, hAuxSinkName:
			out[s.Index] = true
			continue
		}
		if strings.HasPrefix(s.Name, "effect_input.sonar-") || strings.HasPrefix(s.Name, "effect_input.virtual-surround") {
			out[s.Index] = true
		}
	}
	if ext != nil {
		out[ext.Index] = true
		for _, s := range sinks {
			if s.Name == hOutputEQSink {
				out[s.Index] = true
			}
		}
	}
	return out
}

// hUnassignedRow is one entry of _collect_unassigned.
type hUnassignedRow struct {
	Key   string    `json:"key"`
	Label string    `json:"label"`
	Where string    `json:"where"`
	SI    int64     `json:"si"`
	PID   int       `json:"pid"`
	Hint  [3]string `json:"hint"`
}

// hCollectUnassigned is HomePage._collect_unassigned.
func hCollectUnassigned(inputs []pw.SinkInput, sinks []hHSink, ext *hHSink, hidden map[string]bool) []hUnassignedRow {
	onCards := hChannelSinkIndices(sinks, ext)
	names := map[int64]string{}
	descs := map[int64]string{}
	for _, s := range sinks {
		names[s.Index] = s.Name
		d := s.Description
		if d == "" {
			d = s.Name
		}
		descs[s.Index] = d
	}
	rows := []hUnassignedRow{}
	seen := map[string]bool{}
	for _, si := range inputs {
		if onCards[si.Sink] {
			continue
		}
		p := si.Props
		binary := p["application.process.binary"]
		nodeName := p["node.name"]
		if pw.IsAsmInternalStream(nodeName) {
			continue
		}
		app := p["application.name"]
		if app == "" {
			app = binary
		}
		if app == "" {
			app = nodeName
		}
		if app == "" || hInternalBinaries[binary] {
			continue
		}
		media := p["media.name"]
		skip := false
		for _, h := range hInternalMediaHints {
			if strings.Contains(media, h) {
				skip = true
			}
		}
		for _, k := range []string{"Arctis_", "effect_output", "effect_input"} {
			if strings.Contains(app, k) {
				skip = true
			}
		}
		if skip {
			continue
		}
		key := pw.AppOverrideKey(app, binary)
		if hidden[key] || seen[key] {
			continue
		}
		seen[key] = true
		where, ok := descs[si.Sink]
		if !ok {
			where, ok = names[si.Sink]
			if !ok {
				where = "?"
			}
		}
		rows = append(rows, hUnassignedRow{key, hFriendlyAppName(p), where, si.Index, hPyIntStr(p["application.process.id"]), hIconHint(p)})
	}
	return rows
}

// hStreamOverrideKey is the key _on_stream_drop saves an override under.
func hStreamOverrideKey(si *pw.SinkInput, appName string) string {
	if si == nil {
		return appName
	}
	binary := si.Props["application.process.binary"]
	name := si.Props["application.name"]
	if name == "" {
		name = binary
	}
	if name == "" {
		name = si.Props["node.name"]
	}
	if name == "" {
		name = appName
	}
	return pw.AppOverrideKey(name, binary)
}

// hIsRecorder: a source-output that records (not a monitor / peak meter).
func hIsRecorder(props map[string]string) bool {
	return props["stream.monitor"] != "true" && props["media.class"] != "Stream/Input/Audio/Monitor"
}

// ── output balance (output_balance.py) ─────────────────────────────────────

func hBalanceSide(ch string) string {
	n := strings.ToLower(ch)
	if strings.Contains(n, "left") {
		return "left"
	}
	if strings.Contains(n, "right") {
		return "right"
	}
	return ""
}

// hBalanceLevels is output_balance.levels over GetSettings' general dict.
func hBalanceLevels(general map[string]any) [2]float64 {
	if en, _ := general["output_balance_enabled"].(bool); !en {
		return [2]float64{1, 1}
	}
	pct := func(name string) float64 {
		v, ok := general[name]
		if !ok {
			return 1.0
		}
		var n int
		switch x := v.(type) {
		case float64:
			n = int(x)
		case bool:
			if x {
				n = 1
			}
		case string:
			i, err := strconv.Atoi(strings.TrimSpace(x))
			if err != nil {
				return 1.0
			}
			n = i
		default:
			return 1.0
		}
		return float64(max(0, min(100, n))) / 100.0
	}
	return [2]float64{pct("output_volume_left"), pct("output_volume_right")}
}

func hChannelNames(s hHSink) []string {
	if len(s.Channels) == len(s.Volume) && len(s.Channels) > 0 {
		return s.Channels
	}
	out := make([]string, len(s.Volume))
	for i := range out {
		out[i] = "mono"
	}
	return out
}

// hBalanceChannelValues is output_balance.channel_values.
func hBalanceChannelValues(names []string, main float64, f [2]float64) []float64 {
	out := make([]float64, len(names))
	for i, n := range names {
		switch hBalanceSide(n) {
		case "left":
			out[i] = main * f[0]
		case "right":
			out[i] = main * f[1]
		default:
			out[i] = main
		}
	}
	return out
}

// hMainVolume is output_balance.main_volume.
func hMainVolume(s hHSink, f [2]float64) float64 {
	values := s.Volume
	if len(values) == 0 {
		return pw.VolumeFlat(values)
	}
	lead := math.Max(f[0], f[1])
	if lead <= 0 {
		return slices.Max(values)
	}
	var on []float64
	for i, n := range hChannelNames(s) {
		side := hBalanceSide(n)
		if (side == "left" && f[0] == lead) || (side == "right" && f[1] == lead) {
			on = append(on, values[i])
		}
	}
	if len(on) == 0 {
		return slices.Max(values)
	}
	return math.Min(1.0, slices.Max(on)/lead)
}

// ── channel outputs (gui/channel_outputs.py) ───────────────────────────────

// hPickOption is one (id, label) entry; TKey names an i18n key the page
// translates when Label is empty.
type hPickOption struct {
	ID    string `json:"id"`
	Label string `json:"label"`
	TKey  string `json:"tkey,omitempty"`
}

// hChannelOutputOptions is channel_output_options.
func hChannelOutputOptions(sinks []pw.Sink, activeHeadset string) []hPickOption {
	unstable := pw.UnstableNicks(sinks)
	label := func(s pw.Sink) string {
		if l := pw.SinkLabel(s, unstable); l != "" {
			return l
		}
		return s.Name
	}
	var headsets []pw.Sink
	for _, s := range sinks {
		if pw.IsExternalOutputSink(s, true) && !pw.IsExternalOutputSink(s, false) {
			headsets = append(headsets, s)
		}
	}
	def := hPickOption{ID: "", TKey: "headset_output"}
	if len(headsets) > 0 {
		h := headsets[0]
		for _, s := range headsets {
			if s.Name == activeHeadset {
				h = s
				break
			}
		}
		def = hPickOption{ID: "", Label: label(h)}
	}
	out := []hPickOption{def}
	for _, s := range sinks {
		if pw.IsExternalOutputSink(s, false) {
			out = append(out, hPickOption{ID: s.Name, Label: label(s)})
		}
	}
	return out
}

// hOutputSelectorOptions is OutputSelector._available.
func hOutputSelectorOptions(sinks []pw.Sink) []hPickOption {
	unstable := pw.UnstableNicks(sinks)
	out := []hPickOption{}
	for _, s := range sinks {
		if !pw.IsExternalOutputSink(s, true) {
			continue
		}
		l := pw.SinkLabel(s, unstable)
		if l == "" {
			l = s.Name
		}
		out = append(out, hPickOption{ID: s.Name, Label: l})
	}
	return out
}

// hOutputMemory is output_memory.OutputMemory.
type hOutputMemory struct{ Order []string }

const hMaxRemembered = 12

func (m *hOutputMemory) remember(id string) {
	if id == "" {
		return
	}
	m.Order = slices.DeleteFunc(m.Order, func(x string) bool { return x == id })
	m.Order = append([]string{id}, m.Order...)
	if len(m.Order) > hMaxRemembered {
		m.Order = m.Order[:hMaxRemembered]
	}
}

func (m *hOutputMemory) resolve(available []string, fallback string) string {
	for _, id := range m.Order {
		if slices.Contains(available, id) {
			return id
		}
	}
	if fallback != "" && slices.Contains(available, fallback) {
		return fallback
	}
	if len(available) > 0 {
		return available[0]
	}
	return ""
}

func (m *hOutputMemory) isFallback(resolved string) bool {
	if resolved == "" || len(m.Order) == 0 {
		return false
	}
	return resolved != m.Order[0]
}

func (m *hOutputMemory) preferred() string {
	if len(m.Order) == 0 {
		return ""
	}
	return m.Order[0]
}

// hShortLabel is output_selector._short.
func hShortLabel(label string, limit int) string {
	r := []rune(label)
	if len(r) <= limit {
		return label
	}
	return string(r[:limit-1]) + "…"
}

// ── health strip (gui/health_strip.py) ─────────────────────────────────────

type hHealthItem struct {
	Key    string `json:"key"`
	State  string `json:"state"`
	Detail string `json:"detail"`
}

type hHealthView struct {
	Items          []hHealthItem `json:"items"`
	Stalled        bool          `json:"stalled"`
	Repairing      bool          `json:"repairing"`
	AutoRepairedAt *string       `json:"auto_repaired_at"`
	Findings       []string      `json:"findings"`
}

const hRecentRepair = 10 * time.Minute

// hParseISO is datetime.fromisoformat for what the daemon writes.
func hParseISO(v any) (time.Time, bool, bool) {
	s, ok := v.(string)
	if !ok {
		return time.Time{}, false, false
	}
	for _, layout := range []string{
		"2006-01-02T15:04:05.999999999Z07:00", "2006-01-02T15:04:05Z07:00",
		"2006-01-02 15:04:05.999999999Z07:00", "2006-01-02 15:04:05Z07:00",
		"2006-01-02T15:04Z07:00",
	} {
		if t, err := time.Parse(layout, s); err == nil {
			return t, true, true
		}
	}
	for _, layout := range []string{
		"2006-01-02T15:04:05.999999999", "2006-01-02T15:04:05", "2006-01-02 15:04:05.999999999",
		"2006-01-02 15:04:05", "2006-01-02T15:04", "2006-01-02",
	} {
		if t, err := time.ParseInLocation(layout, s, time.Local); err == nil {
			return t, false, true
		}
	}
	return time.Time{}, false, false
}

// hHealthViewOf is health_view. now is the current time.
func hHealthViewOf(h map[string]any, now time.Time) hHealthView {
	str := func(k string) string { s, _ := h[k].(string); return s }
	pw, fc, transport, headset := str("pipewire"), str("filter_chain"), h["transport"], str("headset")
	pwState := map[string]string{"ok": "ok", "stalled": "bad", "repairing": "warn"}[pw]
	fcState := map[string]string{"ok": "ok", "down": "bad"}[fc]
	usb := "unknown"
	tr, _ := transport.(string)
	if tr == "libusb" || tr == "hidraw" {
		usb = "ok"
		if f, ok := h["consecutive_failures"].(float64); ok && f > 0 {
			usb = "warn"
		}
	}
	hs := map[string]string{"online": "ok", "offline": "warn"}[headset]
	or := func(s string) string {
		if s == "" {
			return "unknown"
		}
		return s
	}
	v := hHealthView{
		Items: []hHealthItem{
			{"pipewire", or(pwState), ""}, {"filter_chain", or(fcState), ""},
			{"usb", usb, tr}, {"headset", or(hs), ""},
		},
		Stalled: pw == "stalled", Repairing: pw == "repairing", Findings: []string{},
	}
	if fl, ok := h["settings_findings"].([]any); ok {
		for _, f := range fl {
			if hAnyTruthy(f) {
				s := hAnyStr(f)
				if s == "" {
					if b, _ := f.([]byte); b != nil {
						s = string(b)
					}
				}
				v.Findings = append(v.Findings, s)
			}
		}
	}
	if last, ok := h["last_repair"].(map[string]any); ok && hAnyTruthy(last["auto"]) && hAnyTruthy(last["ok"]) {
		if at, aware, ok := hParseISO(last["at"]); ok {
			cur := now
			if !aware {
				cur = time.Date(now.Year(), now.Month(), now.Day(), now.Hour(), now.Minute(), now.Second(), now.Nanosecond(), time.Local)
				at = time.Date(at.Year(), at.Month(), at.Day(), at.Hour(), at.Minute(), at.Second(), at.Nanosecond(), time.Local)
			}
			d := cur.Sub(at)
			if d >= 0 && d < hRecentRepair {
				s := at.Format("15:04")
				v.AutoRepairedAt = &s
			}
		}
	}
	return v
}
