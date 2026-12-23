package server

// API of the Channels (hm) page: gui/home_page.py's PulseAudio poll, the
// card actions, the other-applications list, the Streamer-mode mix, the
// ChatMix bar, the card pickers (Mic input, channel/Output devices, EQ
// presets), the health strip and the profile bar.

import (
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"os"
	"slices"
	"strings"
	"sync"
	"time"

	"github.com/loteran/arctis-sound-manager/go/internal/general"
	"github.com/loteran/arctis-sound-manager/go/internal/pw"
	"github.com/loteran/arctis-sound-manager/go/internal/pwconf"
	"github.com/loteran/arctis-sound-manager/go/internal/pyfmt"

	"gopkg.in/yaml.v3"
)

// homeState is what HomePage keeps between polls.
type homeState struct {
	mu sync.Mutex

	tools *pw.Tools

	hidden     map[string]bool
	hiddenInit bool

	comboTick   int
	nativeCache []pw.NativeStream

	// Sinks remembered from the last poll (self._sink_game, ...): names.
	sinkGame, sinkChat, sinkMedia, sinkAux, sinkMaster, sinkExt, sourceMic string
	balance                                                                [2]float64
	physicalOut                                                            string

	// _MicInputPicker
	micPending *string
	micLabels  map[string]string

	// ChannelOutputSelector per channel, OutputSelector for "output".
	chanSel map[string]*hChanSelector
	outSel  *hOutSelector
	selOnce sync.Once

	// Streamer mode apply (debounced 100 ms, one at a time).
	streamTimer   *time.Timer
	streamRunning bool
	streamPending bool
}

var hm = &homeState{balance: [2]float64{1, 1}, chanSel: map[string]*hChanSelector{}}

func (h *homeState) t() *pw.Tools {
	if h.tools == nil {
		h.tools = pw.NewTools(homeCfg())
	}
	return h.tools
}

func homeLog(s *Server) *slog.Logger {
	if s != nil && s.Log != nil {
		return s.Log.With("page", "home")
	}
	return slog.Default()
}

// ── pactl ──────────────────────────────────────────────────────────────────

func (h *homeState) pactl(args ...string) ([]byte, error) {
	r, err := h.t().Run.Run(pw.Cmd{Argv: append([]string{"pactl"}, args...), Timeout: 10 * time.Second})
	if err != nil {
		return nil, err
	}
	if r.Code != 0 {
		return nil, fmt.Errorf("pactl %s: exit %d: %s", strings.Join(args, " "), r.Code, strings.TrimSpace(string(r.Stderr)))
	}
	return r.Stdout, nil
}

type hRawState struct {
	State      string          `json:"state"`
	ChannelMap string          `json:"channel_map"`
	Source     *int64          `json:"source"`
	Index      int64           `json:"index"`
	Properties json.RawMessage `json:"properties"`
}

// hParseHSinks is ParseSinks plus state and channel names.
func hParseHSinks(b []byte) ([]hHSink, error) {
	sinks, err := pw.ParseSinks(b)
	if err != nil {
		return nil, err
	}
	var raw []hRawState
	if err := json.Unmarshal(b, &raw); err != nil {
		return nil, err
	}
	out := make([]hHSink, len(sinks))
	for i, s := range sinks {
		out[i] = hHSink{Sink: s}
		if i < len(raw) {
			out[i].State = strings.ToLower(raw[i].State)
			if raw[i].ChannelMap != "" {
				out[i].Channels = strings.Split(raw[i].ChannelMap, ",")
			}
		}
	}
	return out, nil
}

func (h *homeState) sinks() ([]hHSink, error) {
	b, err := h.pactl("--format=json", "list", "sinks")
	if err != nil {
		return nil, err
	}
	return hParseHSinks(b)
}

func (h *homeState) sources() ([]hHSink, error) {
	b, err := h.pactl("--format=json", "list", "sources")
	if err != nil {
		return nil, err
	}
	return hParseHSinks(b)
}

type hSourceOutput struct {
	Index  int64
	Source int64
	Props  map[string]string
}

func (h *homeState) sourceOutputs() ([]hSourceOutput, error) {
	b, err := h.pactl("--format=json", "list", "source-outputs")
	if err != nil {
		return nil, err
	}
	// Same shape as sink-inputs with "source" for "sink".
	var raw []hRawState
	if err := json.Unmarshal(b, &raw); err != nil {
		return nil, err
	}
	sis, _ := pw.ParseSinkInputs(b)
	out := make([]hSourceOutput, len(raw))
	for i, r := range raw {
		out[i] = hSourceOutput{Index: r.Index, Source: -1}
		if r.Source != nil {
			out[i].Source = *r.Source
		}
		if i < len(sis) {
			out[i].Props = sis[i].Props
		}
	}
	return out, nil
}

func hPlainSinks(hs []hHSink) []pw.Sink {
	out := make([]pw.Sink, len(hs))
	for i, s := range hs {
		out[i] = s.Sink
	}
	return out
}

func hRawVol(v float64) string {
	raw := hPyRound(v * 65536)
	if raw > 99957 {
		raw = 99957
	}
	if raw < 0 {
		raw = 0
	}
	return fmt.Sprint(raw)
}

