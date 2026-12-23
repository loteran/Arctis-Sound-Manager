// Package device drives one connected headset: init sequence, settings,
// settings readback, status. It is the Go counterpart of the HID half of
// core.py (core_replay.py, core_probe.py).
package device

import (
	"errors"
	"fmt"
	"log/slog"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/loteran/arctis-sound-manager/go/internal/hidraw"
	"github.com/loteran/arctis-sound-manager/go/internal/profile"
)

const (
	readbackWait     = 500 * time.Millisecond
	readbackWinsWait = 3 * time.Second
)

// derived is core.py's _DERIVED_TOKENS.
var derived = map[string]func(int) int{
	"value.enabled": func(v int) int {
		if v == 0 {
			return 0
		}
		return 1
	},
	"value.at_least_1":            func(v int) int { return max(1, v) },
	"value.minutes_as_seconds_hi": func(v int) int { return (v * 60) >> 8 & 0xff },
	"value.minutes_as_seconds_lo": func(v int) int { return (v * 60) & 0xff },
	"value.b0":                    func(v int) int { return v & 0xff },
	"value.b1":                    func(v int) int { return v >> 8 & 0xff },
	"value.b2":                    func(v int) int { return v >> 16 & 0xff },
}

// Engine owns the command interface of one headset.
type Engine struct {
	Profile   *profile.Profile
	ProductID int
	// USBPath is the sysfs name of the USB device ("<bus>-<ports>").
	USBPath string
	Store   *Store
	log     *slog.Logger

	mu       sync.Mutex
	dev      *hidraw.Device
	lastSend time.Time
	raw      map[string]any
	onChange func(map[string]any)
	onKey    func(key string, raw any)
	// lastStatus: when a status reply was last read.
	lastStatus time.Time

	rbMu         sync.Mutex
	rbPending    map[int]bool
	rbDone       chan struct{}
	rbWinsWindow bool
	rbLateWins   map[int]bool

	pushMu   sync.Mutex
	lastPush time.Time

	saveMu    sync.Mutex
	saveTimer *time.Timer

	eqMu          sync.Mutex
	appliedEqMode string

	hooks rawHooks

	// extra are the listen/dial interfaces other than the command one.
	extra map[int]*hidraw.Device
}

// ErrNoHeadset is Attach's answer when nothing supported is plugged in.
var ErrNoHeadset = errors.New("no supported headset found")

func errGone() error { return hidraw.ErrGone }

// Connected is list_connected_devices: one entry per physical unit any
// (non-generic) profile claims, labelled with the profile's name.
func Connected(profiles []*profile.Profile) []map[string]string {
	nodes, _ := hidraw.Scan()
	out := []map[string]string{}
	seen := map[string]bool{}
	for _, p := range profiles {
		if p.Generic {
			continue
		}
		for _, n := range nodes {
			if n.VendorID != p.VendorID || !containsInt(p.ProductIDs, n.ProductID) {
				continue
			}
			id := n.Identity()
			if seen[id] {
				continue
			}
			seen[id] = true
			out = append(out, map[string]string{"id": id, "name": p.Name})
		}
	}
	return out
}

func containsInt(l []int, v int) bool {
	for _, x := range l {
		if x == v {
			return true
		}
	}
	return false
}

// Attach opens the headset to drive: the unit named by preferred (a
// Connected id) when it is plugged in, else the first match in profile
// order, as core.py does.
func Attach(profiles []*profile.Profile, preferred string, log *slog.Logger) (*Engine, error) {
	nodes, err := hidraw.Scan()
	if err != nil {
		return nil, err
	}
	type cand struct {
		p *profile.Profile
		n hidraw.Node
	}
	var cands []cand
	for _, p := range profiles {
		if p.Generic || p.AudioOnly {
			continue
		}
		for _, n := range nodes {
			if n.VendorID == p.VendorID && containsInt(p.ProductIDs, n.ProductID) &&
				n.Interface == p.CommandInterface && profile.Match(profiles, n.VendorID, n.ProductID) == p {
				cands = append(cands, cand{p, n})
			}
		}
	}
	if len(cands) == 0 {
		return nil, ErrNoHeadset
	}
	pick := cands[0]
	if preferred != "" {
		for _, c := range cands {
			if c.n.Identity() == preferred {
				pick = c
				break
			}
		}
	}
	p, n := pick.p, pick.n
	dev, err := hidraw.Open(n.Path, p.Padding.Length, p.Padding.Filler, p.CommandTransport == "ctrl_feature")
	if err != nil {
		return nil, fmt.Errorf("open %s: %w", n.Path, err)
	}
	vid, pid, iface := n.VendorID, n.ProductID, n.Interface
	dev.Locate = func() (string, bool) {
		nn, ok := hidraw.Find(vid, pid, iface)
		return nn.Path, ok
	}
	e := &Engine{Profile: p, ProductID: n.ProductID, USBPath: n.USBPath, dev: dev, log: log,
		Store: OpenStore(n.VendorID, n.ProductID, p.Settings, log),
		raw:   map[string]any{}}
	e.openExtra(nodes, n)
	log.Info("attached", "device", p.Name, "pid", fmt.Sprintf("%04x", n.ProductID), "node", n.Path, "id", n.Identity(), "profile", p.File)
	return e, nil
}

