package core

import (
	"encoding/json"
	"fmt"
	"log/slog"
	"os"
	"path/filepath"
	"sort"
	"sync"
	"time"

	"github.com/loteran/arctis-sound-manager/go/internal/device"
	"github.com/loteran/arctis-sound-manager/go/internal/devstate"
	"github.com/loteran/arctis-sound-manager/go/internal/general"
	"github.com/loteran/arctis-sound-manager/go/internal/loopback"
	"github.com/loteran/arctis-sound-manager/go/internal/profile"
	"github.com/loteran/arctis-sound-manager/go/internal/pw"
	"github.com/loteran/arctis-sound-manager/go/internal/settingssanity"
	"github.com/loteran/arctis-sound-manager/go/internal/svc"
)

// Sonar is the sonar_to_pipewire runtime surface the engine drives
// (implemented over internal/sonarrt).
type Sonar interface {
	loopback.SonarBackend
	SafeModeArmed() (bool, error)
	MaybeRecoverFromSafeMode() error
	EnsureFilterChainHealthy() error
	ResetFilterChainSafeMode() bool
	// ResolveMicroInputSource is resolve_micro_input_source().
	ResolveMicroInputSource() (string, error)
	// ChannelOutputs is _load_channel_outputs().
	ChannelOutputs() map[string]any
	// EnsureMaxChannelsPass is external_output.ensure_max_channels_pass(data).
	EnsureMaxChannelsPass(data pw.Dump) error
}

// Redirect is the RedirectMixin surface (implemented over internal/watchdog).
type Redirect interface {
	RedirectToMediaSink()
	RedirectAudioOnDisconnect() error
	ScheduleOfflineRedirect()
	CancelOfflineRedirect()
	WakeFromIdleCut()
}

// OLED is the display manager while a gamedac headset is attached.
type OLED interface {
	OnStatusChanged(key string, value any)
	SetBrightness(level int)
	SetCustomDisplay(enabled bool) error
	Refresh() error
	InvalidateWeatherCache()
	ShowSplash()
	Stop()
}

// MicAutoswitchModes is _MIC_AUTOSWITCH_MODES.
var MicAutoswitchModes = map[int]string{0: "off", 1: "connection", 2: "mute", 3: "both"}

// ResolveMicAutoswitchTarget is resolve_mic_autoswitch_target; "" = None.
func ResolveMicAutoswitchTarget(mode, key, onlineVar string, isOnline, micMuted bool, alt string) string {
	if mode == "off" || alt == "" {
		return ""
	}
	if mode == "connection" && onlineVar != "" && key == onlineVar {
		if !isOnline {
			return alt
		}
		return "__auto__"
	}
	if mode == "mute" && key == "mic_status" {
		if micMuted {
			return alt
		}
		return "__auto__"
	}
	if mode == "both" && ((onlineVar != "" && key == onlineVar) || key == "mic_status") {
		if !isOnline || micMuted {
			return alt
		}
		return "__auto__"
	}
	return ""
}

// SinkIDSettings is _SINK_ID_SETTINGS.
var SinkIDSettings = []string{"external_output_device", "redirect_audio_on_disconnect_device", "generic_output_device"}

// VolumeRestoreTicks is _VOLUME_RESTORE_TICKS.
const VolumeRestoreTicks = 6

// MixJitterTolerance is _MIX_JITTER_TOLERANCE.
const MixJitterTolerance = 1

// Core is CoreEngine's audio half.
type Core struct {
	Log      *slog.Logger
	Tools    *pw.Tools
	Svc      *svc.Controller
	General  *general.Settings
	Loops    *loopback.Manager
	Ops      *loopback.Ops
	Hush     *Hush
	Sonar    Sonar
	Redirect Redirect
	Profiles []*profile.Profile
	// ConfDir is the WirePlumber conf dir the quirks write into.
	ConfDir string
	// ConnectedIDs lists the identities of every attached supported device.
	ConnectedIDs func() []string
	// NewOLED starts the display for a gamedac headset (nil: never;
	// a nil OLED: this headset has no screen).
	NewOLED func(e *device.Engine) (OLED, error)
	// ReplaySettings is _schedule_settings_replay.
	ReplaySettings func()

	mu                sync.Mutex
	profile           *profile.Profile
	engine            *device.Engine
	ready             bool
	sinkIDsMigrated   bool
	loggedNoDevice    bool
	sanityKey         string
	findings          []string
	sessionID         int
	volumePending     map[string]int
	channelStreams    map[string]string
	mediaMix, chatMix int
	mixApplied        bool
	oled              OLED
	nodeDescriptions  map[string]string
	stopping          bool
	loggedNoSink      bool
	loggedNoGeneric   bool
	generic           genericScan

	// buildMu: one (re)build of the channels at a time.
	buildMu sync.Mutex
	// streamerMu queues streamer mode changes: Ops skips a call made while
	// another is in flight, which would lose the later switch.
	streamerMu sync.Mutex

	balanceMu sync.Mutex
	// balance is the left/right factors last applied (nil: none yet).
	balance *[2]float64
}