// setVolumes is pulse.volume_set(obj, PulseVolumeInfo(values)).
func (h *homeState) setVolumes(kind string, index int64, values []float64) error {
	args := []string{"set-" + kind + "-volume", fmt.Sprint(index)}
	for _, v := range values {
		args = append(args, hRawVol(v))
	}
	_, err := h.pactl(args...)
	return err
}

// setAll is pulse.volume_set_all_chans.
func (h *homeState) setAll(kind string, s hHSink, v float64) error {
	n := len(s.Volume)
	if n == 0 {
		n = 1
	}
	vals := make([]float64, n)
	for i := range vals {
		vals[i] = v
	}
	return h.setVolumes(kind, s.Index, vals)
}

// ── daemon helpers ─────────────────────────────────────────────────────────

// hChangeSetting is DbusWrapper.change_setting: SetSetting(name,
// json.dumps(value)) off the caller's thread, errors logged.
func hChangeSetting(log *slog.Logger, name string, value any) {
	go func() {
		if _, err := CallDaemon("Settings", "SetSetting", 5*time.Second, name, pyfmt.Dumps(value)); err != nil {
			log.Error("Error in change_setting", "err", err)
		}
	}()
}

// hSetSetting is hChangeSetting for a change whose outcome the page shows.
func hSetSetting(name string, value any) error {
	v, err := CallDaemon("Settings", "SetSetting", 5*time.Second, name, pyfmt.Dumps(value))
	if err != nil {
		return err
	}
	if ok, isBool := v.(bool); isBool && !ok {
		return fmt.Errorf("the service refused %s", name)
	}
	return nil
}

// hPicked is a picker's answer: {ok}, the reason of a failure in the log.
func hPicked(log *slog.Logger, what string, err error) map[string]any {
	if err != nil {
		log.Error("could not switch "+what, "err", err)
	}
	return map[string]any{"ok": err == nil}
}

func hHasOption(opts []hPickOption, id string) bool {
	return slices.ContainsFunc(opts, func(d hPickOption) bool { return d.ID == id })
}

// hPickOutput is OutputSelector._on_picked + SonarPage._on_output_device_changed.
func hPickOutput(s *Server, log *slog.Logger, id string) error {
	hm.mu.Lock()
	hm.startSelectors(log)
	o := hm.outSel
	if id == "" || !hHasOption(o.devices, id) {
		hm.mu.Unlock()
		return fmt.Errorf("output %q is no longer there", id)
	}
	hs, _ := hm.sinks()
	hm.mu.Unlock()

	// The daemon and PipeWire can take seconds: not under the page's lock.
	if err := hSetSetting("external_output_device", hCanonicalDeviceID(hPlainSinks(hs), id)); err != nil {
		return err
	}
	hm.mu.Lock()
	o.selectID(id)
	o.memory.remember(id)
	if err := o.memory.save(); err != nil {
		log.Warn("could not save the output preference", "err", err)
	}
	o.pendingPick, o.pendingTicks = &id, 0
	o.current = &id
	o.updateNote()
	hm.mu.Unlock()
	if err := hSwitchOutput(s, id); err != nil {
		return err
	}
	s.Publish("home-output", map[string]any{"channel": "output", "id": id})
	return nil
}

// hPickChannelOutput is ChannelOutputSelector's pick: set_channel_output.
func hPickChannelOutput(s *Server, log *slog.Logger, channel, id string) error {
	hm.mu.Lock()
	hm.startSelectors(log)
	err := func() error {
		sel := hm.chanSel[channel]
		if sel == nil {
			return fmt.Errorf("unknown channel %q", channel)
		}
		if !hHasOption(sel.devices, id) {
			return fmt.Errorf("output %q is no longer there", id)
		}
		data := hLoadChannelOutputs()
		if id != "" {
			data.Set(channel, id)
		} else {
			data.Delete(channel)
		}
		if err := hSaveChannelOutputs(data); err != nil {
			return err
		}
		sel.selectID(id)
		sel.current = id
		return nil
	}()
	hm.mu.Unlock()
	if err != nil {
		return err
	}
	if _, err := CallDaemon("Config", "ApplyChannelOutputs", 30*time.Second); err != nil {
		return err
	}
	s.Publish("home-output", map[string]any{"channel": channel, "id": id})
	return nil
}

// hSwitchOutput moves the Output channel to device; when its live link cannot
// be moved the chain is rebuilt, as the Equalizer page does.
func hSwitchOutput(s *Server, device string) error {
	present := false
	for _, sk := range eqSinks(s) {
		present = present || sk.Name == device
	}
	if !present {
		return fmt.Errorf("output %s is no longer there", device)
	}
	if !applyOutputTarget(s, device, true) {
		return nil
	}
	if eqCurrentMode() != "sonar" {
		return nil // no Output chain to move: it is built with the new target
	}
	b, v, a := macroTriple(eqLoadMacro("output"))
	if !eqApply(s, "output", activeBands("output"), b, v, a, device) {
		return errors.New("rebuilding the Output chain failed")
	}
	// An unchanged chain is not restarted: see whether it plays there now.
	for i := 0; ; i++ {
		if !applyOutputTarget(s, device, true) {
			return nil
		}
		if i == 5 {
			return errors.New("the Output chain is not running")
		}
		time.Sleep(500 * time.Millisecond)
	}
}

