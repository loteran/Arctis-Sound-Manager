package loopback

import (
	"errors"
	"log/slog"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"sync"
	"time"
	"unicode/utf8"
)

// This file ports the decision logic of core_loopbacks.py (and the spec
// selection of core.py's setup_loopbacks / recreate_loopbacks_game_media /
// recreate_loopback_single / _read_eq_mode_is_sonar). Everything those
// methods call in sonar_to_pipewire / pw_utils / service_control /
// output_balance / stream_mix / settings is behind Backend, which the daemon
// orchestrator implements with the other ported packages.

// ── Backend: what the orchestrator must implement ───────────────────────────

// Linker owns the ASM playback→EQ links (pw_utils).
type Linker interface {
	// EnsureLoopbackLink is pw_utils.ensure_loopback_link(playback, target).
	EnsureLoopbackLink(playbackName, target string) (bool, error)
	// NodeExists is pw_utils.pw_node_exists(name).
	NodeExists(name string) (bool, error)
}

// Services is service_control.restart(*names, timeout=..., force=...).
type Services interface {
	Restart(names []string, timeout time.Duration, force bool) error
}

// SonarBackend is the sonar_to_pipewire / stream_mix / settings surface.
type SonarBackend interface {
	// CheckAndFixStaleConfigs is check_and_fix_stale_configs() -> (fixed, needs_pw_restart).
	CheckAndFixStaleConfigs() (fixed, needsPWRestart bool, err error)
	// ApplySpatialAudioChange is apply_spatial_audio_change() -> changed.
	ApplySpatialAudioChange() (bool, error)
	// EnsureSpatialEQLinks is ensure_spatial_eq_links(channels); nil = None (all).
	EnsureSpatialEQLinks(channels []string) error
	// SpatialChannels is spatial_channels().
	SpatialChannels() ([]string, error)
	// StreamerModeEnabled is bool(GeneralSettings.read_from_file().streamer_mode).
	StreamerModeEnabled() (bool, error)
	// SyncStreamMixConf is sync_stream_mix_conf(enabled) -> changed.
	SyncStreamMixConf(enabled bool) (bool, error)
	// RestartFilterChain is sonar_to_pipewire._restart_filter_chain().
	RestartFilterChain() error
	EnsurePhysicalOutputLinks() error // ensure_physical_output_links()
	EnsureMicroCaptureLink() error    // ensure_micro_capture_link()
	EnsureStreamMixLinks() error      // ensure_stream_mix_links()
	ApplyStreamMix() (bool, error)    // stream_mix.apply_stream_mix()
	// RegenerateHesuviIfChanged is regenerate_hesuvi_if_changed().
	RegenerateHesuviIfChanged() (bool, error)
}

// BalanceBackend applies output_balance.apply(pulse, sinks,
// output_balance.levels(general_settings), current) over its own short
// pulse connection. sinks is sorted (Python passes a set).
type BalanceBackend interface {
	ApplyOutputBalance(sinks []string, current *[2]float64) (bool, error)
}

// Backend is everything core_loopbacks.py reaches outside this package for.
type Backend interface {
	Linker
	Services
	SonarBackend
	BalanceBackend
}

// StreamMixInputNode is stream_mix.STREAM_MIX_INPUT_NODE.
const StreamMixInputNode = "effect_input.sonar-stream-mix"

// MicroCaptureOut is LoopbacksMixin._MICRO_CAPTURE_OUT.
const MicroCaptureOut = "effect_output.sonar-micro-eq"

// RecreateDebounce is _RECREATE_DEBOUNCE_S.
const RecreateDebounce = 5 * time.Second

// RebuildHush is _REBUILD_HUSH_S.
const RebuildHush = 3 * time.Second

// VolumeRestoreTicks is _VOLUME_RESTORE_TICKS.
const VolumeRestoreTicks = 6

// ── device state / mode ─────────────────────────────────────────────────────

// DeviceState is the part of device_state the loopback decisions read.
type DeviceState struct {
	PhysicalOutGame string
	PhysicalOutChat string
	ChannelLabel    string // get_channel_label()
}

// IsSet is device_state.is_device_set().
func (d DeviceState) IsSet() bool { return d.PhysicalOutGame != "" || d.PhysicalOutChat != "" }

// DefaultEQModeFile is ~/.config/arctis_manager/.eq_mode.
func DefaultEQModeFile() string {
	home, _ := os.UserHomeDir()
	return filepath.Join(home, ".config", "arctis_manager", ".eq_mode")
}

// ErrModeFileEncoding is the UnicodeDecodeError read_text() raises on a
// non-UTF-8 mode file; Python lets it propagate out of _read_eq_mode_is_sonar.
var ErrModeFileEncoding = errors.New("eq mode file is not valid UTF-8")