func (e *Engine) Close() {
	e.mu.Lock()
	defer e.mu.Unlock()
	if e.dev != nil {
		e.dev.Close()
		e.dev = nil
	}
	for i, d := range e.extra {
		d.Close()
		delete(e.extra, i)
	}
}

// activeDialInterfaces is _update_active_dial_interfaces.
func (e *Engine) activeDialInterfaces() []int {
	p := e.Profile
	seen := map[int]bool{}
	var extra []int
	for _, i := range append([]int{p.DialInterfaceIndex}, p.DialInterfaceCandidates...) {
		if i >= 0 && !seen[i] && !containsInt(p.ListenInterfaces, i) {
			seen[i] = true
			extra = append(extra, i)
		}
	}
	sort.Ints(extra)
	if len(extra) == 0 {
		return nil
	}
	if v, ok := e.Store.Get("dial_interface"); ok {
		if c, isInt := v.(int); isInt && c != -1 {
			e.log.Info(fmt.Sprintf("Dial interface loaded from cache: %d", c))
			if containsInt(p.ListenInterfaces, c) {
				return nil
			}
			return []int{c}
		}
	}
	e.log.Info(fmt.Sprintf("Dial interface unknown, scanning candidates: %v", pyList(extra)))
	return extra
}

func pyList(l []int) string {
	parts := make([]string, len(l))
	for i, v := range l {
		parts[i] = fmt.Sprint(v)
	}
	return "[" + strings.Join(parts, ", ") + "]"
}

// openExtra opens the hidraw nodes of the other listen interfaces and the
// dial candidates on the same USB device (read only, best effort).
func (e *Engine) openExtra(nodes []hidraw.Node, cmd hidraw.Node) {
	e.extra = map[int]*hidraw.Device{}
	want := append(append([]int{}, e.Profile.ListenInterfaces...), e.activeDialInterfaces()...)
	for _, iface := range want {
		if iface == cmd.Interface || e.extra[iface] != nil {
			continue
		}
		for _, n := range nodes {
			if n.USBPath == cmd.USBPath && n.VendorID == cmd.VendorID && n.ProductID == cmd.ProductID && n.Interface == iface {
				d, err := hidraw.Open(n.Path, 0, 0, false)
				if err != nil {
					e.log.Debug(fmt.Sprintf("hidraw: interface %d not opened: %v", iface, err))
					break
				}
				d.Locate = func() (string, bool) {
					nn, ok := hidraw.Find(n.VendorID, n.ProductID, iface)
					return nn.Path, ok
				}
				e.extra[iface] = d
				break
			}
		}
	}
}

// OnStatusChange registers a callback fired with the parsed status whenever a
// reply changes it.
func (e *Engine) OnStatusChange(fn func(map[string]any)) { e.onChange = fn }

// OnStatusKey registers a callback fired once per raw status key whose value
// changed (the ObservableDict observer core.py hangs on device_status).
func (e *Engine) OnStatusKey(fn func(key string, raw any)) { e.onKey = fn }

// RawStatus is the unparsed device_status value of key (nil when absent).
func (e *Engine) RawStatus(key string) any {
	e.mu.Lock()
	defer e.mu.Unlock()
	return e.raw[key]
}