// New wires a Core.
func New(log *slog.Logger) *Core {
	return &Core{Log: log, volumePending: map[string]int{}, mediaMix: 100, chatMix: 100,
		nodeDescriptions: map[string]string{}}
}

func (c *Core) gstr(k string) string { s, _ := c.General.Get(k).(string); return s }
func (c *Core) gbool(k string) bool  { b, _ := c.General.Get(k).(bool); return b }
func (c *Core) gint(k string) int {
	switch v := c.General.Get(k).(type) {
	case int:
		return v
	case bool:
		if v {
			return 1
		}
	case float64:
		return int(v)
	}
	return 0
}

// Ready is _device_ready.
func (c *Core) Ready() bool { c.mu.Lock(); defer c.mu.Unlock(); return c.ready }

// SessionID is _device_session_id (the watchdog drops anti-flap state on change).
func (c *Core) SessionID() int { c.mu.Lock(); defer c.mu.Unlock(); return c.sessionID }

// SettingsFindings is _settings_findings.
func (c *Core) SettingsFindings() []string {
	c.mu.Lock()
	defer c.mu.Unlock()
	return append([]string(nil), c.findings...)
}

// Start is CoreEngine.start's audio part: recover hushed outputs, apply the quantum.
func (c *Core) Start() {
	c.Hush.Recover()
	c.Tools.ApplyForceQuantum(c.gint("pipewire_quantum"))
}

// MigrateUnstableOutputIDs is _migrate_unstable_output_ids (once per run).
func (c *Core) MigrateUnstableOutputIDs() {
	c.mu.Lock()
	if c.sinkIDsMigrated {
		c.mu.Unlock()
		return
	}
	c.sinkIDsMigrated = true
	c.mu.Unlock()
	values := map[string]string{}
	for _, k := range SinkIDSettings {
		if v := c.gstr(k); v != "" {
			values[k] = v
		}
	}
	if len(values) == 0 {
		return
	}
	sinks, err := c.Tools.PulseSinks()
	if err != nil {
		c.Log.Debug(fmt.Sprintf("output id migration skipped: %v", err))
		return
	}
	changes := pw.MigrateUnstableSinkIDs(values, sinks)
	keys := make([]string, 0, len(changes))
	for k := range changes {
		keys = append(keys, k)
	}
	sort.Strings(keys)
	for _, k := range keys {
		c.Log.Info(fmt.Sprintf("Saved output %s=%q pinned to %s (shared nick)", k, values[k], changes[k]))
		if err := c.General.Set(k, changes[k]); err != nil {
			c.Log.Debug(fmt.Sprintf("output id migration skipped: %v", err))
		}
	}
}

// discoverPhysicalNodes is _discover_physical_nodes.
func (c *Core) discoverPhysicalNodes(p *profile.Profile, productID int) (game, chat, src string) {
	return c.discoverNodes(p, productID, 8, 500*time.Millisecond)
}

func (c *Core) discoverNodes(p *profile.Profile, productID, attempts int, delay time.Duration) (game, chat, src string) {
	var pids []int64
	for _, id := range append(append([]int{}, p.ProductIDs...), p.AudioProductIDs...) {
		pids = append(pids, int64(id))
	}
	if len(pids) == 0 && productID != 0 {
		pids = []int64{int64(productID)}
	}
	name := func(s *pw.Sink) string {
		if s == nil {
			return ""
		}
		return s.Name
	}
	vendor := int64(p.VendorID)
	for i := 0; i < attempts; i++ {
		g, ch := c.Tools.GetArctisSinksClassified(vendor, pids)
		s := c.Tools.GetPhysicalSource(vendor, pids)
		if g != nil || ch != nil {
			return name(g), name(ch), name(s)
		}
		if i < attempts-1 {
			time.Sleep(delay)
		}
	}
	g, ch := c.Tools.GetArctisSinksClassified(vendor, nil)
	if g != nil || ch != nil {
		c.Log.Warn(fmt.Sprintf("No sink matched PID 0x%04x exactly — falling back to vendor-only match: game=%s chat=%s",
			productID, pyNone(name(g)), pyNone(name(ch))))
		return name(g), name(ch), name(c.Tools.GetPhysicalSource(vendor, nil))
	}
	return "", "", ""
}

func pyNone(s string) string {
	if s == "" {
		return "None"
	}
	return s
}

// runSettingsSanity is _run_settings_sanity.
func (c *Core) runSettingsSanity(p *profile.Profile, sinkNames ...string) {
	key := fmt.Sprintf("%d:%s", p.VendorID, p.Name)
	c.mu.Lock()
	if c.sanityKey == key {
		c.mu.Unlock()
		return
	}
	c.sanityKey = key
	c.mu.Unlock()
	headset := map[string]bool{p.Name: true}
	inNames := map[string]bool{}
	for _, n := range sinkNames {
		if n != "" {
			headset[n] = true
		}
		inNames[n] = true
	}
	avail := map[string]bool{}
	for _, s := range c.Tools.SinkListWrapper() {
		avail[s.Name] = true
		if s.Description != "" && inNames[s.Name] {
			headset[s.Description] = true
		}
	}
	var ids []string
	if c.ConnectedIDs != nil {
		ids = c.ConnectedIDs()
	}
	findings := settingssanity.Check(c.General, setList(headset), ids, setList(avail))
	settingssanity.Apply(c.General, findings, func(k string, v any) {
		if err := c.General.Set(k, v); err != nil {
			c.Log.Warn(fmt.Sprintf("settings sanity check failed: %v", err))
		}
	})
	msgs := settingssanity.Messages(findings)
	c.mu.Lock()
	c.findings = msgs
	c.mu.Unlock()
	for _, m := range msgs {
		c.Log.Warn("settings sanity: " + m)
	}
}