func hDecode[T any](raw json.RawMessage) (T, error) {
	var a T
	if len(raw) == 0 || string(raw) == "null" {
		return a, nil
	}
	err := json.Unmarshal(raw, &a)
	return a, err
}

// ── poll ───────────────────────────────────────────────────────────────────

type hPollArgs struct {
	General     map[string]any `json:"general"`
	PhysicalOut string         `json:"physical_out"`
}

type hCardsOut map[string][]hAppRow

type hPollOut struct {
	Pulse      bool              `json:"pulse"`
	Connected  bool              `json:"connected"`
	Volumes    map[string]*int   `json:"volumes"`
	ExtName    string            `json:"ext_name"`
	ExtPresent bool              `json:"ext_present"`
	MicPresent bool              `json:"mic_present"`
	Chatmix    *int              `json:"chatmix"`
	Apps       hCardsOut         `json:"apps"`
	MicApps    []hAppRow         `json:"mic_apps"`
	Unassigned []hUnassignedRow  `json:"unassigned"`
	HiddenN    int               `json:"hidden_count"`
	Presets    map[string]any    `json:"presets"`
	Outputs    map[string]string `json:"outputs"`
	OutputNote string            `json:"output_note"`
	MicLabel   string            `json:"mic_label"`
	Error      string            `json:"error,omitempty"`
}

func hIp(n int) *int { return &n }

// hRefreshEQPresets is _refresh_eq_presets: per card, nil when the EQ is not
// in Sonar mode, else the favorites and the active preset.
func hRefreshEQPresets() map[string]any {
	out := map[string]any{}
	sonar := hCurrentEQMode() == "sonar"
	for _, ch := range []string{"game", "chat", "media", "aux", "output"} {
		if !sonar {
			out[ch] = nil
			continue
		}
		active := hGetSonarActivePreset(ch)
		if active == "" {
			active = "Flat"
		}
		out[ch] = map[string]any{"names": hListSonarChannelPresets(ch), "active": active}
	}
	return out
}

func (h *homeState) loadHidden() map[string]bool {
	if !h.hiddenInit {
		h.hidden = hLoadHiddenApps()
		h.hiddenInit = true
	}
	return h.hidden
}

func (h *homeState) poll(s *Server, a hPollArgs) hPollOut {
	log := homeLog(s)
	h.mu.Lock()
	defer h.mu.Unlock()
	if a.General != nil {
		h.balance = hBalanceLevels(a.General)
	}
	h.physicalOut = a.PhysicalOut
	out := hPollOut{Volumes: map[string]*int{}, Apps: hCardsOut{}, MicApps: []hAppRow{}, Unassigned: []hUnassignedRow{},
		Presets: hRefreshEQPresets(), Outputs: map[string]string{}}
	h.startSelectors(log)
	for ch, sel := range h.chanSel {
		out.Outputs[ch] = sel.currentLabel()
	}
	out.Outputs["output"] = h.outSel.currentLabel()
	out.OutputNote = h.outSel.note

	sinks, err := h.sinks()
	if err != nil {
		out.Error = err.Error()
		return out
	}
	out.Pulse = true
	game, chat, media := hChannelSink(sinks, hGameSinkName), hChannelSink(sinks, hChatSinkName), hChannelSink(sinks, hMediaSinkName)
	if game == nil && chat == nil && media == nil {
		return out
	}
	out.Connected = true
	for _, c := range []struct {
		key  string
		s    *hHSink
		name *string
	}{{"game", game, &h.sinkGame}, {"chat", chat, &h.sinkChat}, {"media", media, &h.sinkMedia}} {
		if c.s != nil {
			out.Volumes[c.key] = hIp(hVolPct(c.s.Volume))
			*c.name = c.s.Name
		}
	}
	for i := range sinks {
		if sinks[i].Name == hAuxSinkName {
			out.Volumes["aux"] = hIp(hVolPct(sinks[i].Volume))
			h.sinkAux = hAuxSinkName
			break
		}
	}
	inputs, err := h.t().PulseSinkInputs()
	if err != nil {
		out.Error = err.Error()
		out.Pulse, out.Connected = false, false
		return out
	}
	channels := General(log).ChatmixChannels()
	levels := pw.MixStreamLevels(inputs)
	if pos, ok := hChatmixBarPosition(levels, levels["chat"], channels); ok {
		out.Chatmix = &pos
	}
	if m := hHeadsetSink(sinks); m != nil {
		out.Volumes["master"] = hIp(hPyRound(hMainVolume(*m, h.balance) * 100))
		h.sinkMaster = m.Name
	}
	nick, _ := a.General["external_output_device"].(string)
	ext := hExtSink(sinks, nick)
	if ext != nil {
		out.Volumes["ext"] = hIp(hVolPct(ext.Volume))
		name := ext.Props["node.description"]
		if name == "" {
			name = ext.Props["node.nick"]
		}
		out.ExtName = name
		out.ExtPresent = true
		h.sinkExt = ext.Name
	}
	shown := map[string]bool{}
	for _, si := range inputs {
		shown[si.Props["application.name"]] = true
	}
	rows := hCardsOut{
		"game":  hUpdateApps(inputs, hChannelSinks(sinks, hGameSinkName)),
		"chat":  hUpdateApps(inputs, hChannelSinks(sinks, hChatSinkName)),
		"media": hUpdateApps(inputs, hChannelSinks(sinks, hMediaSinkName)),
		"aux":   hUpdateApps(inputs, hChannelSinks(sinks, hAuxSinkName)),
		"ext":   {},
	}
	if ext != nil {
		extSinks := []hHSink{*ext}
		for _, s := range sinks {
			if s.Name == hOutputEQSink {
				extSinks = append(extSinks, s)
				break
			}
		}
		rows["ext"] = hUpdateApps(inputs, extSinks)
	}
	h.comboTick++
	if h.comboTick%4 == 1 {
		if data, ok := h.t().PwDumpOrNone(); ok {
			h.nativeCache = pw.NativeStreams(data)
		} else {
			h.nativeCache = nil
		}
	}
	for card, r := range hNativeApps(h.nativeCache, shown, h.sinkExt) {
		rows[card] = append(rows[card], r...)
	}
	out.Apps = rows
	hidden := h.loadHidden()
	out.Unassigned = hCollectUnassigned(inputs, sinks, ext, hidden)
	out.HiddenN = len(hidden)
	h.pollMic(log, &out)
	return out
}