// SendShutdownCommands is _send_shutdown_commands: best effort.
func (e *Engine) SendShutdownCommands() {
	for _, frame := range e.Profile.ShutdownCommands {
		vals, err := e.resolve(frame, nil)
		if err == nil {
			err = e.send(vals)
		}
		if err != nil {
			e.log.Warn(fmt.Sprintf("Shutdown command %v failed: %v", frame, err))
		}
	}
}

// encode is send_command's byte spelling: every entry in hex, joined, so a
// value above 0xff (a report-id-prefixed status request) spans two bytes.
func encode(vals []int) []byte {
	var sb strings.Builder
	for _, v := range vals {
		fmt.Fprintf(&sb, "%02x", v)
	}
	h := sb.String()
	if len(h)%2 != 0 {
		h = "0" + h
	}
	out := make([]byte, len(h)/2)
	for i := range out {
		b, _ := strconv.ParseUint(h[2*i:2*i+2], 16, 8)
		out[i] = byte(b)
	}
	return out
}

// send writes one frame, honouring the family's minimum gap between commands.
func (e *Engine) send(vals []int) error {
	frame := encode(vals)
	e.mu.Lock()
	defer e.mu.Unlock()
	if e.dev == nil {
		return hidraw.ErrGone
	}
	if gap := time.Duration(e.Profile.TimeBetweenCommandsMs) * time.Millisecond; gap > 0 {
		if wait := gap - time.Since(e.lastSend); wait > 0 {
			time.Sleep(wait)
		}
	}
	err := e.dev.Write(frame)
	e.lastSend = time.Now()
	return err
}

// SendReport writes data as it is (no padding, no command gap) to HID
// interface iface: a feature report, or an output one. It is serialised with
// the commands. ErrGone when that interface is not open.
func (e *Engine) SendReport(iface int, feature bool, data []byte) error {
	e.mu.Lock()
	defer e.mu.Unlock()
	dev := e.dev
	if iface != e.Profile.CommandInterface {
		dev = e.extra[iface]
	}
	if e.dev == nil || dev == nil {
		return hidraw.ErrGone
	}
	if feature {
		return dev.SetFeature(data)
	}
	return dev.WriteOutput(data)
}

// SettingValue is the current value of a setting, else its profile default.
func (e *Engine) SettingValue(name string) int {
	if v, ok := e.Store.Get(name); ok {
		if n, ok := intOf(v); ok {
			return n
		}
	}
	return e.Profile.DefaultInt(name)
}

func (e *Engine) accepts(name string, v int) bool {
	if s := e.Profile.Setting(name); s != nil {
		return s.Accepts(v)
	}
	return true
}

// resolve turns a device_init or update_sequence frame into values.
func (e *Engine) resolve(tokens []profile.Token, value *int) ([]int, error) {
	out := make([]int, 0, len(tokens))
	for _, t := range tokens {
		switch {
		case t.IsByte():
			out = append(out, t.Byte)
		case t.Symbol == "value" && value != nil:
			out = append(out, *value)
		case derived[t.Symbol] != nil && value != nil:
			out = append(out, derived[t.Symbol](*value))
		case t.Symbol == "status.request":
			if e.Profile.Status == nil {
				e.log.Warn("device status configuration is not available, skipping status.request")
				continue
			}
			out = append(out, e.Profile.Status.Request)
		case strings.HasPrefix(t.Symbol, "settings."):
			parts := strings.SplitN(t.Symbol, ".", 3)
			v := e.SettingValue(parts[1])
			if len(parts) == 3 {
				fn := derived["value."+parts[2]]
				if fn == nil {
					return nil, fmt.Errorf("unknown derived token in init byte: %s", t.Symbol)
				}
				v = fn(v)
			}
			out = append(out, v)
		default:
			return nil, fmt.Errorf("invalid sequence value %q", t.Symbol)
		}
	}
	return out, nil
}

func frameSettings(frame []profile.Token) []string {
	var names []string
	for _, t := range frame {
		if strings.HasPrefix(t.Symbol, "settings.") {
			names = append(names, strings.SplitN(t.Symbol, ".", 3)[1])
		}
	}
	return names
}

// pauseOf is init_entry_pause_seconds: ['sleep', ms] waits instead of sending.
func pauseOf(frame []profile.Token) (time.Duration, bool) {
	if len(frame) == 2 && frame[0].Symbol == "sleep" && frame[1].IsByte() {
		return time.Duration(frame[1].Byte) * time.Millisecond, true
	}
	return 0, false
}

