package videorouter

import (
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
	"time"
	"unicode/utf8"

	"github.com/loteran/arctis-sound-manager/go/internal/pw"
	"github.com/loteran/arctis-sound-manager/go/internal/pwconf"
	"github.com/loteran/arctis-sound-manager/go/internal/pyfmt"
	"github.com/loteran/arctis-sound-manager/go/internal/streamguard"
)

type pending struct {
	name string
	at   float64
}

// Router is the router's module-level state plus its collaborators.
type Router struct {
	// Tools runs pactl / pw-dump / pw-metadata and holds the clock
	// (Monotonic for the tick cadence, Wall for the reconfig marker) and
	// ConfigDir (~/.config/arctis_manager).
	Tools *pw.Tools
	Log   *streamguard.Logger
	// Power is _fetch_headset_power_async; an error is logged at debug
	// level and reads as UNKNOWN.
	Power func() (HeadsetPower, error)
	// ProcRoot replaces /proc for the Steam launch check.
	ProcRoot string
	// ReconfigMarker is audio_reconfig._marker_path().
	ReconfigMarker string

	paPlaced         map[string]int64
	lastChannel      map[string]string
	nativePlaced     map[string]any // nil (None), string, or a raw override value
	nativeTargeted   map[int64]string
	moveTimes        map[string][]float64
	pendingMoves     map[string]pending
	passthroughMoved map[string]string
	lastNativeCheck  float64
	powerAt          float64
	power            HeadsetPower
}

// NewRouter is a Router for the real system under home.
func NewRouter(home string, log *streamguard.Logger) *Router {
	dbusPower := &DBusPower{}
	return &Router{
		Tools:          pw.NewTools(filepath.Join(home, ".config", "arctis_manager")),
		Log:            log,
		Power:          dbusPower.Fetch,
		ProcRoot:       "/proc",
		ReconfigMarker: pw.ReconfigMarkerPath(os.Getenv("XDG_RUNTIME_DIR"), home),
	}
}

// PidFile is _PID_FILE for home.
func PidFile(home string) string {
	return filepath.Join(home, ".config", "arctis_manager", "video_router.pid")
}

func (r *Router) init() {
	if r.paPlaced == nil {
		r.paPlaced = map[string]int64{}
		r.lastChannel = map[string]string{}
		r.nativePlaced = map[string]any{}
		r.nativeTargeted = map[int64]string{}
		r.moveTimes = map[string][]float64{}
		r.pendingMoves = map[string]pending{}
		r.passthroughMoved = map[string]string{}
		r.power = PowerUnknown
	}
}

func (r *Router) procRoot() string {
	if r.ProcRoot == "" {
		return "/proc"
	}
	return r.ProcRoot
}

func (r *Router) channelOutputsFile() string {
	return filepath.Join(r.Tools.ConfigDir, "channel_output_devices.json")
}

// clearTracking empties what the headset-off branch and a reconnect clear.
func (r *Router) clearTracking() {
	r.paPlaced = map[string]int64{}
	r.nativePlaced = map[string]any{}
	r.nativeTargeted = map[int64]string{}
	r.moveTimes = map[string][]float64{}
	r.pendingMoves = map[string]pending{}
}

// headsetPower is get_headset_power(): short-cached daemon query.
func (r *Router) headsetPower() HeadsetPower {
	now := r.Tools.Clock.Monotonic()
	if now-r.powerAt < PowerCacheTTL {
		return r.power
	}
	p, err := r.Power()
	if err != nil {
		r.Log.Debugf("Could not query headset power status: %s", err)
		p = PowerUnknown
	}
	r.powerAt, r.power = now, p
	return p
}

// ── overrides file ──────────────────────────────────────────────────────────

// loadOverrides is load_overrides. A readable JSON document that is not an
// object is returned by the Python and makes the tick fail; so it does here.
func (r *Router) loadOverrides() (*pwconf.Object, error) {
	b, err := os.ReadFile(r.Tools.OverridesPath())
	if err != nil || !utf8.Valid(b) {
		return pwconf.NewObject(), nil
	}
	v, err := pwconf.JSONLoads(string(b))
	if err != nil {
		return pwconf.NewObject(), nil
	}
	o, ok := v.(*pwconf.Object)
	if !ok {
		return nil, fmt.Errorf("AttributeError: routing_overrides.json holds %s, not an object", pyStr(v))
	}
	return o, nil
}