// pollMic is HomePage._poll_mic.
func (h *homeState) pollMic(log *slog.Logger, out *hPollOut) {
	sources, err := h.sources()
	if err != nil {
		log.Debug("could not poll the mic", "err", err)
		return
	}
	var src *hHSink
	for i := range sources {
		if sources[i].Name == hMicroEQSource {
			src = &sources[i]
			break
		}
	}
	if src == nil {
		info, err := h.t().PulseServerInfo()
		if err != nil {
			return
		}
		if info.DefaultSourceName != nil {
			for i := range sources {
				if sources[i].Name == *info.DefaultSourceName {
					src = &sources[i]
					break
				}
			}
		}
	}
	out.MicLabel = h.micLabel(sources)
	if src == nil {
		h.sourceMic = ""
		return
	}
	h.sourceMic = src.Name
	out.MicPresent = true
	out.Volumes["mic"] = hIp(hVolPct(src.Volume))
	sos, err := h.sourceOutputs()
	if err != nil {
		return
	}
	for _, so := range sos {
		if so.Source != src.Index || !hIsRecorder(so.Props) {
			continue
		}
		out.MicApps = append(out.MicApps, hAppRow{hFriendlyAppName(so.Props), so.Index, hPyIntStr(so.Props["application.process.id"]), hIconHint(so.Props)})
	}
}

// ── Mic input picker (_MicInputPicker) ─────────────────────────────────────

func (h *homeState) micSetting(log *slog.Logger) string {
	saved, _ := General(log).Get("micro_input_source").(string)
	if saved == "" {
		saved = "__auto__"
	}
	if h.micPending == nil {
		return saved
	}
	if saved == *h.micPending {
		h.micPending = nil
		return saved
	}
	return *h.micPending
}

func (h *homeState) micOptions(sources []hHSink) []hPickOption {
	out := []hPickOption{{ID: "__auto__", TKey: "settings_values.micro_source_auto"},
		{ID: "__manual__", TKey: "settings_values.micro_source_manual"}}
	for _, o := range pw.MicroSourceOptions(hPlainSinks(sources)) {
		out = append(out, hPickOption{ID: o.ID, Label: o.Name})
	}
	h.micLabels = map[string]string{}
	for _, o := range out {
		h.micLabels[o.ID] = o.Label
	}
	return out
}

// micLabel is current_label(); the two synthetic entries come back as
// "\x00section.key" for the page to translate.
func (h *homeState) micLabel(sources []hHSink) string {
	cur := h.micSetting(slog.Default())
	if _, ok := h.micLabels[cur]; !ok {
		h.micOptions(sources)
	}
	switch cur {
	case "__auto__":
		return "\x00settings_values.micro_source_auto"
	case "__manual__":
		return "\x00settings_values.micro_source_manual"
	}
	if l, ok := h.micLabels[cur]; ok {
		return l
	}
	return cur
}

// ── channel output selectors (ChannelOutputSelector / OutputSelector) ─────

type hChanSelector struct {
	channel string
	devices []hPickOption
	current string
	index   int // the combo's current index
}

func (c *hChanSelector) refresh(sinks []pw.Sink, active string) {
	devs := hChannelOutputOptions(sinks, active)
	if !slices.Equal(devs, c.devices) {
		c.devices = devs
		c.index = 0
		c.selectID(c.current)
	}
	cur := ""
	if v, ok := hLoadChannelOutputs().Get(c.channel); ok {
		cur = hPyStr(v)
		if s, ok := v.(string); ok {
			cur = s
		}
	}
	if cur != c.current {
		c.current = cur
		c.selectID(cur)
	}
}

func (c *hChanSelector) selectID(id string) {
	for i, d := range c.devices {
		if d.ID == id {
			c.index = i
			return
		}
	}
}

func (c *hChanSelector) currentLabel() string {
	if c.index < len(c.devices) {
		d := c.devices[c.index]
		if d.Label == "" && d.TKey != "" {
			return "\x00ui." + d.TKey
		}
		return d.Label
	}
	return ""
}

type hOutSelector struct {
	memory       *hOutputMemory
	devices      []hPickOption
	labels       map[string]string
	current      *string
	onConfigured bool
	pendingPick  *string
	pendingTicks int
	synced       bool
	index        int
	note         string
}