func setList(m map[string]bool) []string {
	out := make([]string, 0, len(m))
	for k := range m {
		out = append(out, k)
	}
	sort.Strings(out)
	return out
}

func (c *Core) applyQuirks(p *profile.Profile) {
	restart := func() { c.Svc.Restart(svc.Opts{Timeout: 20 * time.Second}, "wireplumber") }
	c.Tools.ApplyAlsaHeadroomQuirk(c.ConfDir, p.AlsaHeadroom, restart)
	c.Tools.ApplyNoSuspendQuirk(c.ConfDir, restart)
}

// repairConfigs is the check_and_fix_stale_configs + restart block.
func (c *Core) repairConfigs(generic bool) {
	fixed, needsPW, err := c.Sonar.CheckAndFixStaleConfigs()
	if err != nil {
		c.Log.Warn(fmt.Sprintf("check_and_fix_stale_configs failed: %v", err))
		return
	}
	if !fixed {
		return
	}
	if generic {
		if needsPW {
			c.Svc.Restart(svc.Opts{Timeout: 20 * time.Second}, "pipewire", "wireplumber", "pipewire-pulse")
		}
		c.Svc.Restart(svc.Opts{Timeout: 20 * time.Second}, "filter-chain")
		return
	}
	if needsPW {
		c.Log.Info("Stale PipeWire configs migrated — restarting PipeWire")
		c.Svc.Restart(svc.Opts{Timeout: 20 * time.Second}, "pipewire", "wireplumber", "pipewire-pulse")
		c.Svc.Restart(svc.Opts{Timeout: 20 * time.Second}, "filter-chain")
	} else {
		c.Log.Info("Stale Sonar configs fixed — restarting filter-chain")
		c.Svc.Restart(svc.Opts{Timeout: 15 * time.Second}, "filter-chain")
	}
}

// Configure is the audio half of configure_virtual_sinks, run once the
// headset e (profile p) is attached and before init_sleep/init_device.
// Returns false when routing was skipped (no physical sink).
func (c *Core) Configure(e *device.Engine) bool {
	c.buildMu.Lock()
	defer c.buildMu.Unlock()
	p := e.Profile
	c.MigrateUnstableOutputIDs()
	c.mu.Lock()
	if c.profile != nil && c.profile != p {
		c.mu.Unlock()
		c.Teardown()
		c.mu.Lock()
	}
	c.loggedNoDevice = false
	c.profile, c.engine = p, e
	c.mu.Unlock()

	c.applyQuirks(p)

	c.mu.Lock()
	attempts := 8
	if c.loggedNoSink {
		attempts = 1 // the caller retries; do not hold its loop up each time
	}
	c.mu.Unlock()
	game, chat, in := c.discoverNodes(p, e.ProductID, attempts, 500*time.Millisecond)
	if game == "" && chat == "" {
		c.mu.Lock()
		logged := c.loggedNoSink
		c.loggedNoSink = true
		c.mu.Unlock()
		if !logged {
			c.Log.Error(fmt.Sprintf("No physical ALSA sink found for %s (0x%04x:0x%04x) after retries. "+
				"Audio routing is skipped until it shows up (retrying). "+
				"Check that PipeWire exposes the device: `pactl list sinks short | grep -i arctis`. "+
				"If it stays missing, replug the dongle.", p.Name, p.VendorID, e.ProductID))
		}
		return false
	}
	c.mu.Lock()
	c.loggedNoSink = false
	c.mu.Unlock()
	fallback := game
	if fallback == "" {
		fallback = chat
	}
	or := func(a, b string) string {
		if a != "" {
			return a
		}
		return b
	}
	devstate.SetCurrentDevice(or(game, fallback), or(chat, fallback), in, p.SpatialEngine, p.Name, p.ChannelLabel)

	c.runSettingsSanity(p, game, chat)

	if err := c.Sonar.MaybeRecoverFromSafeMode(); err != nil {
		c.Log.Warn(fmt.Sprintf("maybe_recover_from_safe_mode failed: %v", err))
	}
	if err := c.Sonar.EnsureFilterChainHealthy(); err != nil {
		c.Log.Warn(fmt.Sprintf("ensure_filter_chain_healthy failed: %v", err))
	}
	c.repairConfigs(false)
	c.SetupLoopbacks()
	c.ClaimDefaultSource()
	return true
}