// Init is init_device: ask the headset for its settings first, then push
// device_init. The read loop must already be running. It returns true when
// most commands failed: the device looks wedged.
func (e *Engine) Init() (wedged bool) {
	e.log.Info("Initializing device...")
	keep := e.readbackFirst()
	failed, attempted := e.sendInitSequence("init_device", keep)
	e.ResetEqMode()
	e.ReconcileEq()
	if attempted > 0 && failed*2 > attempted {
		e.mu.Lock()
		gone := e.dev == nil
		e.mu.Unlock()
		if gone { // closed under us: unplugged or suspending
			return false
		}
		e.log.Error("init_device: most commands failed, the device looks wedged", "failed", failed, "attempted", attempted)
		return true
	}
	return false
}

// readbackFirst asks the device for its settings and waits for the replies
// before anything is sent. With settings_readback_wins the device's values
// replace the saved ones; the returned settings are those device_init must
// leave alone (no reply in time).
func (e *Engine) readbackFirst() map[string]bool {
	wins := e.Profile.SettingsReadbackWins
	wait := readbackWait
	if wins {
		wait = readbackWinsWait
	}
	keep := map[string]bool{}
	e.rbMu.Lock()
	e.rbWinsWindow = true
	e.rbMu.Unlock()
	if done := e.requestReadback(); done != nil {
		select {
		case <-done:
		case <-time.After(wait):
			e.rbMu.Lock()
			var pending []int
			for i := range e.rbPending {
				pending = append(pending, i)
			}
			sort.Ints(pending)
			var unanswered []string
			for _, i := range pending {
				unanswered = append(unanswered, fmt.Sprintf("% x", e.Profile.SettingsReadback[i].Request))
			}
			if wins {
				e.rbLateWins = map[int]bool{}
				for _, i := range pending {
					e.rbLateWins[i] = true
					for name := range e.Profile.SettingsReadback[i].Mapping {
						keep[name] = true
					}
				}
				e.log.Info("Settings readback: no reply in time; device_init leaves these to the device",
					"queries", strings.Join(unanswered, ", "), "wait", wait, "settings", keys(keep))
			} else {
				e.log.Info("Settings readback: no reply in time; device_init sends the saved values",
					"queries", strings.Join(unanswered, ", "), "wait", wait)
			}
			e.rbMu.Unlock()
		}
	}
	e.rbMu.Lock()
	e.rbWinsWindow = false
	e.rbMu.Unlock()
	return keep
}

func keys(m map[string]bool) []string {
	out := make([]string, 0, len(m))
	for k := range m {
		out = append(out, k)
	}
	sort.Strings(out)
	return out
}

// sendInitSequence is _send_device_init_sequence.
func (e *Engine) sendInitSequence(context string, keep map[string]bool) (failed, attempted int) {
	leftToDevice := func(frame []profile.Token) bool {
		names := frameSettings(frame)
		if len(names) == 0 {
			return false
		}
		all := true
		for _, n := range names {
			if !keep[n] {
				all = false
			}
		}
		if all {
			return true
		}
		for _, n := range names {
			if !e.accepts(n, e.SettingValue(n)) {
				return true
			}
		}
		return false
	}
	total := len(e.Profile.DeviceInit)
	for i, frame := range e.Profile.DeviceInit {
		if d, ok := pauseOf(frame); ok {
			time.Sleep(d)
			continue
		}
		if leftToDevice(frame) {
			continue
		}
		vals, err := e.resolve(frame, nil)
		attempted++
		if err != nil {
			e.log.Error(context+" cmd could not be built", "index", i+1, "err", err)
			failed++
			continue
		}
		for attempt := 1; attempt <= 2; attempt++ {
			err = e.send(vals)
			if err == nil {
				break
			}
			if errors.Is(err, hidraw.ErrGone) {
				return failed + 1, attempted
			}
			if attempt == 1 {
				e.log.Warn(fmt.Sprintf("%s cmd %d/%d failed (%v); retrying once.", context, i+1, total, err))
				continue
			}
			failed++
			e.log.Error(fmt.Sprintf("%s cmd %d/%d still failing after retry: %v", context, i+1, total, err))
		}
	}
	e.pushMu.Lock()
	e.lastPush = time.Now()
	e.pushMu.Unlock()
	var sent []string
	seen := map[string]bool{}
	for _, frame := range e.Profile.DeviceInit {
		if _, ok := pauseOf(frame); ok || leftToDevice(frame) {
			continue
		}
		for _, n := range frameSettings(frame) {
			if !seen[n] {
				seen[n] = true
				sent = append(sent, fmt.Sprintf("%s=%d", n, e.SettingValue(n)))
			}
		}
	}
	if len(sent) > 0 {
		e.log.Info(context + " sent the saved settings: " + strings.Join(sent, ", "))
	}
	return failed, attempted
}