const hPendingMaxTicks = 6

func hReadExternalOutputSetting() string {
	b, err := os.ReadFile(general.Path())
	if err != nil {
		return ""
	}
	var m map[string]any
	if yaml.Unmarshal(b, &m) != nil {
		return ""
	}
	s, _ := m["external_output_device"].(string)
	return s
}

func (o *hOutSelector) refresh(h *homeState, log *slog.Logger, sinks []pw.Sink) {
	devs := hOutputSelectorOptions(sinks)
	if !slices.Equal(devs, o.devices) {
		o.devices = devs
		for _, d := range devs {
			o.labels[d.ID] = d.Label
		}
		o.index = 0
		if o.current != nil {
			o.selectID(*o.current)
		}
	}
	wasOnConfigured := o.onConfigured
	configured := ""
	if nick := hReadExternalOutputSetting(); nick != "" {
		for _, s := range sinks {
			if nick == s.Name || nick == s.Props["node.nick"] {
				configured = s.Name
				break
			}
		}
	}
	if o.pendingPick != nil {
		if configured == *o.pendingPick {
			o.pendingPick, o.pendingTicks = nil, 0
		} else {
			o.pendingTicks++
			if o.pendingTicks > hPendingMaxTicks {
				o.pendingPick, o.pendingTicks = nil, 0
			} else {
				configured = *o.pendingPick
			}
		}
	}
	o.onConfigured = configured != ""
	resolved := configured
	if resolved == "" {
		ids := make([]string, len(o.devices))
		headset := ""
		for i, d := range o.devices {
			ids[i] = d.ID
			if headset == "" && strings.Contains(d.ID, "SteelSeries") {
				headset = d.ID
			}
		}
		resolved = o.memory.resolve(ids, headset)
	}
	if o.current == nil || resolved != *o.current {
		first := o.current == nil && !o.synced
		r := resolved
		o.current = &r
		o.selectID(resolved)
		if configured != "" && resolved == configured {
			o.synced = true
			if !first && !wasOnConfigured {
				log.Info("configured output is back — relinking", "sink", resolved)
				h.retargetOutput(log, resolved)
			}
			o.updateNote()
			return
		}
		if resolved != "" && !first {
			log.Info("output resolved (automatic)", "sink", resolved)
			h.retargetOutput(log, resolved)
		}
		o.synced = true
	}
	o.updateNote()
}

func (o *hOutSelector) selectID(id string) {
	for i, d := range o.devices {
		if d.ID == id {
			o.index = i
			return
		}
	}
}

func (o *hOutSelector) updateNote() {
	if o.onConfigured {
		o.note = ""
		return
	}
	if o.current != nil && *o.current != "" && o.memory.isFallback(*o.current) {
		pref := o.memory.preferred()
		label, ok := o.labels[pref]
		if !ok {
			label = pref
		}
		o.note = "\x00" + hShortLabel(label, 28)
		return
	}
	o.note = ""
}

func (o *hOutSelector) currentLabel() string {
	if len(o.devices) == 0 {
		return "\x00ui.output_none"
	}
	if o.index < len(o.devices) {
		return o.devices[o.index].Label
	}
	return ""
}

// retargetOutput is SonarPage._apply_output_target: move the Output
// channel's live link. The EQ-rebuild fallback stays with the Equalizer page.
func (h *homeState) retargetOutput(log *slog.Logger, device string) {
	go func() {
		if !h.t().RetargetOutput(device, nil) {
			log.Info("retarget failed — the Output chain needs a rebuild (Equalizer page)", "sink", device)
		}
	}()
}

// startSelectors builds the pickers once and keeps refreshing them every
// 5 s from then on, like the Equalizer page's always-running selectors.
func (h *homeState) startSelectors(log *slog.Logger) {
	h.selOnce.Do(func() {
		for _, ch := range []string{"game", "chat", "media", "aux"} {
			h.chanSel[ch] = &hChanSelector{channel: ch}
		}
		h.outSel = &hOutSelector{memory: hLoadOutputMemory(), labels: map[string]string{}}
		h.refreshSelectors(log)
		go func() {
			for range time.Tick(5 * time.Second) {
				h.mu.Lock()
				h.refreshSelectors(log)
				h.mu.Unlock()
			}
		}()
	})
}

func (h *homeState) refreshSelectors(log *slog.Logger) {
	hs, err := h.sinks()
	var sinks []pw.Sink
	if err == nil {
		sinks = hPlainSinks(hs)
	}
	for _, sel := range h.chanSel {
		sel.refresh(sinks, h.physicalOut)
	}
	h.outSel.refresh(h, log, sinks)
}

// hCanonicalDeviceID is SonarPage._canonical_device_id.
func hCanonicalDeviceID(sinks []pw.Sink, node string) string {
	unstable := pw.UnstableNicks(sinks)
	for _, s := range sinks {
		if s.Name == node {
			if id := pw.SinkIdentity(s, unstable); id != "" {
				return id
			}
			return node
		}
	}
	return node
}

// ── stream mix (Streamer mode) ─────────────────────────────────────────────

func hStreamEnv() *pwconf.Env {
	hm, _ := os.UserHomeDir()
	return &pwconf.Env{Home: hm}
}