// Finish is _finish_configure_virtual_sinks_body after init_device: OLED,
// redirect to the media sink, ready.
func (c *Core) Finish(e *device.Engine) {
	c.StopOLED()
	if c.NewOLED != nil {
		if o, err := c.NewOLED(e); err != nil {
			c.Log.Error(fmt.Sprintf("OLED display disabled, initialisation failed: %v", err))
		} else if o != nil {
			c.mu.Lock()
			c.oled = o
			c.mu.Unlock()
		}
	}
	c.Redirect.RedirectToMediaSink()
	c.mu.Lock()
	c.ready = true
	c.mu.Unlock()
}

// resolveSinkName is _resolve_sink_name.
func (c *Core) resolveSinkName(wanted string, source bool) string {
	if wanted == "" {
		return ""
	}
	var nodes []pw.Sink
	var err error
	if source {
		nodes, err = c.Tools.PulseSources()
	} else {
		nodes, err = c.Tools.PulseSinks()
	}
	if err != nil {
		c.Log.Debug(fmt.Sprintf("could not resolve generic output %q: %v", wanted, err))
		return ""
	}
	for _, n := range nodes {
		if wanted == n.Name || wanted == n.Props["node.nick"] {
			d := n.Props["node.description"]
			if d == "" {
				d = n.Description
			}
			if d == "" {
				d = n.Name
			}
			c.mu.Lock()
			c.nodeDescriptions[n.Name] = d
			c.mu.Unlock()
			return n.Name
		}
	}
	return ""
}

// GenericDevices is generic_devices(); nil when not in generic mode.
func (c *Core) GenericDevices() map[string]string {
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.profile == nil || !c.profile.Generic {
		return nil
	}
	out, mic := devstate.PhysicalOutGame(), devstate.PhysicalIn()
	d := func(n string) string {
		if v, ok := c.nodeDescriptions[n]; ok {
			return v
		}
		return n
	}
	return map[string]string{"output": d(out), "input": d(mic)}
}

// NoDevice is the "no Arctis found" branch: generic mode (#189) or a
// throttled warning. Returns true when generic mode handled the pass.
func (c *Core) NoDevice() bool {
	c.MigrateUnstableOutputIDs()
	if !c.gbool("generic_device_mode") {
		c.mu.Lock()
		wasGeneric := c.profile != nil && c.profile.Generic
		c.generic = genericScan{}
		if !c.loggedNoDevice {
			c.Log.Warn("No supported device connected, skipping virtual sink setup")
			c.loggedNoDevice = true
		}
		c.mu.Unlock()
		if wasGeneric { // switched off
			c.Teardown()
		}
		return false
	}
	var gp *profile.Profile
	for _, p := range c.Profiles {
		if p.Generic {
			gp = p
			break
		}
	}
	if gp == nil {
		c.mu.Lock()
		logged := c.loggedNoGeneric
		c.loggedNoGeneric = true
		c.mu.Unlock()
		if !logged {
			c.Log.Error("generic_device_mode is on but no profile declaring 'generic: true' " +
				"was loaded — devices/generic.yaml is missing or was skipped as " +
				"invalid; see the 'Skipping invalid device YAML' warnings above")
		}
		return false
	}
	want := [2]string{c.gstr("generic_output_device"), c.gstr("generic_input_device")}
	c.mu.Lock()
	c.loggedNoGeneric = false
	built := c.ready && c.profile != nil && c.profile.Generic
	due := c.generic.due(want, built, time.Now())
	c.mu.Unlock()
	if !due {
		return true
	}
	wanted := want[0]
	sink := c.resolveSinkName(wanted, false)
	c.mu.Lock()
	if sink == "" {
		if !c.loggedNoDevice {
			w := wanted
			if w == "" {
				w = "(unset)"
			}
			c.Log.Warn(fmt.Sprintf("Generic mode: output device %q is not in the graph — "+
				"waiting for it. Pick another in Settings if it is gone for good.", w))
			c.loggedNoDevice = true
		}
		c.mu.Unlock()
		return true
	}
	c.loggedNoDevice = false
	other := c.profile != nil && c.profile != gp
	c.mu.Unlock()
	if other {
		c.Teardown()
	}
	c.buildMu.Lock()
	defer c.buildMu.Unlock()
	c.mu.Lock()
	c.profile, c.engine = gp, nil
	c.mu.Unlock()
	source := c.resolveSinkName(want[1], true)
	devstate.SetCurrentDevice(sink, sink, source, gp.SpatialEngine, gp.Name, gp.ChannelLabel)
	mic := ", no microphone configured"
	if source != "" {
		mic = ", microphone from " + source
	}
	c.Log.Info("Generic mode: channels on " + sink + mic)
	c.repairConfigs(true)
	c.SetupLoopbacks()
	if source != "" {
		c.ClaimDefaultSource()
	}
	c.Redirect.RedirectToMediaSink()
	c.mu.Lock()
	c.ready = true
	c.generic.done = want
	c.mu.Unlock()
	return true
}

// genericScan paces generic mode's look at the audio graph: NoDevice runs
// every 2 s for as long as no headset is plugged in.
type genericScan struct {
	done  [2]string // the output and microphone the channels were built for
	want  [2]string
	tries int
	next  time.Time
}