// EQModeIsSonar is CoreEngine._read_eq_mode_is_sonar: false while the
// filter-chain safe mode is armed (an error from safeModeArmed is ignored),
// else whether modeFile exists and its stripped text is "sonar". Read errors
// mean false; invalid UTF-8 is returned as ErrModeFileEncoding.
func EQModeIsSonar(safeModeArmed func() (bool, error), modeFile string) (bool, error) {
	if safeModeArmed != nil {
		if armed, err := safeModeArmed(); err == nil && armed {
			return false, nil
		}
	}
	if _, err := os.Stat(modeFile); err != nil { // Path.exists()
		return false, nil
	}
	raw, err := os.ReadFile(modeFile)
	if err != nil { // OSError (a directory, permissions, ...)
		return false, nil
	}
	if !utf8.Valid(raw) {
		return false, ErrModeFileEncoding
	}
	// text mode: universal newlines.
	s := strings.ReplaceAll(strings.ReplaceAll(string(raw), "\r\n", "\n"), "\r", "\n")
	return pyStrip(s) == "sonar", nil
}

// pyStrip is str.strip(): trims every char for which str.isspace() is true.
func pyStrip(s string) string {
	return strings.TrimFunc(s, pyIsSpace)
}

func pyIsSpace(r rune) bool {
	switch r {
	case '\t', '\n', '\v', '\f', '\r', ' ', 0x1c, 0x1d, 0x1e, 0x1f, 0x85, 0xa0,
		0x1680, 0x2028, 0x2029, 0x202f, 0x205f, 0x3000:
		return true
	}
	return r >= 0x2000 && r <= 0x200a
}

// ── spec plans (core.py) ────────────────────────────────────────────────────

// PlanSetup is the spec choice of setup_loopbacks: nil, false when no device
// is registered (skip), else make_specs for the current mode. hush is the
// device set handed to _hush_outputs_while_rebuilding (sorted, may hold "").
func PlanSetup(ds DeviceState, sonar, aux bool) (specs []Spec, hush []string, ok bool) {
	if !ds.IsSet() {
		return nil, nil, false
	}
	specs = MakeSpecs(sonar, ds.PhysicalOutGame, ds.PhysicalOutChat, ds.ChannelLabel, aux)
	hush = []string{ds.PhysicalOutGame}
	if ds.PhysicalOutChat != ds.PhysicalOutGame {
		hush = append(hush, ds.PhysicalOutChat)
	}
	sort.Strings(hush)
	return specs, hush, true
}

// PlanGameMedia is the spec choice of recreate_loopbacks_game_media: every
// spec but chat (Arctis_Chat is kept alive — Discord-safe). ok=false when no
// device. The caller runs RepairSonarConfigs first when sonar is true.
func PlanGameMedia(ds DeviceState, sonar, aux bool) ([]Spec, bool) {
	if !ds.IsSet() {
		return nil, false
	}
	var out []Spec
	for _, s := range MakeSpecs(sonar, ds.PhysicalOutGame, ds.PhysicalOutChat, ds.ChannelLabel, aux) {
		if s.Channel != "chat" {
			out = append(out, s)
		}
	}
	return out, true
}

// SingleEligible is recreate_loopback_single's first gate (checked before
// the debounce): only game and media are recreated one by one.
func SingleEligible(channel string) bool { return channel == "game" || channel == "media" }

// PlanSingle is the spec choice of recreate_loopback_single once eligible
// and not debounced: (spec, true) or false when no device / no such spec.
func PlanSingle(channel string, ds DeviceState, sonar, aux bool) (Spec, bool) {
	if !ds.IsSet() {
		return Spec{}, false
	}
	for _, s := range MakeSpecs(sonar, ds.PhysicalOutGame, ds.PhysicalOutChat, ds.ChannelLabel, aux) {
		if s.Channel == channel {
			return s, true
		}
	}
	return Spec{}, false
}

// ── debounce ────────────────────────────────────────────────────────────────

// Debouncer is the shared _last_recreate_loopbacks timestamp (starts at 0,
// like the float 0.0 in CoreEngine.__init__).
type Debouncer struct {
	mu       sync.Mutex
	last     time.Duration
	Interval time.Duration // RecreateDebounce when zero
}

// Allow records now and returns true unless the previous accepted call was
// less than Interval ago.
func (d *Debouncer) Allow(now time.Duration) bool {
	d.mu.Lock()
	defer d.mu.Unlock()
	iv := d.Interval
	if iv == 0 {
		iv = RecreateDebounce
	}
	if now-d.last < iv {
		return false
	}
	d.last = now
	return true
}

// ── Ops: the core_loopbacks methods ─────────────────────────────────────────