// LastPush is when settings last went out (init or replay).
func (e *Engine) LastPush() time.Time {
	e.pushMu.Lock()
	defer e.pushMu.Unlock()
	return e.lastPush
}

// Replay is replay_device_settings minus the radio probe (the daemon does it).
func (e *Engine) Replay() {
	e.log.Info("Headset came back on — replaying its settings")
	var keep map[string]bool
	if e.Profile.SettingsReadbackWins {
		// What the headset holds now (set from the phone app, say) wins
		// over what was saved here.
		keep = e.readbackFirst()
	}
	e.sendInitSequence("settings replay", keep)
	e.ReplayMissing()
	e.ResetEqMode()
	e.ReconcileEq()
}

// ReplayMissing is _replay_settings_missing_from_init: the user's choices
// device_init does not cover.
func (e *Engine) ReplayMissing() {
	covered := map[string]bool{}
	for _, frame := range e.Profile.DeviceInit {
		for _, n := range frameSettings(frame) {
			covered[n] = true
		}
	}
	for i := range e.Profile.Settings {
		s := &e.Profile.Settings[i]
		if covered[s.Name] || !e.sendable(s) || !e.Store.Chosen(s.Name) {
			continue
		}
		v := e.SettingValue(s.Name)
		if err := e.sendSetting(s, v); err != nil {
			e.log.Warn("Could not replay setting after power-on", "setting", s.Name, "value", v, "err", err)
		}
	}
	e.pushMu.Lock()
	e.lastPush = time.Now()
	e.pushMu.Unlock()
}

func (e *Engine) sendable(s *profile.Setting) bool {
	_, tenBand := s.Extra["ten_band_eq"]
	return len(s.UpdateSequence) > 0 || tenBand
}

// sendSetting is _send_setting.
func (e *Engine) sendSetting(s *profile.Setting, value int) error {
	if tb, tenBand := s.Extra["ten_band_eq"]; tenBand {
		return e.sendTenBand(s.Name, tb, value)
	}
	vals, err := e.resolve(s.UpdateSequence, &value)
	if err != nil {
		return err
	}
	e.log.Info(fmt.Sprintf("send_command: %s=%d → % x", s.Name, value, encode(vals)))
	return e.send(vals)
}

// SetSetting is what a GUI change does: store, write the file, send.
func (e *Engine) SetSetting(name string, value int) error {
	s := e.Profile.Setting(name)
	if s == nil {
		return fmt.Errorf("unknown setting %q", name)
	}
	if err := e.Store.Set(name, value); err != nil {
		return err
	}
	if !e.sendable(s) {
		return nil
	}
	if err := e.sendSetting(s, value); err != nil {
		return err
	}
	e.scheduleSave()
	return nil
}

// saveDelay lets a run of clicks settle before the flash is written (the
// Nova 7 firmware blocks every command for 1.5 s after a save).
const saveDelay = 2 * time.Second

// scheduleSave sends the profile's save_command once changes made here have
// settled.
func (e *Engine) scheduleSave() {
	if len(e.Profile.SaveCommand) == 0 {
		return
	}
	e.saveMu.Lock()
	defer e.saveMu.Unlock()
	if e.saveTimer != nil {
		e.saveTimer.Stop()
	}
	e.saveTimer = time.AfterFunc(saveDelay, func() {
		e.log.Info(fmt.Sprintf("Saving the headset's settings to its flash (% x)", encode(e.Profile.SaveCommand)))
		if err := e.send(e.Profile.SaveCommand); err != nil {
			e.log.Warn("could not save the headset's settings", "err", err)
		}
	})
}