const (
	genericFastTries = 15 // every pass at first: the output appears at login
	genericSlowRetry = 10 * time.Second
)

// due reports whether this pass has to ask PipeWire: never once the channels
// are built for want, every pass while the output is newly awaited, then
// every genericSlowRetry.
func (g *genericScan) due(want [2]string, built bool, now time.Time) bool {
	if built && g.done == want {
		g.tries = 0
		return false
	}
	if want != g.want {
		g.want, g.tries, g.next = want, 0, time.Time{}
	}
	if now.Before(g.next) {
		return false
	}
	if g.tries++; g.tries >= genericFastTries {
		g.next = now.Add(genericSlowRetry)
	}
	return true
}

// ReconfigureChannels rebuilds the channels for a setting that adds or
// removes one (aux_enabled).
func (c *Core) ReconfigureChannels(e *device.Engine) {
	if e != nil {
		c.Configure(e)
		return
	}
	c.mu.Lock()
	generic := c.profile != nil && c.profile.Generic && c.ready
	c.mu.Unlock()
	if generic {
		c.buildMu.Lock()
		defer c.buildMu.Unlock()
		c.repairConfigs(true)
		c.SetupLoopbacks()
	}
}

// ApplyStreamerMode puts the streamer_mode setting into effect.
func (c *Core) ApplyStreamerMode() {
	c.streamerMu.Lock()
	defer c.streamerMu.Unlock()
	c.Ops.ApplyStreamerMode()
}

// ApplyOutputBalance puts the left/right levels on the headset sink. The
// levels applied before are what the sink's volume is read with: a changed
// factor must not be taken for a changed master volume.
func (c *Core) ApplyOutputBalance() {
	c.balanceMu.Lock()
	defer c.balanceMu.Unlock()
	l, r := BalanceLevels(c.General.Get)
	c.Ops.ApplyOutputBalance(c.deviceState(), c.balance)
	c.balance = &[2]float64{l, r}
}

func (c *Core) deviceState() loopback.DeviceState {
	return loopback.DeviceState{PhysicalOutGame: devstate.PhysicalOutGame(),
		PhysicalOutChat: devstate.PhysicalOutChat(), ChannelLabel: devstate.ChannelLabel()}
}

// EQModeIsSonar is _read_eq_mode_is_sonar.
func (c *Core) EQModeIsSonar() bool {
	s, _ := loopback.EQModeIsSonar(c.Sonar.SafeModeArmed, loopback.DefaultEQModeFile())
	return s
}

// SetupLoopbacks is setup_loopbacks.
func (c *Core) SetupLoopbacks() {
	ds := c.deviceState()
	sonar := c.EQModeIsSonar()
	specs, hush, ok := loopback.PlanSetup(ds, sonar, c.gbool("aux_enabled"))
	if !ok {
		c.Log.Info("setup_loopbacks: no device registered, skipping loopback creation")
		return
	}
	c.mu.Lock()
	c.sessionID++
	c.mu.Unlock()
	c.Hush.WhileRebuilding(hush)
	marker := reconfigMarker(c.Tools)
	if err := c.Tools.ReconfigBegin(marker, pw.DefaultReconfigWindowS); err != nil {
		c.Log.Debug(fmt.Sprintf("setup_loopbacks: reconfig window not opened: %v", err))
		marker = ""
	}
	defer func() {
		if marker != "" {
			_ = c.Tools.ReconfigEnd(marker)
		}
	}()
	if err := c.Loops.RecreateAll(specs); err != nil {
		c.Log.Error(fmt.Sprintf("setup_loopbacks: failed to recreate loopbacks: %v", err))
		return
	}
	c.Log.Info(fmt.Sprintf("setup_loopbacks: loopbacks recreated (sonar=%s, game=%s, chat=%s)",
		pyBool(sonar), ds.PhysicalOutGame, ds.PhysicalOutChat))
	c.Ops.LinkLoopbacks(specs, 6, 200*time.Millisecond)
	chans := make([]string, len(specs))
	for i, s := range specs {
		chans[i] = s.Channel
	}
	c.QueueVolumeRestore(chans)
	c.Tools.ReapplyRoutingOverrides(4.0)
	c.mu.Lock()
	snap := c.channelStreams
	if len(snap) > 0 {
		c.channelStreams = nil
	}
	c.mu.Unlock()
	if len(snap) > 0 {
		c.Tools.RestoreChannelStreams(snap, 4.0)
	}
}

func pyBool(b bool) string {
	if b {
		return "True"
	}
	return "False"
}

// reconfigMarker is audio_reconfig._marker_path().
func reconfigMarker(t *pw.Tools) string {
	home, _ := os.UserHomeDir()
	return pw.ReconfigMarkerPath(os.Getenv("XDG_RUNTIME_DIR"), home)
}

// RecreateLoopbacks is the D-Bus RecreateLoopbacks (debounced setup).
func (c *Core) RecreateLoopbacks() {
	c.Ops.RecreateLoopbacks(func() error { c.SetupLoopbacks(); return nil })
}