// Ops carries the state core_loopbacks methods keep on the engine.
type Ops struct {
	B        Backend
	Clock    Clock
	Log      *slog.Logger
	Debounce *Debouncer

	spatialMu  sync.Mutex
	streamerMu sync.Mutex
}

// NewOps wires Ops with a fresh debouncer.
func NewOps(b Backend, clock Clock, log *slog.Logger) *Ops {
	if log == nil {
		log = slog.Default()
	}
	if clock == nil {
		clock = MonotonicClock{}
	}
	return &Ops{B: b, Clock: clock, Log: log, Debounce: &Debouncer{}}
}

// RecreateLoopbacks is recreate_loopbacks: debounced, then setup (the
// orchestrator's setup_loopbacks); an error is logged, never returned.
// Returns whether setup ran.
func (o *Ops) RecreateLoopbacks(setup func() error) bool {
	if !o.Debounce.Allow(o.Clock.Now()) {
		o.Log.Debug("recreate_loopbacks: debounced")
		return false
	}
	o.Log.Info("recreate_loopbacks: requested via D-Bus")
	if err := setup(); err != nil {
		o.Log.Error("recreate_loopbacks: unexpected error", "err", err)
	}
	return true
}

// LinkLoopbacks is _link_loopbacks(specs, attempts=6, delay=0.2): keyed by
// playback name (a later duplicate's target wins), specs without a target
// skipped; up to max(1, attempts) passes, sleeping delay after every pass
// that left something unlinked. Returns what is still pending.
func (o *Ops) LinkLoopbacks(specs []Spec, attempts int, delay time.Duration) []string {
	var pending orderedMap[string]
	for _, s := range specs {
		if s.Target != "" {
			pending.set(s.PlaybackName, s.Target)
		}
	}
	if attempts < 1 {
		attempts = 1
	}
	for i := 0; i < attempts; i++ {
		if len(pending.keys) == 0 {
			break
		}
		for _, pb := range pending.order() {
			t := pending.vals[pb]
			if ok, err := o.B.EnsureLoopbackLink(pb, t); err == nil && ok {
				pending.pop(pb)
			}
		}
		if len(pending.keys) > 0 {
			o.Clock.Sleep(delay)
		}
	}
	if len(pending.keys) > 0 {
		o.Log.Info("_link_loopbacks: loopback(s) not linkable yet, leaving to watchdog",
			"count", len(pending.keys), "pending", pending.keys)
	}
	return pending.order()
}

// WaitForNodes is _wait_for_nodes(names, timeout_s=8.0): poll every 150 ms
// (all() short-circuits). A NodeExists error propagates.
func (o *Ops) WaitForNodes(names []string, timeout time.Duration) (bool, error) {
	deadline := o.Clock.Now() + timeout
	for o.Clock.Now() < deadline {
		all := true
		for _, n := range names {
			ok, err := o.B.NodeExists(n)
			if err != nil {
				return false, err
			}
			if !ok {
				all = false
				break
			}
		}
		if all {
			return true, nil
		}
		o.Clock.Sleep(150 * time.Millisecond)
	}
	o.Log.Warn("Nodes still missing", "timeout", timeout, "nodes", strings.Join(names, ", "))
	return false, nil
}

// RepairSonarConfigs is _repair_sonar_configs: write the Sonar-only confs a
// switch to Sonar needs, force-restart the filter-chain (and PipeWire when
// a migration asks for it), then wait for the Game/Media EQ inputs. Every
// error is logged and swallowed.
func (o *Ops) RepairSonarConfigs() {
	err := func() error {
		fixed, needsPW, err := o.B.CheckAndFixStaleConfigs()
		if err != nil || !fixed {
			return err
		}
		if needsPW {
			o.Log.Info("Sonar mode: stale PipeWire configs migrated — restarting PipeWire")
			if err := o.B.Restart([]string{"pipewire", "wireplumber", "pipewire-pulse"}, 20*time.Second, false); err != nil {
				return err
			}
			if err := o.B.Restart([]string{"filter-chain"}, 20*time.Second, true); err != nil {
				return err
			}
		} else {
			o.Log.Info("Sonar mode: Sonar configs written — restarting filter-chain")
			if err := o.B.Restart([]string{"filter-chain"}, 15*time.Second, true); err != nil {
				return err
			}
		}
		_, err = o.WaitForNodes([]string{"effect_input.sonar-game-eq", "effect_input.sonar-media-eq"}, 8*time.Second)
		return err
	}()
	if err != nil {
		o.Log.Warn("Sonar config repair failed", "err", err)
	}
}

