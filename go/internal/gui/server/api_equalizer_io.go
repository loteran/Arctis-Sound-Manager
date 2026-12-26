package server

// Equalizer page backend, part 4: output pickers (output_selector.py,
// channel_output_selector.py, channel_outputs.py, output_memory.py),
// preset import/export (preset_share.py, preset_import_dialog.py,
// preset_export_dialog.py), the save-file chooser and opening URLs.

import (
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strings"
	"sync"
	"time"

	"github.com/godbus/dbus/v5"

	"github.com/loteran/arctis-sound-manager/go/internal/pw"
	"github.com/loteran/arctis-sound-manager/go/internal/pwconf"
	"github.com/loteran/arctis-sound-manager/go/internal/pyfmt"
)

// ── OutputMemory ───────────────────────────────────────────────────────────

const outputMemoryMax = 12

func outputMemoryFile() string { return eqCfg("output_preference.json") }

type outputMemory struct{ order []string }

func loadOutputMemory() *outputMemory {
	o, ok := pyLoadObject(outputMemoryFile())
	if !ok {
		return &outputMemory{}
	}
	l, ok := o.Get("order", nil).([]any)
	if !ok {
		return &outputMemory{}
	}
	m := &outputMemory{}
	for _, e := range l {
		if s, ok := e.(string); ok {
			m.order = append(m.order, s)
		}
	}
	return m
}

func (m *outputMemory) save() {
	p := outputMemoryFile()
	mkdirFor(p)
	l := make([]any, len(m.order))
	for i, s := range m.order {
		l[i] = s
	}
	_ = writeText(p, pyDumps(pwconf.NewObject().Set("order", l), pyDumpOpts{Indent: 2}))
}

func (m *outputMemory) remember(id string) {
	if id == "" {
		return
	}
	out := []string{id}
	for _, s := range m.order {
		if s != id {
			out = append(out, s)
		}
	}
	if len(out) > outputMemoryMax {
		out = out[:outputMemoryMax]
	}
	m.order = out
}

func (m *outputMemory) resolve(available []string, fallback string) string {
	present := map[string]bool{}
	for _, a := range available {
		present[a] = true
	}
	for _, id := range m.order {
		if present[id] {
			return id
		}
	}
	if fallback != "" && present[fallback] {
		return fallback
	}
	if len(available) > 0 {
		return available[0]
	}
	return ""
}

func (m *outputMemory) isFallback(resolved string) bool {
	return resolved != "" && len(m.order) > 0 && resolved != m.order[0]
}

func (m *outputMemory) preferred() string {
	if len(m.order) > 0 {
		return m.order[0]
	}
	return ""
}

// ── OutputSelector (Output channel) ─────────────────────────────────────────

const outputPendingMaxTicks = 6

type outputSelector struct {
	mu          sync.Mutex
	memory      *outputMemory
	devices     [][2]string
	labels      map[string]string
	current     string
	onConfig    bool
	pending     string
	pendingTick int
	synced      bool
	// targetOverride is SonarChannelWidget("output")._target_override.
	targetOverride string
}

var eqOut = &outputSelector{labels: map[string]string{}}

func eqOutputTarget(s *Server) string {
	eqOut.mu.Lock()
	defer eqOut.mu.Unlock()
	return eqOut.targetOverride
}

func eqSinks(s *Server) []pw.Sink {
	sinks, err := eqTools(s.Log).PulseSinks()
	if err != nil {
		return nil
	}
	return sinks
}

// eqInitOutputTarget is SonarPage._load_output_target.
func eqInitOutputTarget(s *Server) {
	nick := strSetting(General(s.Log).Get("external_output_device"))
	for _, sk := range eqSinks(s) {
		if nick != "" {
			if nick == sk.Props["node.nick"] || nick == sk.Name {
				eqOut.mu.Lock()
				eqOut.targetOverride = sk.Name
				eqOut.mu.Unlock()
				return
			}
		} else if pw.IsExternalOutputSink(sk, false) {
			eqOut.mu.Lock()
			eqOut.targetOverride = sk.Name
			eqOut.mu.Unlock()
			return
		}
	}
}