// RecreateGameMedia is recreate_loopbacks_game_media.
func (c *Core) RecreateGameMedia() {
	if !c.Ops.Debounce.Allow(c.Ops.Clock.Now()) {
		c.Log.Debug("recreate_loopbacks_game_media: debounced")
		return
	}
	c.Log.Info("recreate_loopbacks_game_media: requested via D-Bus")
	ds := c.deviceState()
	if !ds.IsSet() {
		c.Log.Info("recreate_loopbacks_game_media: no device, skipping")
		return
	}
	sonar := c.EQModeIsSonar()
	if sonar {
		c.Ops.RepairSonarConfigs()
	}
	specs, _ := loopback.PlanGameMedia(ds, sonar, c.gbool("aux_enabled"))
	names := make([]string, len(specs))
	for i, s := range specs {
		names[i] = s.CaptureName
	}
	snap := c.snapshotSinkStreams(names)
	for _, s := range specs {
		if err := c.Loops.Recreate(s); err != nil {
			c.Log.Error(fmt.Sprintf("recreate_loopbacks_game_media: unexpected error: %v", err))
			return
		}
	}
	c.Ops.LinkLoopbacks(specs, 6, 200*time.Millisecond)
	c.restoreSinkStreams(snap, 4*time.Second)
	c.Log.Info("recreate_loopbacks_game_media: game+media recreated, chat preserved")
}

// RecreateSingle is recreate_loopback_single.
func (c *Core) RecreateSingle(channel string) {
	if !loopback.SingleEligible(channel) {
		c.Log.Debug(fmt.Sprintf("recreate_loopback_single: channel=%q has no Arctis_* loopback, skipping", channel))
		return
	}
	if !c.Ops.Debounce.Allow(c.Ops.Clock.Now()) {
		c.Log.Debug(fmt.Sprintf("recreate_loopback_single(%s): debounced", channel))
		return
	}
	c.Log.Info(fmt.Sprintf("recreate_loopback_single: channel=%q requested via D-Bus", channel))
	ds := c.deviceState()
	if !ds.IsSet() {
		c.Log.Info("recreate_loopback_single: no device, skipping")
		return
	}
	spec, ok := loopback.PlanSingle(channel, ds, c.EQModeIsSonar(), c.gbool("aux_enabled"))
	if !ok {
		c.Log.Warn(fmt.Sprintf("recreate_loopback_single: spec for channel=%q not found", channel))
		return
	}
	snap := c.snapshotSinkStreams([]string{spec.CaptureName})
	if err := c.Loops.Recreate(spec); err != nil {
		c.Log.Error(fmt.Sprintf("recreate_loopback_single: unexpected error: %v", err))
		return
	}
	c.Ops.LinkLoopbacks([]loopback.Spec{spec}, 6, 200*time.Millisecond)
	c.restoreSinkStreams(snap, 4*time.Second)
	c.Log.Info(fmt.Sprintf("recreate_loopback_single: channel=%q recreated", channel))
}

// snapshotSinkStreams is _snapshot_sink_streams.
func (c *Core) snapshotSinkStreams(names []string) map[string][]int64 {
	found := map[string][]int64{}
	sinks, err := c.Tools.PulseSinks()
	if err != nil {
		c.Log.Debug(fmt.Sprintf("snapshot_sink_streams failed: %v", err))
		return found
	}
	inputs, err := c.Tools.PulseSinkInputs()
	if err != nil {
		c.Log.Debug(fmt.Sprintf("snapshot_sink_streams failed: %v", err))
		return found
	}
	byIdx := map[int64]string{}
	for _, s := range sinks {
		byIdx[s.Index] = s.Name
	}
	want := map[string]bool{}
	for _, n := range names {
		want[n] = true
	}
	for _, si := range inputs {
		if n, ok := byIdx[si.Sink]; ok && want[n] {
			found[n] = append(found[n], si.Index)
		}
	}
	return found
}

// restoreSinkStreams is _restore_sink_streams.
func (c *Core) restoreSinkStreams(snap map[string][]int64, timeout time.Duration) {
	names := make([]string, 0, len(snap))
	for n := range snap {
		names = append(names, n)
	}
	sort.Strings(names)
	for _, name := range names {
		deadline := time.Now().Add(timeout)
		var target *pw.Sink
		for time.Now().Before(deadline) {
			sinks, err := c.Tools.PulseSinks()
			if err != nil {
				c.Log.Warn(fmt.Sprintf("restore_sink_streams failed: %v", err))
				return
			}
			for i := range sinks {
				if sinks[i].Name == name {
					target = &sinks[i]
					break
				}
			}
			if target != nil {
				break
			}
			time.Sleep(200 * time.Millisecond)
		}
		if target == nil {
			c.Log.Warn(fmt.Sprintf("restore_sink_streams: sink %q did not reappear", name))
			continue
		}
		inputs, err := c.Tools.PulseSinkInputs()
		if err != nil {
			c.Log.Warn(fmt.Sprintf("restore_sink_streams failed: %v", err))
			return
		}
		live := map[int64]pw.SinkInput{}
		for _, si := range inputs {
			live[si.Index] = si
		}
		for _, idx := range snap[name] {
			si, ok := live[idx]
			if !ok || si.Sink == target.Index {
				continue
			}
			if err := c.Tools.MoveSinkInput(idx, target.Index); err != nil {
				c.Log.Warn(fmt.Sprintf("restore_sink_streams: move of %d failed: %v", idx, err))
				continue
			}
			c.Log.Info(fmt.Sprintf("restore_sink_streams: stream %d moved back to %q", idx, name))
		}
	}
}