// ProbeStatus is _probe_status_once: one status round trip within timeout.
func (e *Engine) ProbeStatus(timeout time.Duration) bool {
	if e.Profile.Status == nil {
		return true
	}
	sent := time.Now()
	if err := e.send([]int{e.Profile.Status.Request}); err != nil {
		return false
	}
	deadline := time.Now().Add(timeout)
	for time.Now().Before(deadline) {
		e.mu.Lock()
		got := e.lastStatus.After(sent)
		e.mu.Unlock()
		if got {
			return true
		}
		time.Sleep(20 * time.Millisecond)
	}
	return false
}

// RequestStatus asks for the status (and any extra queries the profile lists).
func (e *Engine) RequestStatus() error {
	if e.Profile.Status == nil {
		return nil
	}
	if err := e.send([]int{e.Profile.Status.Request}); err != nil {
		return err
	}
	for _, r := range e.Profile.Status.ExtraRequests {
		if err := e.send([]int{r}); err != nil {
			return err
		}
	}
	return nil
}

// requestReadback is _request_settings_readback. The returned channel closes
// once every reply has been absorbed; nil when the profile has no readback.
func (e *Engine) requestReadback() <-chan struct{} {
	rbs := e.Profile.SettingsReadback
	if len(rbs) == 0 {
		return nil
	}
	e.rbMu.Lock()
	e.rbPending = map[int]bool{}
	for i := range rbs {
		e.rbPending[i] = true
	}
	e.rbLateWins = map[int]bool{}
	e.rbDone = make(chan struct{})
	done := e.rbDone
	e.rbMu.Unlock()
	for i, rb := range rbs {
		req := make([]int, len(rb.Request))
		for j, b := range rb.Request {
			req[j] = int(b)
		}
		if err := e.send(req); err != nil {
			e.log.Warn("Settings readback failed", "request", fmt.Sprintf("% x", rb.Request), "err", err)
			continue
		}
		if rb.Feature {
			time.Sleep(200 * time.Millisecond)
			e.mu.Lock()
			dev := e.dev
			e.mu.Unlock()
			if dev != nil {
				if reply, err := dev.GetFeature(byte(rb.ReportID), rb.Size); err == nil {
					e.absorbReadback(reply)
				} else {
					e.log.Warn("Settings readback feature report failed", "err", err)
				}
			}
			e.markReadback(i)
		}
	}
	e.rbMu.Lock()
	if len(e.rbPending) == 0 {
		closeOnce(e.rbDone)
	}
	e.rbMu.Unlock()
	return done
}

func closeOnce(c chan struct{}) {
	if c == nil {
		return
	}
	select {
	case <-c:
	default:
		close(c)
	}
}

func (e *Engine) markReadback(i int) {
	e.rbMu.Lock()
	if e.rbPending != nil {
		delete(e.rbPending, i)
		if len(e.rbPending) == 0 {
			closeOnce(e.rbDone)
		}
	}
	e.rbMu.Unlock()
}

// absorbReadback is _absorb_settings_readback: adopt what the headset reports
// for settings the user never chose here (or, for a base station at start,
// for all of them).
func (e *Engine) absorbReadback(frame []byte) {
	if len(frame) == 0 {
		return
	}
	for i, rb := range e.Profile.SettingsReadback {
		if !rb.Matches(frame) {
			continue
		}
		e.markReadback(i)
		e.rbMu.Lock()
		late := e.rbLateWins[i]
		delete(e.rbLateWins, i)
		deviceWins := (e.rbWinsWindow || late) && e.Profile.SettingsReadbackWins
		e.rbMu.Unlock()
		values := rb.Values(frame)
		if deviceWins {
			e.log.Info("Settings readback from the device", "values", values)
		}
		names := make([]string, 0, len(values))
		for n := range values {
			names = append(names, n)
		}
		sort.Strings(names)
		for _, name := range names {
			v := values[name]
			s := e.Profile.Setting(name)
			if !e.accepts(name, v) {
				e.log.Debug("Readback outside the profile's range, ignored", "setting", name, "value", v)
				continue
			}
			hidden := s != nil && s.Hidden()
			if e.Store.Chosen(name) && !deviceWins && !hidden {
				continue
			}
			if cur, ok := e.Store.Get(name); ok {
				if n, ok := intOf(cur); ok && n == v {
					continue
				}
			}
			from := "headset (never set here)"
			if deviceWins {
				from = "device"
			}
			e.log.Info(fmt.Sprintf("Adopting %s=%d read back from the %s", name, v, from))
			e.Store.Adopt(name, v)
			// The settings observer writes an adopted value back unless the
			// readback is silent (a frame several settings share).
			if !rb.Silent && s != nil && e.sendable(s) {
				if err := e.sendSetting(s, v); err != nil {
					e.log.Warn("could not send adopted setting", "setting", name, "err", err)
				}
			}
		}
	}
}