func availableOutputs(sinks []pw.Sink) [][2]string {
	unstable := pw.UnstableNicks(sinks)
	var out [][2]string
	for _, sk := range sinks {
		if !pw.IsExternalOutputSink(sk, true) {
			continue
		}
		l := pw.SinkLabel(sk, unstable)
		if l == "" {
			l = sk.Name
		}
		out = append(out, [2]string{sk.Name, l})
	}
	return out
}

func configuredTarget(s *Server, sinks []pw.Sink) string {
	nick := strSetting(General(s.Log).Get("external_output_device"))
	if nick == "" {
		return ""
	}
	for _, sk := range sinks {
		if nick == sk.Name || nick == sk.Props["node.nick"] {
			return sk.Name
		}
	}
	return ""
}

func sameDevices(a, b [][2]string) bool {
	if len(a) != len(b) {
		return false
	}
	for i := range a {
		if a[i] != b[i] {
			return false
		}
	}
	return true
}

func shortLabel(label string) string {
	r := []rune(label)
	if len(r) <= 28 {
		return label
	}
	return string(r[:27]) + "…"
}

// refresh is OutputSelector.refresh; liveTarget is what live_target_changed
// emitted ("" when nothing).
func (o *outputSelector) refresh(s *Server, sinks []pw.Sink) (liveTarget string) {
	o.mu.Lock()
	defer o.mu.Unlock()
	if o.memory == nil {
		o.memory = loadOutputMemory()
	}
	devices := availableOutputs(sinks)
	if !sameDevices(devices, o.devices) {
		o.devices = devices
		for _, d := range devices {
			o.labels[d[0]] = d[1]
		}
	}
	wasOnConfigured := o.onConfig
	configured := configuredTarget(s, sinks)
	if o.pending != "" {
		if configured == o.pending {
			o.pending, o.pendingTick = "", 0
		} else {
			o.pendingTick++
			if o.pendingTick > outputPendingMaxTicks {
				o.pending, o.pendingTick = "", 0
			} else {
				configured = o.pending
			}
		}
	}
	o.onConfig = configured != ""
	resolved := configured
	if resolved == "" {
		ids := make([]string, len(o.devices))
		headset := ""
		for i, d := range o.devices {
			ids[i] = d[0]
			if headset == "" && strings.Contains(d[0], "SteelSeries") {
				headset = d[0]
			}
		}
		resolved = o.memory.resolve(ids, headset)
	}
	if resolved != o.current {
		first := o.current == "" && !o.synced
		o.current = resolved
		if configured != "" && resolved == configured {
			o.synced = true
			if !first && !wasOnConfigured {
				s.Log.Info("configured output " + resolved + " is back — relinking")
				return resolved
			}
			return ""
		}
		o.synced = true
		if resolved != "" && !first {
			s.Log.Info("output resolved to " + resolved + " (automatic)")
			return resolved
		}
	}
	return ""
}

func (o *outputSelector) view() map[string]any {
	o.mu.Lock()
	defer o.mu.Unlock()
	devs := make([]any, len(o.devices))
	for i, d := range o.devices {
		devs[i] = []string{d[0], d[1]}
	}
	note := ""
	if !o.onConfig && o.current != "" && o.memory != nil && o.memory.isFallback(o.current) {
		pref := o.memory.preferred()
		label, ok := o.labels[pref]
		if !ok {
			label = pref
		}
		note = shortLabel(label)
	}
	return map[string]any{"devices": devs, "current": o.current, "fallback_note": note}
}

// canonicalDeviceID is SonarPage._canonical_device_id.
func canonicalDeviceID(sinks []pw.Sink, nodeName string) string {
	unstable := pw.UnstableNicks(sinks)
	for _, sk := range sinks {
		if sk.Name == nodeName {
			if id := pw.SinkIdentity(sk, unstable); id != "" {
				return id
			}
			return nodeName
		}
	}
	return nodeName
}