// ClaimDefaultSource is _claim_default_source.
func (c *Core) ClaimDefaultSource() {
	source, err := c.Sonar.ResolveMicroInputSource()
	if err != nil {
		c.Log.Warn(fmt.Sprintf("Could not resolve the micro EQ input source: %v", err))
		return
	}
	if source == "" {
		c.Log.Info(fmt.Sprintf("Leaving the default input alone: nothing is feeding %s "+
			"(manual routing, or no microphone attached)", loopback.MicroCaptureOut))
		return
	}
	if !c.Tools.HasSource(source) {
		c.Log.Info(fmt.Sprintf("Leaving the default input alone: '%s' feeds %s but is not in the graph",
			source, loopback.MicroCaptureOut))
		return
	}
	if err := c.Tools.SetDefaultSource(loopback.MicroCaptureOut); err != nil {
		c.Log.Warn(fmt.Sprintf("set_default_source failed: %v", err))
	}
}

// ── volume restore (#134) ───────────────────────────────────────────────────

// ChannelVolumesFile is channel_volumes.CHANNEL_VOLUMES_FILE.
func ChannelVolumesFile() string {
	home, _ := os.UserHomeDir()
	return filepath.Join(home, ".config", "arctis_manager", "channel_volumes.json")
}

// LoadChannelVolumes is load_channel_volumes().
func LoadChannelVolumes(path string) map[string]int {
	out := map[string]int{}
	raw, err := os.ReadFile(path)
	if err != nil {
		return out
	}
	var m map[string]any
	if json.Unmarshal(raw, &m) != nil {
		return out
	}
	for k, v := range m {
		if f, ok := v.(float64); ok {
			n := int(f)
			if n < 0 {
				n = 0
			}
			if n > 100 {
				n = 100
			}
			out[k] = n
		}
	}
	return out
}

// QueueVolumeRestore is _queue_volume_restore.
func (c *Core) QueueVolumeRestore(channels []string) {
	c.mu.Lock()
	defer c.mu.Unlock()
	for _, ch := range channels {
		c.volumePending[ch] = VolumeRestoreTicks
	}
}

// RestoreChannelVolumes is _restore_channel_volumes: the channels still pending.
func (c *Core) RestoreChannelVolumes(channels []string) map[string]bool {
	saved := LoadChannelVolumes(ChannelVolumesFile())
	still := map[string]bool{}
	for _, ch := range channels {
		spec, ok := c.Loops.Spec(ch)
		if !ok {
			continue
		}
		pct, ok := saved[spec.CaptureName]
		if !ok {
			continue
		}
		if !c.Tools.SetSinkVolumeByNode(spec.CaptureName, pct) {
			still[ch] = true
		} else {
			c.Log.Info(fmt.Sprintf("restored volume %d%% on %s (issue #134)", pct, spec.CaptureName))
		}
	}
	return still
}

// ProcessVolumeRestore is _process_volume_restore (one watchdog tick).
func (c *Core) ProcessVolumeRestore() {
	c.mu.Lock()
	if len(c.volumePending) == 0 {
		c.mu.Unlock()
		return
	}
	pending := make([]string, 0, len(c.volumePending))
	for ch := range c.volumePending {
		pending = append(pending, ch)
	}
	c.mu.Unlock()
	sort.Strings(pending)
	still := c.RestoreChannelVolumes(pending)
	c.mu.Lock()
	defer c.mu.Unlock()
	for _, ch := range pending {
		if still[ch] {
			c.volumePending[ch]--
			if c.volumePending[ch] <= 0 {
				delete(c.volumePending, ch)
			}
		} else {
			delete(c.volumePending, ch)
		}
	}
}

// ── status reactions ────────────────────────────────────────────────────────

func mixValue(v any) (int, bool) {
	switch x := v.(type) {
	case int:
		return x, true
	case int64:
		return int(x), true
	case float64:
		return int(x), true
	}
	return 0, false
}

// ManageMixChange is manage_mix_change.
func (c *Core) ManageMixChange(e *device.Engine) {
	if e == nil {
		return
	}
	if e.RawStatus("media_mix") == nil || e.RawStatus("chat_mix") == nil {
		return
	}
	parsed := e.Status()
	c.mu.Lock()
	nm, ok1 := mixValue(parsed["media_mix"])
	if !ok1 {
		nm = c.mediaMix
	}
	nc, ok2 := mixValue(parsed["chat_mix"])
	if !ok2 {
		nc = c.chatMix
	}
	first := !c.mixApplied
	if !first && nm == c.mediaMix && nc == c.chatMix {
		c.mu.Unlock()
		return
	}
	if !first && c.mixIsJitter(nm, nc) {
		c.Log.Debug(fmt.Sprintf("Ignoring ChatMix jitter: media %d→%d, chat %d→%d", c.mediaMix, nm, c.chatMix, nc))
		c.mu.Unlock()
		return
	}
	c.mediaMix, c.chatMix, c.mixApplied = nm, nc, true
	c.mu.Unlock()
	if err := c.Tools.SetMix(nm, nc, c.General.ChatmixChannels()); err != nil {
		c.Log.Warn(fmt.Sprintf("set_mix failed: %v", err))
	}
}