// OutputBalanceSinks is the sink set of apply_output_balance (sorted,
// empties dropped); ok=false means "return False" before touching pulse.
func OutputBalanceSinks(ds DeviceState) ([]string, bool) {
	if !ds.IsSet() {
		return nil, false
	}
	set := map[string]bool{}
	for _, n := range []string{ds.PhysicalOutGame, ds.PhysicalOutChat} {
		if n != "" {
			set[n] = true
		}
	}
	if len(set) == 0 {
		return nil, false
	}
	out := make([]string, 0, len(set))
	for n := range set {
		out = append(out, n)
	}
	sort.Strings(out)
	return out, true
}

// ApplyOutputBalance is apply_output_balance(current): true when a volume
// changed; any backend error means false.
func (o *Ops) ApplyOutputBalance(ds DeviceState, current *[2]float64) bool {
	sinks, ok := OutputBalanceSinks(ds)
	if !ok {
		return false
	}
	changed, err := o.B.ApplyOutputBalance(sinks, current)
	if err != nil {
		o.Log.Debug("apply_output_balance failed", "err", err)
		return false
	}
	return changed
}

// ApplySpatialAudio is apply_spatial_audio: no-op without a device or while
// another apply is in flight; regenerate the HeSuVi chains (restarting the
// filter-chain when one changed), else re-own the spatial EQ links.
func (o *Ops) ApplySpatialAudio(deviceSet bool) {
	if !deviceSet {
		return
	}
	if !o.spatialMu.TryLock() {
		o.Log.Debug("apply_spatial_audio: already in flight — skipping")
		return
	}
	defer o.spatialMu.Unlock()
	changed, err := o.B.ApplySpatialAudioChange()
	if err == nil {
		if changed {
			o.Log.Info("Spatial Audio changed — filter-chain restarted to apply (#169)")
		} else {
			err = o.B.EnsureSpatialEQLinks(nil)
		}
	}
	if err != nil {
		o.Log.Warn("apply_spatial_audio failed", "err", err)
	}
}

// ApplyStreamerMode is apply_streamer_mode: sync the stream-mix conf with
// the setting, restart the filter-chain only when it changed, and when on,
// wait for the node and link it. Skipped while another apply is in flight.
func (o *Ops) ApplyStreamerMode() {
	if !o.streamerMu.TryLock() {
		o.Log.Debug("apply_streamer_mode: already in flight — skipping")
		return
	}
	defer o.streamerMu.Unlock()
	err := func() error {
		enabled, err := o.B.StreamerModeEnabled()
		if err != nil {
			return err
		}
		changed, err := o.B.SyncStreamMixConf(enabled)
		if err != nil {
			return err
		}
		if changed {
			o.Log.Info("Streamer mode changed — restarting filter-chain", "enabled", enabled)
			if err := o.B.RestartFilterChain(); err != nil {
				return err
			}
		}
		if enabled {
			_, err = o.LinkStreamMixWhenUp(15 * time.Second)
		}
		return err
	}()
	if err != nil {
		o.Log.Warn("apply_streamer_mode failed", "err", err)
	}
}

// LinkStreamMixWhenUp is _link_stream_mix_when_up(timeout_s=15): poll every
// 500 ms for the stream-mix node, then re-own the spatial EQ, physical
// output, mic and stream-mix links and push the gains. Errors propagate.
func (o *Ops) LinkStreamMixWhenUp(timeout time.Duration) (bool, error) {
	deadline := o.Clock.Now() + timeout
	for {
		ok, err := o.B.NodeExists(StreamMixInputNode)
		if err != nil {
			return false, err
		}
		if ok {
			break
		}
		if o.Clock.Now() >= deadline {
			o.Log.Warn("apply_streamer_mode: stream-mix node did not appear", "node", StreamMixInputNode, "timeout", timeout)
			return false, nil
		}
		o.Clock.Sleep(500 * time.Millisecond)
	}
	chans, err := o.B.SpatialChannels()
	if err != nil {
		return false, err
	}
	if chans == nil {
		chans = []string{} // a tuple, never None
	}
	if err := o.B.EnsureSpatialEQLinks(chans); err != nil {
		return false, err
	}
	if err := o.B.EnsurePhysicalOutputLinks(); err != nil {
		return false, err
	}
	if err := o.B.EnsureMicroCaptureLink(); err != nil {
		return false, err
	}
	if err := o.B.EnsureStreamMixLinks(); err != nil {
		return false, err
	}
	return o.B.ApplyStreamMix()
}

// RegenerateHesuvi is regenerate_hesuvi: rewrite the HeSuVi confs without
// restarting; false without a device or on error.
func (o *Ops) RegenerateHesuvi(deviceSet bool) bool {
	if !deviceSet {
		return false
	}
	changed, err := o.B.RegenerateHesuviIfChanged()
	if err != nil {
		o.Log.Warn("regenerate_hesuvi failed", "err", err)
		return false
	}
	return changed
}