// applyOutputTarget is SonarPage._apply_output_target; true when the Output
// chain must be rebuilt (the page schedules the Output channel's apply).
func applyOutputTarget(s *Server, id string, updateOverride bool) (scheduleApply bool) {
	if updateOverride {
		eqOut.mu.Lock()
		eqOut.targetOverride = id
		eqOut.mu.Unlock()
	}
	if !eqTools(s.Log).RetargetOutput(id, nil) {
		s.Log.Info("retarget failed for " + id + " — rebuilding the chain")
		return true
	}
	return false
}

// ── ChannelOutputSelector ──────────────────────────────────────────────────

func channelOutputsFile() string { return eqCfg("channel_output_devices.json") }

func loadChannelOutputs() *pwconf.Object {
	if o, ok := pyLoadObject(channelOutputsFile()); ok {
		return o
	}
	return pwconf.NewObject()
}

func saveChannelOutputs(o *pwconf.Object) error {
	p := channelOutputsFile()
	mkdirFor(p)
	tmp := strings.TrimSuffix(p, filepath.Ext(p)) + ".tmp"
	if err := writeText(tmp, pyDumps(o, pyDumpOpts{})); err != nil {
		return err
	}
	return os.Rename(tmp, p)
}

func channelOutputOptions(sinks []pw.Sink, physicalOut string) [][2]string {
	unstable := pw.UnstableNicks(sinks)
	label := func(sk pw.Sink) string {
		if l := pw.SinkLabel(sk, unstable); l != "" {
			return l
		}
		return sk.Name
	}
	var headsets []pw.Sink
	for _, sk := range sinks {
		if pw.IsExternalOutputSink(sk, true) && !pw.IsExternalOutputSink(sk, false) {
			headsets = append(headsets, sk)
		}
	}
	def := ""
	if len(headsets) > 0 {
		h := headsets[0]
		for _, sk := range headsets {
			if sk.Name == physicalOut {
				h = sk
				break
			}
		}
		def = label(h)
	}
	out := [][2]string{{"", def}} // def "" → the page shows t("headset_output")
	for _, sk := range sinks {
		if pw.IsExternalOutputSink(sk, false) {
			out = append(out, [2]string{sk.Name, label(sk)})
		}
	}
	return out
}

// ── preset_share ───────────────────────────────────────────────────────────

var deviceToTag = map[string]string{
	"game": "[Game]", "media": "[Game]", "output": "[Game]",
	"chat": "[Chat]", "micro": "[Mic]", "mic": "[Mic]",
}

var unsafeNameRE = regexp.MustCompile(`[/\\:*?"<>|\x00-\x1f]`)

func sanitizeFilename(name string) string {
	n := pyfmt.Strip(unsafeNameRE.ReplaceAllString(name, ""))
	if n == "" {
		return "Imported Preset"
	}
	return n
}

func virtualDeviceToTag(device string) string {
	if t, ok := deviceToTag[strings.ToLower(device)]; ok {
		return t
	}
	return "[Game]"
}

type importErr struct{ key, detail string }

func (e *importErr) Error() string { return e.detail }

func invalid(detail string) error { return &importErr{"import_invalid_url", detail} }

func b64Decode(s string) ([]byte, error) {
	s = strings.NewReplacer("-", "+", "_", "/").Replace(pyfmt.Strip(s))
	var clean strings.Builder
	for _, r := range s {
		if (r >= 'A' && r <= 'Z') || (r >= 'a' && r <= 'z') || (r >= '0' && r <= '9') || r == '+' || r == '/' {
			clean.WriteRune(r)
		}
	}
	return base64.RawStdEncoding.DecodeString(clean.String())
}

func b64urlEncode(b []byte) string { return base64.RawURLEncoding.EncodeToString(b) }

func pyStr(v any) string {
	switch x := v.(type) {
	case string:
		return x
	case nil:
		return "None"
	case bool:
		if x {
			return "True"
		}
		return "False"
	}
	return pyDumps(v, pyDumpOpts{})
}