// hStreamControls is stream_mix_controls in its dict order.
func hStreamControls(st map[string]pwconf.StreamChannelState) []pw.Control {
	var out []pw.Control
	for i, ch := range pwconf.StreamChannels {
		c := st[ch]
		g := pwconf.StreamGain(c.Volume, c.Muted)
		out = append(out, pw.Control{Key: fmt.Sprintf("mixL:Gain %d", i+1), Value: g},
			pw.Control{Key: fmt.Sprintf("mixR:Gain %d", i+1), Value: g})
	}
	return out
}

func (h *homeState) scheduleStreamApply(log *slog.Logger) {
	if h.streamTimer != nil {
		h.streamTimer.Stop()
	}
	h.streamTimer = time.AfterFunc(100*time.Millisecond, func() { h.runStreamApply(log) })
}

func (h *homeState) runStreamApply(log *slog.Logger) {
	h.mu.Lock()
	if h.streamRunning {
		h.streamPending = true
		h.mu.Unlock()
		return
	}
	h.streamRunning = true
	h.mu.Unlock()
	go func() {
		if !h.t().SetFilterControls(pwconf.StreamMixInputNode, hStreamControls(hStreamEnv().LoadStreamMix())) {
			log.Debug("apply_stream_mix: node not in the graph")
		}
		h.mu.Lock()
		h.streamRunning = false
		again := h.streamPending
		h.streamPending = false
		if again {
			h.scheduleStreamApply(log)
		}
		h.mu.Unlock()
	}()
}

// ── stream moves ───────────────────────────────────────────────────────────

// moveStream is _on_stream_drop.
func (h *homeState) moveStream(log *slog.Logger, si int64, app string, pid int, target string) error {
	sinks, err := h.sinks()
	if err != nil {
		return err
	}
	var tgt *hHSink
	for i := range sinks {
		if sinks[i].Name == target {
			tgt = &sinks[i]
			break
		}
	}
	if tgt == nil {
		log.Warn("Sink not found", "sink", target)
		return nil
	}
	inputs, err := h.t().PulseSinkInputs()
	if err != nil {
		return err
	}
	var found *pw.SinkInput
	for i := range inputs {
		if inputs[i].Index == si {
			found = &inputs[i]
			break
		}
	}
	key := hStreamOverrideKey(found, app)
	if err := h.t().MoveSinkInput(si, tgt.Index); err != nil {
		log.Warn("Error moving stream", "err", err)
		return nil
	}
	log.Info("Moved stream", "app", app, "pid", pid, "sink", target, "key", key)
	o := hLoadOverrides()
	o.Set(key, target)
	if err := hSaveOverrides(o); err != nil {
		log.Warn("Error moving stream", "err", err)
	}
	return nil
}

// ── handlers ───────────────────────────────────────────────────────────────