// saveOverrides is save_overrides: atomic write through routing_overrides.tmp.
func (r *Router) saveOverrides(o *pwconf.Object) error {
	path := r.Tools.OverridesPath()
	tmp := strings.TrimSuffix(path, filepath.Ext(path)) + ".tmp"
	if err := os.WriteFile(tmp, []byte(pwconf.JSONDumpsIndent2(o)), 0o666); err != nil {
		return err
	}
	return os.Rename(tmp, path)
}

// lookupOverride is _lookup_override: composite key first, then the legacy
// name-only key. nil is None.
func lookupOverride(o *pwconf.Object, key, app string) any {
	if v, ok := o.M[key]; ok {
		return v
	}
	if app != key {
		return o.M[app]
	}
	return nil
}

// resolvePin is _resolve_pin: a saved device pin followed across a card
// profile change.
func resolvePin(target any, sinks []pw.Sink) (any, error) {
	switch t := target.(type) {
	case nil:
		return nil, nil
	case string:
		for _, s := range sinks {
			if s.Name == t {
				return t, nil
			}
		}
		if n := pw.ResolveDeviceName(t, pw.SinkCandidates(sinks)); n != "" {
			return n, nil
		}
		return t, nil
	}
	if truthy(target) {
		return nil, errType // device_identity(target) on a non-str
	}
	return target, nil
}

func eqStr(v any, s string) bool { x, ok := v.(string); return ok && x == s }

// passthroughTarget is _output_passthrough_target. device "" is None.
func (r *Router) passthroughTarget(key string, wanted, current any, enabled bool, device string, hinted bool) any {
	if enabled {
		if device == "" {
			return wanted
		}
		onEQ := eqStr(current, pw.OutputEQSink) || hinted
		if eqStr(wanted, pw.OutputEQSink) || (wanted == nil && onEQ) {
			r.passthroughMoved[key] = device
			return device
		}
		if _, ours := r.passthroughMoved[key]; wanted == nil && eqStr(current, device) && ours {
			return device
		}
		return wanted
	}
	movedTo, ok := r.passthroughMoved[key]
	if !ok {
		return wanted
	}
	if wanted != nil || current == nil || !eqStr(current, movedTo) {
		delete(r.passthroughMoved, key)
		return wanted
	}
	return pw.OutputEQSink
}

// isFlapping is _is_flapping.
func (r *Router) isFlapping(key string, now float64) bool {
	var times []float64
	for _, t := range r.moveTimes[key] {
		if now-t < FlapWindow {
			times = append(times, t)
		}
	}
	times = append(times, now)
	r.moveTimes[key] = times
	return len(times) >= FlapThreshold
}

// confirmManualMove is _confirm_manual_move.
func (r *Router) confirmManualMove(key, app, saveName string, overrides *pwconf.Object, now float64) (bool, error) {
	if r.Tools.ReconfigInProgress(r.ReconfigMarker, 0) {
		r.Log.Debugf("Audio reconfiguration in progress: ignoring move of '%s' -> %s", app, saveName)
		delete(r.pendingMoves, key)
		return false, nil
	}
	if p, ok := r.pendingMoves[key]; ok && p.name == saveName {
		if now-p.at >= StabilityDelay {
			r.Log.Infof("Manual move detected: '%s' -> %s (saving override)", app, saveName)
			overrides.Set(key, saveName)
			if err := r.saveOverrides(overrides); err != nil {
				return false, err
			}
			delete(r.pendingMoves, key)
			return true, nil
		}
		return false, nil
	}
	if IsPhysicalArctis(saveName) {
		r.Log.Debugf("Ignoring WirePlumber move of '%s' -> %s", app, saveName)
		delete(r.pendingMoves, key)
		return true, nil
	}
	if r.isFlapping(key, now) {
		r.Log.Infof("Anti-flap: ignoring move of '%s' -> %s (override kept)", app, saveName)
		delete(r.pendingMoves, key)
		return true, nil
	}
	r.Log.Debugf("Manual move candidate: '%s' -> %s (awaiting stability)", app, saveName)
	r.pendingMoves[key] = pending{saveName, now}
	return false, nil
}