func validatePresetData(data any) error {
	o, ok := data.(*pwconf.Object)
	if !ok {
		return invalid("preset data must be a JSON object")
	}
	eq, ok := o.Get("parametricEQ", nil).(*pwconf.Object)
	if !ok || eq.Len() == 0 {
		return invalid("preset is missing parametricEQ")
	}
	if _, ok := eq.M["filter1"]; !ok {
		return invalid("parametricEQ must contain at least filter1")
	}
	return nil
}

type importInfo struct {
	name, device string
	haveDevice   bool
	data         any
}

func parseLink(raw string) (*url.URL, error) {
	u, err := url.Parse(raw)
	if err != nil {
		return nil, invalid("invalid URL: " + err.Error())
	}
	return u, nil
}

func decodeASMLink(raw string) (*importInfo, error) {
	u, err := parseLink(raw)
	if err != nil {
		return nil, err
	}
	if strings.ToLower(u.Scheme) != "arctis-asm" {
		return nil, invalid(fmt.Sprintf("expected scheme 'arctis-asm', got '%s'", strings.ToLower(u.Scheme)))
	}
	q, _ := url.ParseQuery(u.RawQuery)
	d := q.Get("data")
	if d == "" {
		return nil, invalid("missing 'data' query parameter")
	}
	b, err := b64Decode(d)
	if err != nil {
		return nil, invalid("could not decode payload: " + err.Error())
	}
	payload, err := pwconf.JSONLoads(string(b))
	if err != nil {
		return nil, invalid("could not decode payload: " + err.Error())
	}
	o, ok := payload.(*pwconf.Object)
	if !ok {
		return nil, invalid("payload must be a JSON object")
	}
	if _, ok := o.M["name"]; !ok {
		return nil, invalid("payload missing 'name'")
	}
	if _, ok := o.M["data"]; !ok {
		return nil, invalid("payload missing 'data'")
	}
	if err := validatePresetData(o.M["data"]); err != nil {
		return nil, err
	}
	return &importInfo{name: pyStr(o.M["name"]), device: pyStr(o.Get("virtualAudioDevice", "game")), haveDevice: true, data: o.M["data"]}, nil
}

func isASMLink(raw string) bool {
	u, err := url.Parse(raw)
	return err == nil && strings.ToLower(u.Scheme) == "arctis-asm"
}

func isSteelSeriesLink(raw string) bool {
	u, err := url.Parse(raw)
	if err != nil {
		return false
	}
	sc := strings.ToLower(u.Scheme)
	return (sc == "https" || sc == "http") && strings.ToLower(u.Hostname()) == "www.steelseries.com"
}

func decodeSteelSeriesLink(raw string) (string, error) {
	u, err := parseLink(raw)
	if err != nil {
		return "", err
	}
	q, _ := url.ParseQuery(u.RawQuery)
	v := q.Get("url")
	if v == "" {
		return "", invalid("missing 'url' query parameter in SteelSeries link")
	}
	b, err := b64Decode(v)
	if err != nil {
		return "", invalid("could not decode CDN URL: " + err.Error())
	}
	cdn := string(b)
	if !strings.HasPrefix(cdn, "https://") {
		return "", invalid(fmt.Sprintf("decoded CDN URL does not start with https://: %q", cdn))
	}
	return cdn, nil
}

func parseSteelSeriesPayload(payload any) (*importInfo, error) {
	o, ok := payload.(*pwconf.Object)
	if !ok {
		return nil, invalid("CDN response must be a JSON object")
	}
	outer, ok := o.Get("data", nil).(*pwconf.Object)
	if !ok {
		return nil, invalid("CDN response missing 'data' object")
	}
	pd, ok := outer.Get("data", nil).(*pwconf.Object)
	if !ok {
		return nil, invalid("CDN response missing 'data.data' preset object")
	}
	name := any("Imported Preset")
	if md, ok := o.Get("metadata", nil).(*pwconf.Object); ok {
		if n := md.Get("name", nil); pwconf.Truthy(n) {
			name = n
		}
	}
	if err := validatePresetData(pd); err != nil {
		return nil, err
	}
	return &importInfo{name: pyStr(name), device: pyStr(outer.Get("virtualAudioDevice", "game")), haveDevice: true, data: pd}, nil
}