func init() {
	// hm.poll {general, physical_out} → one _poll_volumes tick.
	Handle("home.poll", func(s *Server, raw json.RawMessage) (any, error) {
		a, err := hDecode[hPollArgs](raw)
		if err != nil {
			return nil, err
		}
		return hm.poll(s, a), nil
	})

	// hm.set_volume {card, value}: a card slider moved.
	Handle("home.set_volume", func(s *Server, raw json.RawMessage) (any, error) {
		a, err := hDecode[struct {
			Card  string `json:"card"`
			Value int    `json:"value"`
		}](raw)
		if err != nil {
			return nil, err
		}
		return nil, hm.setVolume(homeLog(s), a.Card, a.Value)
	})

	// hm.move_stream {si, app, pid, target}: target a sink name, or "@ext"
	// for the Output card (_on_stream_drop_ext).
	Handle("home.move_stream", func(s *Server, raw json.RawMessage) (any, error) {
		a, err := hDecode[struct {
			SI     int64  `json:"si"`
			App    string `json:"app"`
			PID    int    `json:"pid"`
			Target string `json:"target"`
		}](raw)
		if err != nil {
			return nil, err
		}
		log := homeLog(s)
		target := a.Target
		if target == "@ext" {
			target = ""
			if sinks, err := hm.sinks(); err == nil {
				for _, sk := range sinks {
					if sk.Name == hOutputEQSink {
						target = hOutputEQSink
					}
				}
			}
			if target == "" {
				hm.mu.Lock()
				target = hm.sinkExt
				hm.mu.Unlock()
			}
			if target == "" {
				return nil, nil
			}
		}
		return nil, hm.moveStream(log, a.SI, a.App, a.PID, target)
	})

	// hm.dismiss_app {key} / hm.unhide_all: the other-applications list.
	Handle("home.dismiss_app", func(s *Server, raw json.RawMessage) (any, error) {
		a, err := hDecode[struct {
			Key string `json:"key"`
		}](raw)
		if err != nil {
			return nil, err
		}
		hm.mu.Lock()
		defer hm.mu.Unlock()
		hid := hm.loadHidden()
		hid[a.Key] = true
		return nil, hSaveHiddenApps(hid)
	})
	Handle("home.unhide_all", func(s *Server, _ json.RawMessage) (any, error) {
		hm.mu.Lock()
		defer hm.mu.Unlock()
		hm.hidden = map[string]bool{}
		hm.hiddenInit = true
		return nil, hSaveHiddenApps(hm.hidden)
	})

	// hm.chatmix_apply {position}: the ChatMix bar moved.
	Handle("home.chatmix_apply", func(s *Server, raw json.RawMessage) (any, error) {
		a, err := hDecode[struct {
			Position int `json:"position"`
		}](raw)
		if err != nil {
			return nil, err
		}
		chPct, chatPct := hChatmixBarToPercentages(a.Position)
		channels := General(homeLog(s)).ChatmixChannels()
		if err := hm.t().ApplyMixToStreams(chPct, chatPct, channels); err != nil {
			homeLog(s).Warn("could not apply the ChatMix bar", "err", err)
		}
		return nil, nil
	})

	// hm.chatmix_toggle {channel, enabled} → the updated chatmix_channels.
	Handle("home.chatmix_toggle", func(s *Server, raw json.RawMessage) (any, error) {
		a, err := hDecode[struct {
			Channel string `json:"channel"`
			Enabled bool   `json:"enabled"`
		}](raw)
		if err != nil {
			return nil, err
		}
		log := homeLog(s)
		g := General(log)
		updated := []any{}
		if l, ok := g.Get("chatmix_channels").([]any); ok {
			updated = append(updated, l...)
		}
		has := slices.Contains(updated, any(a.Channel))
		if a.Enabled && !has {
			updated = append(updated, a.Channel)
		} else if !a.Enabled && has {
			i := slices.Index(updated, any(a.Channel))
			updated = slices.Delete(updated, i, i+1)
		}
		if len(updated) == 0 {
			updated = []any{"game"}
		}
		if err := g.Set("chatmix_channels", updated); err != nil {
			log.Warn("could not persist chatmix_channels", "err", err)
		}
		hChangeSetting(log, "chatmix_channels", updated)
		s.Publish("settings", map[string]any{"name": "chatmix_channels", "value": updated})
		return updated, nil
	})

	// hm.set_setting {name, value, notify}: persist one general setting
	// (gs.write_to_file) and, with notify, tell the daemon (SetSetting).
	Handle("home.set_setting", func(s *Server, raw json.RawMessage) (any, error) {
		a, err := hDecode[struct {
			Name   string `json:"name"`
			Value  any    `json:"value"`
			Notify bool   `json:"notify"`
		}](raw)
		if err != nil {
			return nil, err
		}
		switch a.Name {
		case "aux_enabled", "streamer_mode", "output_channel_visible":
		default:
			return nil, fmt.Errorf("home.set_setting: %s is not a Channels page setting", a.Name)
		}
		log := homeLog(s)
		if err := General(log).Set(a.Name, a.Value); err != nil {
			log.Warn("could not persist setting", "name", a.Name, "err", err)
		}
		if a.Notify {
			hChangeSetting(log, a.Name, a.Value)
		}
		s.Publish("settings", map[string]any{"name": a.Name, "value": a.Value})
		return nil, nil
	})

	// hm.set_channel_visible {channel, visible}: hidden_channels.
	Handle("home.set_channel_visible", func(s *Server, raw json.RawMessage) (any, error) {
		a, err := hDecode[struct {
			Channel string `json:"channel"`
			Visible bool   `json:"visible"`
		}](raw)
		if err != nil {
			return nil, err
		}
		log := homeLog(s)
		g := General(log)
		hidden := []any{}
		if l, ok := g.Get("hidden_channels").([]any); ok {
			for _, c := range l {
				if c != any(a.Channel) {
					hidden = append(hidden, c)
				}
			}
		}
		if !a.Visible {
			hidden = append(hidden, a.Channel)
		}
		if err := g.Set("hidden_channels", hidden); err != nil {
			log.Warn("could not persist hidden_channels", "err", err)
		}
		s.Publish("settings", map[string]any{"name": "hidden_channels", "value": hidden})
		return hidden, nil
	})

	// hm.stream_state → stream_mix.json per channel (load_stream_mix).
	Handle("home.stream_state", func(s *Server, _ json.RawMessage) (any, error) {
		st := hStreamEnv().LoadStreamMix()
		out := map[string]any{}
		for ch, c := range st {
			out[ch] = map[string]any{"volume": c.Volume, "muted": c.Muted}
		}
		return out, nil
	})

	// hm.stream_set {channel, volume, muted}: _on_stream_changed.
	Handle("home.stream_set", func(s *Server, raw json.RawMessage) (any, error) {
		a, err := hDecode[struct {
			Channel string `json:"channel"`
			Volume  int    `json:"volume"`
			Muted   bool   `json:"muted"`
		}](raw)
		if err != nil {
			return nil, err
		}
		hStreamEnv().SaveStreamMixChannel(a.Channel, &a.Volume, &a.Muted)
		hm.mu.Lock()
		hm.scheduleStreamApply(homeLog(s))
		hm.mu.Unlock()
		return nil, nil
	})

	// hm.mic_options → the Mic card's input list and the current id.
	Handle("home.mic_options", func(s *Server, _ json.RawMessage) (any, error) {
		hm.mu.Lock()
		defer hm.mu.Unlock()
		sources, _ := hm.sources()
		opts := hm.micOptions(sources)
		return map[string]any{"options": opts, "current": hm.micSetting(homeLog(s))}, nil
	})
	// hm.mic_pick {id}: _MicInputPicker.pick.
	Handle("home.mic_pick", func(s *Server, raw json.RawMessage) (any, error) {
		a, err := hDecode[struct {
			ID string `json:"id"`
		}](raw)
		if err != nil {
			return nil, err
		}
		err = hSetSetting("micro_input_source", a.ID)
		if err == nil {
			hm.mu.Lock()
			id := a.ID
			hm.micPending = &id
			hm.mu.Unlock()
		}
		return hPicked(homeLog(s), "the microphone", err), nil
	})

	// hm.output_options {channel} → {options, current}: the card's output
	// picker (the Equalizer page's selector for that channel).
	Handle("home.output_options", func(s *Server, raw json.RawMessage) (any, error) {
		a, err := hDecode[struct {
			Channel string `json:"channel"`
		}](raw)
		if err != nil {
			return nil, err
		}
		log := homeLog(s)
		hm.mu.Lock()
		defer hm.mu.Unlock()
		hm.startSelectors(log)
		hm.refreshSelectors(log)
		if a.Channel == "output" {
			cur := ""
			if hm.outSel.current != nil {
				cur = *hm.outSel.current
			}
			return map[string]any{"options": hm.outSel.devices, "current": cur}, nil
		}
		sel := hm.chanSel[a.Channel]
		if sel == nil {
			return nil, fmt.Errorf("unknown channel %q", a.Channel)
		}
		return map[string]any{"options": sel.devices, "current": sel.current}, nil
	})
	// hm.output_pick {channel, id}: picker.pick(id) → {ok}.
	Handle("home.output_pick", func(s *Server, raw json.RawMessage) (any, error) {
		a, err := hDecode[struct {
			Channel string `json:"channel"`
			ID      string `json:"id"`
		}](raw)
		if err != nil {
			return nil, err
		}
		log := homeLog(s)
		if a.Channel == "output" {
			err := hPickOutput(s, log, a.ID)
			return hPicked(log, "the output", err), nil
		}
		err = hPickChannelOutput(s, log, a.Channel, a.ID)
		return hPicked(log, "the "+a.Channel+" output", err), nil
	})

	// hm.preset_entries {channel, items} → the preset window's list with
	// each name's origin (own / community / SteelSeries).
	Handle("home.preset_entries", func(s *Server, raw json.RawMessage) (any, error) {
		a, err := hDecode[struct {
			Channel string   `json:"channel"`
			Items   []string `json:"items"`
		}](raw)
		if err != nil {
			return nil, err
		}
		return hPresetDialogEntries(a.Channel, a.Items), nil
	})

	// hm.health → health_view(GetHealth()), or nil without GetHealth.
	Handle("home.health", func(s *Server, _ json.RawMessage) (any, error) {
		v, err := CallDaemonJSON("Status", "GetHealth", 5*time.Second)
		if err != nil {
			return nil, nil
		}
		m, ok := v.(map[string]any)
		if !ok || len(m) == 0 {
			return nil, nil
		}
		return map[string]any{"view": hHealthViewOf(m, time.Now()), "raw": m}, nil
	})
	// hm.repair → RepairAudio (up to 40 s): {ok, steps, error}.
	Handle("home.repair", func(s *Server, _ json.RawMessage) (any, error) {
		v, err := CallDaemonJSON("Status", "RepairAudio", 40*time.Second)
		if m, ok := v.(map[string]any); ok && err == nil {
			return m, nil
		}
		return map[string]any{"ok": false, "steps": []any{}, "error": "unavailable"}, nil
	})
}