// Handle absorbs one input report.
func (e *Engine) Handle(frame []byte) { e.handle(frame) }

// handle reports whether frame matched a status mapping.
func (e *Engine) handle(frame []byte) bool {
	if len(frame) == 0 {
		return false
	}
	e.hooks.feed(frame)
	e.absorbReadback(frame)
	if e.Profile.Status == nil {
		return false
	}
	vals := e.Profile.Status.StatusValues(frame)
	if vals == nil {
		return false
	}
	var changedKeys []string
	e.mu.Lock()
	e.lastStatus = time.Now()
	for _, k := range sortedKeys(vals) {
		v := vals[k]
		if old, ok := e.raw[k]; !ok || old != v {
			e.raw[k] = v
			changedKeys = append(changedKeys, k)
		}
	}
	e.mu.Unlock()
	if len(changedKeys) > 0 && e.onKey != nil {
		for _, k := range changedKeys {
			e.onKey(k, vals[k])
		}
	}
	if len(changedKeys) > 0 && e.onChange != nil {
		e.onChange(e.Status())
	}
	return true
}

// Status is the parsed status, as the GUI shows it.
func (e *Engine) Status() map[string]any {
	e.mu.Lock()
	raw := make(map[string]any, len(e.raw))
	for k, v := range e.raw {
		raw[k] = v
	}
	e.mu.Unlock()
	return e.Profile.ParseAll(raw)
}

// Online reports whether the headset itself (not just the dongle) is on.
func (e *Engine) Online() bool {
	o := e.Profile.Online
	if o == nil {
		return true
	}
	actual, ok := e.Status()[o.Variable]
	if !ok {
		return false
	}
	// on_off parses to 'on'/'off', but several profiles declare
	// online_value: online — alias the two spellings like core.py does.
	a, aStr := actual.(string)
	x, xStr := o.Value.(string)
	if aStr && xStr {
		a, x = strings.ToLower(a), strings.ToLower(x)
		on := map[string]bool{"on": true, "online": true}
		off := map[string]bool{"off": true, "offline": true}
		if on[x] {
			return on[a]
		}
		if off[x] {
			return off[a]
		}
	}
	return fmt.Sprint(actual) == fmt.Sprint(o.Value)
}

// readExtra feeds one extra interface into Handle until it fails or stop.
func (e *Engine) readExtra(iface int, dev *hidraw.Device, stop <-chan struct{}) {
	for {
		select {
		case <-stop:
			return
		default:
		}
		frame, err := dev.Read(500 * time.Millisecond)
		if err != nil {
			return
		}
		if frame != nil {
			if e.handle(frame) && !containsInt(e.Profile.ListenInterfaces, iface) {
				if v, _ := e.Store.Get("dial_interface"); v != iface {
					e.log.Info(fmt.Sprintf("Dial interface detected on interface %d, caching", iface))
					if err := e.Store.Set("dial_interface", iface); err != nil {
						e.log.Warn("could not cache the dial interface", "err", err)
					}
				}
			}
		}
	}
}

// ReadLoop reads input reports until the device goes away or stop closes.
func (e *Engine) ReadLoop(stop <-chan struct{}) error {
	e.mu.Lock()
	for iface, d := range e.extra {
		go e.readExtra(iface, d, stop)
	}
	e.mu.Unlock()
	for {
		select {
		case <-stop:
			return nil
		default:
		}
		e.mu.Lock()
		dev := e.dev
		e.mu.Unlock()
		if dev == nil {
			return hidraw.ErrGone
		}
		frame, err := dev.Read(500 * time.Millisecond)
		if err != nil {
			return err
		}
		if frame != nil {
			e.Handle(frame)
		}
	}
}

func sortedKeys(m map[string]any) []string {
	out := make([]string, 0, len(m))
	for k := range m {
		out = append(out, k)
	}
	sort.Strings(out)
	return out
}