func fetchCDN(cdn string) (any, error) {
	req, err := http.NewRequest("GET", cdn, nil)
	if err != nil {
		return nil, &importErr{"import_download_failed", err.Error()}
	}
	req.Header.Set("User-Agent", "Arctis-Sound-Manager/1.0")
	resp, err := (&http.Client{Timeout: 10 * time.Second}).Do(req)
	if err != nil {
		var ne net.Error
		if errors.As(err, &ne) && ne.Timeout() {
			return nil, &importErr{"import_download_failed", "@import_timeout"}
		}
		return nil, &importErr{"import_download_failed", err.Error()}
	}
	defer resp.Body.Close()
	if resp.StatusCode >= 400 {
		return nil, &importErr{"import_download_failed", fmt.Sprintf("HTTP %d: %s", resp.StatusCode, http.StatusText(resp.StatusCode))}
	}
	raw, err := io.ReadAll(resp.Body)
	if err != nil {
		return nil, &importErr{"import_download_failed", err.Error()}
	}
	v, err := pwconf.JSONLoads(string(raw))
	if err != nil {
		return nil, &importErr{"import_download_failed", "JSON error: " + err.Error()}
	}
	return v, nil
}

// finalizeImport is PresetImportDialog._finalize_import.
func finalizeImport(channel string, info *importInfo) (string, string, error) {
	name := sanitizeFilename(info.name)
	device := channel
	if info.haveDevice {
		device = info.device
	}
	tag := virtualDeviceToTag(device)
	dir := eqCommunityDir()
	if err := os.MkdirAll(dir, 0o755); err != nil {
		return "", "", err
	}
	dest := filepath.Join(dir, name+" "+tag+".json")
	if fileExists(dest) {
		stem := name
		for n := 2; fileExists(dest); n++ {
			name = fmt.Sprintf("%s (%d)", stem, n)
			dest = filepath.Join(dir, name+" "+tag+".json")
		}
	}
	if err := writeText(dest, pyDumps(info.data, pyDumpOpts{Indent: 2, NoASCII: true})); err != nil {
		return "", "", err
	}
	return name, tag, nil
}

func importResult(channel string, info *importInfo, err error) map[string]any {
	if err == nil {
		var name, tag string
		name, tag, err = finalizeImport(channel, info)
		if err == nil {
			return map[string]any{"ok": true, "name": name, "tag": tag}
		}
	}
	var ie *importErr
	if errors.As(err, &ie) {
		return map[string]any{"ok": false, "error_key": ie.key, "detail": ie.detail}
	}
	return map[string]any{"ok": false, "error_key": "import_invalid_url", "detail": err.Error()}
}

// buildASMLink is preset_share.build_asm_link.
func buildASMLink(name, device string, data any) string {
	p := pwconf.NewObject().Set("name", name).Set("virtualAudioDevice", device).Set("data", data)
	return "arctis-asm://import?data=" + b64urlEncode([]byte(pyDumps(p, pyDumpOpts{Tight: true})))
}

// tagToDevice is SonarChannelWidget._on_export's inverted _CHANNEL_TAG.
var tagToDevice = map[string]string{"[Game]": "output", "[Chat]": "chat", "[Mic]": "micro"}

func communityShareURL(link, name string, data any) string {
	q := "submit=1&data=" + url.QueryEscape(link) + "&name=" + url.QueryEscape(name)
	if o, ok := data.(*pwconf.Object); ok {
		if vad, ok := o.Get("virtualAudioDevice", nil).(*pwconf.Object); ok {
			if c := vad.Get("channel", nil); pwconf.Truthy(c) {
				q += "&channel=" + url.QueryEscape(pyStr(c))
			}
			if d := vad.Get("device", nil); pwconf.Truthy(d) {
				q += "&device=" + url.QueryEscape(pyStr(d))
			}
		}
	}
	return "https://loteran.github.io/asm-presets/?" + q
}