// setVolume is the cards' volume callbacks.
func (h *homeState) setVolume(log *slog.Logger, card string, value int) error {
	h.mu.Lock()
	names := map[string]string{"game": h.sinkGame, "chat": h.sinkChat, "media": h.sinkMedia,
		"aux": h.sinkAux, "ext": h.sinkExt, "master": h.sinkMaster}
	mic := h.sourceMic
	bal := h.balance
	h.mu.Unlock()
	v := float64(value) / 100.0
	if card == "mic" {
		if mic == "" {
			return nil
		}
		srcs, err := h.sources()
		if err != nil {
			log.Warn("Error setting mic volume", "err", err)
			return nil
		}
		for _, s := range srcs {
			if s.Name == mic {
				if err := h.setAll("source", s, v); err != nil {
					log.Warn("Error setting mic volume", "err", err)
				}
				break
			}
		}
		return nil
	}
	name, ok := names[card]
	if !ok {
		return errors.New("unknown card " + card)
	}
	if name == "" {
		return nil
	}
	sinks, err := h.sinks()
	if err != nil {
		log.Warn("Error setting volume", "err", err)
		return nil
	}
	for _, s := range sinks {
		if s.Name != name {
			continue
		}
		if card == "master" {
			// output_balance.set_main_volume
			main := max(0, min(1, v))
			if err := h.setVolumes("sink", s.Index, hBalanceChannelValues(hChannelNames(s), main, bal)); err != nil {
				log.Warn("Error setting master volume", "err", err)
			}
			return nil
		}
		if err := h.setAll("sink", s, v); err != nil {
			log.Warn("Error setting volume", "err", err)
			return nil
		}
		if s.Name == hGameSinkName || s.Name == hChatSinkName || s.Name == hMediaSinkName {
			if err := hSaveChannelVolume(s.Name, value); err != nil {
				log.Warn("Could not persist volume", "node", s.Name, "err", err)
			}
		}
		return nil
	}
	return nil
}