// ensureCardProfile is ensure_card_profile.
func (r *Router) ensureCardProfile(sinks []pw.Sink) (bool, error) {
	for _, s := range sinks {
		if IsPhysicalArctis(s.Name) {
			return false, nil
		}
	}
	all, err := r.Tools.PulseCards()
	if err != nil {
		return false, err
	}
	var cards []pw.Card
	for _, c := range all {
		if strings.Contains(c.Name, "SteelSeries_Arctis") {
			cards = append(cards, c)
		}
	}
	if len(cards) != 1 {
		if len(cards) > 1 {
			names := make([]string, len(cards))
			for i, c := range cards {
				names[i] = c.Name
			}
			r.Log.Warningf("Multiple Arctis cards present (%s) with no analog sink up — "+
				"can't tell which one to restore, leaving profiles alone.", pyfmt.Repr(names))
		}
		return false, nil
	}
	card := cards[0]
	expected, ok := ExpectedCardProfile(card)
	active := "None"
	if card.ActiveProfile != "" {
		active = card.ActiveProfile
	}
	if !ok {
		names := make([]string, len(card.Profiles))
		for i, p := range card.Profiles {
			names[i] = p.Name
		}
		sort.Strings(names)
		r.Log.Warningf("Arctis card '%s' has no analog sink (profile is '%s') and more "+
			"than one plausible profile to restore (%s) — leaving it alone.", card.Name, active, pyfmt.Repr(names))
		return false, nil
	}
	if card.ActiveProfile != "" && card.ActiveProfile == expected {
		return false, nil
	}
	r.Log.Warningf("Arctis card '%s' has no analog sink (profile is '%s') — restoring "+
		"'%s'. This usually means a system sound-settings UI changed the "+
		"device's profile directly.", card.Name, active, expected)
	if err := r.Tools.SetCardProfile(card.Index, expected); err != nil {
		return false, err
	}
	return true, nil
}

// ── pactl calls the pw package does not wrap ───────────────────────────────

// SourceOutput is a pulsectl source-output.
type SourceOutput struct {
	Index  int64
	Source int64
	Props  map[string]string
}

func (r *Router) pactl(args ...string) ([]byte, error) {
	res, err := r.Tools.Run.Run(pw.Cmd{Argv: append([]string{"pactl"}, args...), Timeout: 10 * time.Second})
	if err != nil {
		return nil, err
	}
	if res.Code != 0 {
		return nil, fmt.Errorf("pactl %s: exit %d: %s", strings.Join(args, " "), res.Code, strings.TrimSpace(string(res.Stderr)))
	}
	return res.Stdout, nil
}

// sourceOutputs is pulse.source_output_list().
func (r *Router) sourceOutputs() ([]SourceOutput, error) {
	b, err := r.pactl("--format=json", "list", "source-outputs")
	if err != nil {
		return nil, err
	}
	var raw []struct {
		Index      int64           `json:"index"`
		Source     *int64          `json:"source"`
		Properties json.RawMessage `json:"properties"`
	}
	if err := json.Unmarshal(b, &raw); err != nil {
		return nil, err
	}
	out := make([]SourceOutput, 0, len(raw))
	for _, x := range raw {
		so := SourceOutput{Index: x.Index, Source: -1, Props: map[string]string{}}
		if x.Source != nil {
			so.Source = *x.Source
		}
		var m map[string]any
		_ = json.Unmarshal(x.Properties, &m)
		for k, v := range m {
			if s, ok := v.(string); ok {
				so.Props[k] = s
			} else if v != nil {
				so.Props[k] = fmt.Sprint(v)
			}
		}
		out = append(out, so)
	}
	return out, nil
}

// moveNativeStream is pw_utils.move_native_stream (with its logging).
func (r *Router) moveNativeStream(id int64, target any) bool {
	name, _ := target.(string)
	data := r.Tools.PwDump()
	var tid int64
	found := false
	for _, o := range data {
		info, _ := o["info"].(map[string]any)
		props, _ := info["props"].(map[string]any)
		nodeName, has := props["node.name"]
		if !has {
			nodeName = ""
		}
		if props["media.class"] == "Audio/Sink" && isStr(target) && eqStr(nodeName, name) {
			if v, ok := o["id"].(int64); ok {
				tid, found = v, true
			} else if f, ok := o["id"].(float64); ok {
				tid, found = int64(f), true
			}
			break
		}
	}
	if !found {
		r.Log.Warningf("Sink %s not found", pyStr(target))
		return false
	}
	res, err := r.Tools.Run.Run(pw.Cmd{Argv: []string{"pw-metadata", strconv.FormatInt(id, 10), "target.node",
		strconv.FormatInt(tid, 10)}, Timeout: 3 * time.Second})
	if err == nil && res.Code != 0 {
		err = fmt.Errorf("Command '['pw-metadata', '%d', 'target.node', '%d']' returned non-zero exit status %d.", id, tid, res.Code)
	}
	if err != nil {
		r.Log.Warningf("pw-metadata failed: %s", err)
		return false
	}
	r.Log.Infof("Moved native stream %d -> %s (id=%d)", id, name, tid)
	return true
}

func isStr(v any) bool { _, ok := v.(string); return ok }