// ── save-file chooser ──────────────────────────────────────────────────────

// pickSavePath asks xdg-desktop-portal (then zenity) where to save.
func pickSavePath(title, defaultPath string) (string, error) {
	if p, err := portalSaveFile(title, defaultPath); err == nil {
		return p, nil
	}
	if _, err := exec.LookPath("zenity"); err == nil {
		out, err := exec.Command("zenity", "--file-selection", "--save", "--confirm-overwrite",
			"--title="+title, "--filename="+defaultPath, "--file-filter=JSON Files (*.json) | *.json").Output()
		if err != nil {
			return "", nil // cancelled
		}
		return strings.TrimRight(string(out), "\n"), nil
	}
	return "", errors.New("no file chooser available")
}

func portalSaveFile(title, defaultPath string) (string, error) {
	conn, err := dbus.ConnectSessionBus()
	if err != nil {
		return "", err
	}
	defer conn.Close()
	token := fmt.Sprintf("asm%d", time.Now().UnixNano())
	sender := strings.NewReplacer(":", "", ".", "_").Replace(conn.Names()[0])
	reqPath := dbus.ObjectPath("/org/freedesktop/portal/desktop/request/" + sender + "/" + token)
	if err := conn.AddMatchSignal(dbus.WithMatchObjectPath(reqPath),
		dbus.WithMatchInterface("org.freedesktop.portal.Request"), dbus.WithMatchMember("Response")); err != nil {
		return "", err
	}
	ch := make(chan *dbus.Signal, 4)
	conn.Signal(ch)
	filters := [][]any{{"JSON Files", []struct {
		A uint32
		B string
	}{{0, "*.json"}}}}
	opts := map[string]dbus.Variant{
		"handle_token":   dbus.MakeVariant(token),
		"current_name":   dbus.MakeVariant(filepath.Base(defaultPath)),
		"current_folder": dbus.MakeVariant(append([]byte(filepath.Dir(defaultPath)), 0)),
		"filters":        dbus.MakeVariant(filters),
	}
	obj := conn.Object("org.freedesktop.portal.Desktop", "/org/freedesktop/portal/desktop")
	var handle dbus.ObjectPath
	if err := obj.Call("org.freedesktop.portal.FileChooser.SaveFile", 0, "", title, opts).Store(&handle); err != nil {
		return "", err
	}
	timeout := time.After(30 * time.Minute)
	for {
		select {
		case sig := <-ch:
			if sig.Name != "org.freedesktop.portal.Request.Response" || (sig.Path != reqPath && sig.Path != handle) {
				continue
			}
			if len(sig.Body) < 2 {
				return "", errors.New("bad portal response")
			}
			if code, _ := sig.Body[0].(uint32); code != 0 {
				return "", nil
			}
			res, _ := sig.Body[1].(map[string]dbus.Variant)
			uris, _ := res["uris"].Value().([]string)
			if len(uris) == 0 {
				return "", nil
			}
			u, err := url.Parse(uris[0])
			if err != nil || u.Scheme != "file" {
				return "", errors.New("unsupported uri")
			}
			return u.Path, nil
		case <-timeout:
			return "", errors.New("portal timeout")
		}
	}
}

// ── API ─────────────────────────────────────────────────────────────────────