func (c *Core) mixIsJitter(nm, nc int) bool {
	for _, p := range [][2]int{{nm, c.mediaMix}, {nc, c.chatMix}} {
		n, cur := p[0], p[1]
		if n != cur && (n == 0 || n == 100) {
			return false
		}
		d := n - cur
		if d < 0 {
			d = -d
		}
		if d > MixJitterTolerance {
			return false
		}
	}
	return true
}

// OnStatusKey is on_device_status_changed(key, value).
func (c *Core) OnStatusKey(e *device.Engine, key string, value any) {
	p := e.Profile
	if p.Online != nil && key == p.Online.Variable {
		if e.Online() {
			c.Redirect.CancelOfflineRedirect()
			c.Redirect.WakeFromIdleCut()
			c.Redirect.RedirectToMediaSink()
			if c.ReplaySettings != nil {
				c.ReplaySettings()
			}
		} else {
			c.Redirect.ScheduleOfflineRedirect()
		}
	}
	if key == "eq_band_value" {
		if idx, ok := mixValue(e.RawStatus("eq_band_index")); ok {
			if v, ok := mixValue(value); ok {
				e.UpdateEqBandFile(idx-1, v)
			}
		}
	}
	c.autoSwitchMic(e, key)
	if o := c.currentOLED(); o != nil {
		o.OnStatusChanged(key, value)
	}
	if key == "media_mix" || key == "chat_mix" {
		c.ManageMixChange(e)
	}
}

// autoSwitchMic is _auto_switch_mic.
func (c *Core) autoSwitchMic(e *device.Engine, key string) {
	mode, ok := MicAutoswitchModes[c.gint("micro_autoswitch")]
	if !ok {
		mode = "off"
	}
	alt := c.gstr("micro_alt_source")
	if mode == "off" || alt == "" {
		return
	}
	onlineVar := ""
	if e.Profile.Online != nil {
		onlineVar = e.Profile.Online.Variable
	}
	muted := false
	if e.RawStatus("mic_status") != nil {
		muted = e.Status()["mic_status"] == "muted"
	}
	target := ResolveMicAutoswitchTarget(mode, key, onlineVar, e.Online(), muted, alt)
	if target == "" {
		return
	}
	cur := c.gstr("micro_input_source")
	if cur == "" {
		cur = "__auto__"
	}
	if cur == target {
		return
	}
	if err := c.General.Set("micro_input_source", target); err != nil {
		c.Log.Warn(fmt.Sprintf("Auto mic-switch: could not persist source: %v", err))
		return
	}
	which := "headset mic"
	if target != "__auto__" {
		which = "alternate mic"
	}
	c.Log.Info(fmt.Sprintf("Auto mic-switch (%s): Sonar Micro EQ input → %s", mode, which))
	if err := c.Sonar.EnsureMicroCaptureLink(); err != nil {
		c.Log.Warn(fmt.Sprintf("Auto mic-switch: relink failed: %v", err))
	}
}

// ── teardown / stop ─────────────────────────────────────────────────────────

// Teardown is teardown()'s audio half (the daemon sends the shutdown
// commands and releases the hidraw handle).
func (c *Core) Teardown() {
	c.StopOLED()
	if snap := c.Tools.SnapshotChannelStreams(); len(snap) > 0 {
		c.mu.Lock()
		c.channelStreams = snap
		c.mu.Unlock()
	}
	if err := c.Redirect.RedirectAudioOnDisconnect(); err != nil {
		c.Log.Warn(fmt.Sprintf("Error redirecting audio on disconnect: %v", err))
	}
	c.Loops.StopAll()
	devstate.Clear()
	c.mu.Lock()
	c.profile, c.engine, c.ready = nil, nil, false
	c.mu.Unlock()
}

// Stop is CoreEngine.stop()'s audio half.
func (c *Core) Stop() {
	c.Log.Info("Stopping CoreEngine...")
	c.mu.Lock()
	c.stopping = true
	c.mu.Unlock()
	c.Hush.ForShutdown(devstate.PhysicalOutGame(), devstate.PhysicalOutChat())
	if err := c.Redirect.RedirectAudioOnDisconnect(); err != nil {
		c.Log.Warn(fmt.Sprintf("stop(): redirect on disconnect failed: %v", err))
	}
	c.Loops.StopAll()
	if c.gint("pipewire_quantum") != 0 {
		c.Tools.ApplyForceQuantum(0)
	}
}

// ResetFilterChainSafeMode is CoreEngine.reset_filter_chain_safe_mode.
func (c *Core) ResetFilterChainSafeMode() bool {
	return c.Sonar.ResetFilterChainSafeMode()
}