func init() {
	// equalizer.outputs.refresh {physical_out} → the 5 s pass of every
	// picker on the page: {output:{devices,current,fallback_note},
	// channels:{game|media|aux|chat:{devices,current}}, schedule_output_apply}.
	Handle("equalizer.outputs.refresh", func(s *Server, raw json.RawMessage) (any, error) {
		var a struct {
			PhysicalOut string `json:"physical_out"`
		}
		_ = json.Unmarshal(raw, &a)
		sinks := eqSinks(s)
		sched := false
		if live := eqOut.refresh(s, sinks); live != "" {
			sched = applyOutputTarget(s, live, false)
		}
		opts := channelOutputOptions(sinks, a.PhysicalOut)
		devs := make([]any, len(opts))
		for i, d := range opts {
			devs[i] = []string{d[0], d[1]}
		}
		co := loadChannelOutputs()
		chans := map[string]any{}
		for _, ch := range []string{"game", "media", "aux", "chat"} {
			cur, _ := co.Get(ch, "").(string)
			chans[ch] = map[string]any{"devices": devs, "current": cur}
		}
		return map[string]any{"output": eqOut.view(), "channels": chans, "schedule_output_apply": sched}, nil
	})
	// equalizer.outputs.pick {id} → OutputSelector._on_picked +
	// SonarPage._on_output_device_changed.
	Handle("equalizer.outputs.pick", func(s *Server, raw json.RawMessage) (any, error) {
		var a struct {
			ID string `json:"id"`
		}
		if err := json.Unmarshal(raw, &a); err != nil {
			return nil, err
		}
		if a.ID == "" {
			return map[string]any{"schedule_output_apply": false}, nil
		}
		eqOut.mu.Lock()
		if eqOut.memory == nil {
			eqOut.memory = loadOutputMemory()
		}
		eqOut.memory.remember(a.ID)
		eqOut.memory.save()
		eqOut.pending, eqOut.pendingTick = a.ID, 0
		eqOut.current = a.ID
		eqOut.mu.Unlock()
		sinks := eqSinks(s)
		val := pyDumps(canonicalDeviceID(sinks, a.ID), pyDumpOpts{})
		if _, err := CallDaemon("Settings", "SetSetting", 30*time.Second, "external_output_device", val); err != nil {
			s.Log.Error("Error in change_setting: " + err.Error())
		}
		sched := applyOutputTarget(s, a.ID, true)
		return map[string]any{"output": eqOut.view(), "schedule_output_apply": sched}, nil
	})
	// equalizer.outputs.channel {channel, id} → set_channel_output.
	Handle("equalizer.outputs.channel", func(s *Server, raw json.RawMessage) (any, error) {
		var a struct {
			Channel string `json:"channel"`
			ID      string `json:"id"`
		}
		if err := json.Unmarshal(raw, &a); err != nil {
			return nil, err
		}
		if err := checkChannel(a.Channel); err != nil {
			return nil, err
		}
		d := loadChannelOutputs()
		if a.ID != "" {
			d.Set(a.Channel, a.ID)
		} else {
			objDelete(d, a.Channel)
		}
		if err := saveChannelOutputs(d); err != nil {
			return nil, err
		}
		go func() {
			if _, err := CallDaemon("Config", "ApplyChannelOutputs", 60*time.Second); err != nil {
				s.Log.Error(fmt.Sprintf("could not retarget channel '%s': %v", a.Channel, err))
			}
		}()
		return true, nil
	})

	// equalizer.import.link {channel, url} → {ok, name, tag} | {ok:false,
	// error_key, detail}. "@key" in detail is a ui key to translate.
	Handle("equalizer.import.link", func(s *Server, raw json.RawMessage) (any, error) {
		var a struct {
			Channel string `json:"channel"`
			URL     string `json:"url"`
		}
		if err := json.Unmarshal(raw, &a); err != nil {
			return nil, err
		}
		u := pyfmt.Strip(a.URL)
		switch {
		case u == "":
			return map[string]any{"ok": false, "error_key": "import_invalid_url"}, nil
		case isASMLink(u):
			info, err := decodeASMLink(u)
			return importResult(a.Channel, info, err), nil
		case isSteelSeriesLink(u):
			cdn, err := decodeSteelSeriesLink(u)
			if err != nil {
				return importResult(a.Channel, nil, err), nil
			}
			payload, err := fetchCDN(cdn)
			if err != nil {
				return importResult(a.Channel, nil, err), nil
			}
			info, err := parseSteelSeriesPayload(payload)
			return importResult(a.Channel, info, err), nil
		}
		return map[string]any{"ok": false, "error_key": "import_invalid_url"}, nil
	})
	// equalizer.import.file {channel, filename, text} → as import.link.
	Handle("equalizer.import.file", func(s *Server, raw json.RawMessage) (any, error) {
		var a struct {
			Channel  string `json:"channel"`
			Filename string `json:"filename"`
			Text     string `json:"text"`
		}
		if err := json.Unmarshal(raw, &a); err != nil {
			return nil, err
		}
		stem := strings.TrimSuffix(a.Filename, filepath.Ext(a.Filename))
		v, err := pwconf.JSONLoads(a.Text)
		if err != nil {
			return importResult(a.Channel, nil, invalid(err.Error())), nil
		}
		info := &importInfo{name: stem, data: v}
		if o, ok := v.(*pwconf.Object); ok {
			if _, has := o.M["data"]; has {
				info.data = o.M["data"]
				if n, ok := o.M["name"]; ok {
					info.name = pyStr(n)
				}
				if d, ok := o.M["virtualAudioDevice"]; ok {
					info.device, info.haveDevice = pyStr(d), true
				}
			}
		}
		return importResult(a.Channel, info, nil), nil
	})
	// equalizer.sonar.export {channel, name} → {ok, link, json_text,
	// share_url} | {ok:false} (export_no_preset).
	Handle("equalizer.sonar.export", func(s *Server, raw json.RawMessage) (any, error) {
		var a struct {
			Channel string `json:"channel"`
			Name    string `json:"name"`
		}
		if err := json.Unmarshal(raw, &a); err != nil {
			return nil, err
		}
		e, ok := eqListPresets(a.Channel).get(a.Name)
		if !ok {
			return map[string]any{"ok": false}, nil
		}
		data, err := pyLoadFile(e.Path)
		if err != nil {
			return map[string]any{"ok": false}, nil
		}
		dev, ok := tagToDevice[tagOf(a.Channel)]
		if !ok {
			dev = a.Channel
		}
		link := buildASMLink(a.Name, dev, data)
		return map[string]any{
			"ok": true, "name": a.Name, "link": link,
			"json_text": pyDumps(data, pyDumpOpts{Indent: 2, NoASCII: true}),
			"share_url": communityShareURL(link, a.Name, data),
		}, nil
	})
	// equalizer.export.save {name, text, title} → {path, file} ("" = cancelled).
	Handle("equalizer.export.save", func(s *Server, raw json.RawMessage) (any, error) {
		var a struct {
			Name  string `json:"name"`
			Text  string `json:"text"`
			Title string `json:"title"`
		}
		if err := json.Unmarshal(raw, &a); err != nil {
			return nil, err
		}
		safe := strings.NewReplacer("/", "-", `\`, "-").Replace(a.Name)
		p, err := pickSavePath(a.Title, filepath.Join(eqHome(), safe+".json"))
		if err != nil {
			return nil, err
		}
		if p == "" {
			return map[string]any{"path": "", "file": ""}, nil
		}
		if err := writeText(p, a.Text); err != nil {
			return nil, err
		}
		return map[string]any{"path": p, "file": filepath.Base(p)}, nil
	})
	// equalizer.open_url {url} → webbrowser.open (https only).
	Handle("equalizer.open_url", func(s *Server, raw json.RawMessage) (any, error) {
		var a struct {
			URL string `json:"url"`
		}
		if err := json.Unmarshal(raw, &a); err != nil {
			return nil, err
		}
		if !strings.HasPrefix(a.URL, "https://") {
			return nil, errors.New("only https URLs")
		}
		cmd := exec.Command("xdg-open", a.URL)
		if err := cmd.Start(); err != nil {
			return nil, err
		}
		go cmd.Wait()
		return true, nil
	})
}
