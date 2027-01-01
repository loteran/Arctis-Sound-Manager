package watchdog

import (
	"context"
	"log/slog"
	"sort"
	"strings"
	"sync"

	"github.com/loteran/arctis-sound-manager/go/internal/pw"
	"github.com/loteran/arctis-sound-manager/go/internal/session"
)

// Constants of _loopback_watchdog (same values, same meaning).
const (
	WatchdogInterval  = 5.0   // seconds between ticks
	OrphanGraceTicks  = 3     // unlinkable ticks before checking the target / recreating
	PermFallbackTicks = 6     // permission-refused ticks before degrading the EQ media class (#203)
	FlapThreshold     = 3     // interventions in FlapWindow that trigger a cooldown
	FlapWindow        = 60.0  // seconds
	CooldownBase      = 60.0  // first cooldown, seconds
	CooldownMax       = 300.0 // cooldown cap, seconds
	TargetAbsentTicks = 3     // orphan+target-absent ticks before regen / ensure_filter_chain_healthy
	HopFailTicks      = 6     // failed last-hop ticks before ensure_filter_chain_healthy
)

// StreamMixInputNode is stream_mix.STREAM_MIX_INPUT_NODE.
const StreamMixInputNode = "effect_input.sonar-stream-mix"

// Watchdog is WatchdogMixin + RedirectMixin over the injected dependencies.
// Run is _loopback_watchdog; the redirect methods may be called from other
// goroutines while it runs.
type Watchdog struct {
	E   Engine
	L   Loopbacks
	D   DeviceState
	S   Sonar
	P   Pulse
	C   Clock
	Log *slog.Logger

	mu                     sync.Mutex
	idle                   *session.IdleTracker // self._idle_tracker (nil until Run)
	offlineTimer           Timer                // self._offline_redirect_timer
	disconnectRedirectedTo string               // self._disconnect_redirected_to ("" = None)
}

func (w *Watchdog) log() *slog.Logger {
	if w.Log == nil {
		return slog.Default()
	}
	return w.Log
}

// IdleTracker returns self._idle_tracker (nil before Run started).
func (w *Watchdog) IdleTracker() *session.IdleTracker {
	w.mu.Lock()
	defer w.mu.Unlock()
	return w.idle
}

func (w *Watchdog) setIdle(t *session.IdleTracker) {
	w.mu.Lock()
	w.idle = t
	w.mu.Unlock()
}

// loopState is the per-run local state of _loopback_watchdog.
type loopState struct {
	noneTicks          map[string]int
	permDeniedLogged   map[string]bool
	permDeniedTicks    map[string]int
	flapHistory        map[string][]float64
	cooldownUntil      map[string]float64
	cooldownDur        map[string]float64
	cooldownLogged     map[string]bool
	targetAbsentTicks  map[string]int
	pwSocketSig        *string
	sessionSeen        *int
	hopFailTicks       map[string]int
	streamMixNodeID    any // nil = None
	idleDisarmedLogged bool
}

func newLoopState() *loopState {
	return &loopState{
		noneTicks: map[string]int{}, permDeniedLogged: map[string]bool{},
		permDeniedTicks: map[string]int{}, flapHistory: map[string][]float64{},
		cooldownUntil: map[string]float64{}, cooldownDur: map[string]float64{},
		cooldownLogged: map[string]bool{}, targetAbsentTicks: map[string]int{},
		hopFailTicks: map[string]int{},
	}
}

// Run is _loopback_watchdog: every WatchdogInterval seconds, while a device
// is set, run one tick. It returns nil when Engine.Stopping() turns true and
// the Sleep error when ctx is cancelled.
func (w *Watchdog) Run(ctx context.Context) error {
	st := newLoopState()
	w.setIdle(session.DefaultIdleTracker())
	for !w.E.Stopping() {
		if err := w.C.Sleep(ctx, WatchdogInterval); err != nil {
			return err
		}
		if w.E.Stopping() {
			break
		}
		if !w.D.IsDeviceSet() {
			continue
		}
		w.tick(st)
	}
	return nil
}

func sortedKeys[V any](m map[string]V) []string {
	out := make([]string, 0, len(m))
	for k := range m {
		out = append(out, k)
	}
	sort.Strings(out)
	return out
}

// tick is one iteration of the watchdog loop body after the device check;
// every Python `continue` is a return.
func (w *Watchdog) tick(st *loopState) {
	lg := w.log()
	now := w.C.Now()

	if err := w.E.BluetoothTick(now); err != nil {
		lg.Debug("bluetooth reconnect tick failed", "err", err)
	}

	sessionNow := w.E.DeviceSessionID()
	if st.sessionSeen == nil {
		st.sessionSeen = &sessionNow
	} else if sessionNow != *st.sessionSeen {
		st.sessionSeen = &sessionNow
		if len(st.cooldownUntil) > 0 || len(st.flapHistory) > 0 || len(st.noneTicks) > 0 {
			lg.Info("_loopback_watchdog: new device session — clearing anti-flap state from the previous one",
				"session", sessionNow, "was_cooling", sortedKeys(st.cooldownUntil))
		}
		st.noneTicks = map[string]int{}
		st.flapHistory = map[string][]float64{}
		st.cooldownUntil = map[string]float64{}
		st.cooldownDur = map[string]float64{}
		st.cooldownLogged = map[string]bool{}
		st.targetAbsentTicks = map[string]int{}
		w.setIdle(session.DefaultIdleTracker())
		st.idleDisarmedLogged = false
	}

	cooled := map[string]bool{}
	for ch, until := range st.cooldownUntil {
		if now < until {
			cooled[ch] = true
		}
	}

	overridesNeeded := false

	recordIntervention := func(channel string) {
		hist := append(st.flapHistory[channel], now)
		cutoff := now - FlapWindow
		kept := []float64{}
		for _, t := range hist {
			if t >= cutoff {
				kept = append(kept, t)
			}
		}
		st.flapHistory[channel] = kept
		if len(kept) >= FlapThreshold {
			dur, ok := st.cooldownDur[channel]
			if !ok {
				dur = CooldownBase
			}
			st.cooldownUntil[channel] = now + dur
			st.cooldownDur[channel] = min(dur*2.0, CooldownMax)
			lg.Warn("_loopback_watchdog: loopback flapping — backing off; audio for this channel may be degraded but stable",
				"channel", channel, "recreations", len(kept), "window_s", int(FlapWindow), "cooldown_s", int(dur))
			st.flapHistory[channel] = []float64{}
			st.cooldownLogged[channel] = false
		}
	}

	for ch, until := range st.cooldownUntil {
		if now >= until {
			cur, ok := st.cooldownDur[ch]
			if !ok {
				cur = CooldownBase
			}
			st.cooldownDur[ch] = max(cur/2.0, CooldownBase)
		}
	}

	// ── PipeWire socket change detection (issue #90) ──
	if sig, err := w.E.PipeWireSocketSignature(); err != nil {
		lg.Error("_loopback_watchdog: error checking PipeWire socket signature", "err", err)
	} else if st.pwSocketSig == nil {
		st.pwSocketSig = &sig
	} else if sig != *st.pwSocketSig {
		old := *st.pwSocketSig
		st.pwSocketSig = &sig
		lg.Warn("_loopback_watchdog: PipeWire socket changed — recreating all loopbacks to rebind to new socket",
			"old", old, "new", sig)
		specs := w.L.Specs()
		if err := w.L.RecreateAll(specs); err != nil {
			lg.Error("_loopback_watchdog: error checking PipeWire socket signature", "err", err)
		} else {
			chs := make([]string, len(specs))
			for i, s := range specs {
				chs[i] = s.Channel
			}
			w.E.QueueVolumeRestore(chs)
			return
		}
	}

	var skip map[string]bool
	if len(cooled) > 0 {
		skip = cooled
	}
	restarted := w.L.RestartDead(skip)
	restartedSet := map[string]bool{}
	if len(restarted) > 0 {
		lg.Warn("_loopback_watchdog: restarted dead loopback(s)", "channels", restarted)
		for _, ch := range restarted {
			delete(st.noneTicks, ch)
			recordIntervention(ch)
			w.E.MarkVolumeRestore(ch)
		}
		overridesNeeded = true
	}
	for _, ch := range restarted {
		restartedSet[ch] = true
	}
	for ch := range cooled {
		if !st.cooldownLogged[ch] {
			lg.Info("_loopback_watchdog: loopback in anti-flap cooldown — skipping",
				"channel", ch, "remaining_s", int(st.cooldownUntil[ch]-now))
			st.cooldownLogged[ch] = true
		}
	}

	if err := w.E.ProcessVolumeRestore(); err != nil {
		lg.Error("_loopback_watchdog: error restoring channel volumes", "err", err)
	}

	// ── Link-enforcement pass ──
	linkData, ok := w.E.PwDumpOrNone()
	if !ok {
		lg.Warn("_loopback_watchdog: pw-dump unreadable this tick — skipping, rather than treating the graph as empty")
		w.safeAudioHealthTick(false)
		return
	}
	if linkData == nil {
		linkData = pw.Dump{}
	}
	w.safeAudioHealthTick(true)
	if err := w.linkPass(st, linkData, cooled, restartedSet, recordIntervention, &overridesNeeded); err != nil {
		lg.Error("_loopback_watchdog: unexpected error in mislink check", "err", err)
	}

	// ── Last-hop passes ──
	var physicalSkip map[string]bool
	w.mu.Lock()
	cutInForce := w.idle != nil && w.idle.State == "idle" && !w.idle.Disarmed
	w.mu.Unlock()
	if cutInForce && w.IdleOffMinutes() > 0 {
		physicalSkip = map[string]bool{w.D.PhysicalOutGame(): true, w.D.PhysicalOutChat(): true}
	}

	chans := w.S.SpatialChannels()
	w.EnforceLinkHop("spatial EQ", func(d pw.Dump) (bool, error) {
		r, err := w.S.EnsureSpatialEQLinks(chans, d, physicalSkip)
		return HopResultOK(r), err
	}, linkData, st.hopFailTicks, HopFailTicks)

	w.EnforceLinkHop("physical output", func(d pw.Dump) (bool, error) {
		r, err := w.S.EnsurePhysicalOutputLinks(d, physicalSkip)
		return HopResultOK(r), err
	}, linkData, st.hopFailTicks, HopFailTicks)

	if err := w.E.EnsureMaxChannelsPass(linkData); err != nil {
		lg.Debug("external profile pass failed", "err", err)
	}

	if pyTruthy(w.E.Setting("output_balance_enabled")) {
		if err := w.E.ApplyOutputBalance(); err != nil {
			lg.Debug("output balance pass failed", "err", err)
		}
	}

	w.RediscoverPhysicalInputIfMissing()

	w.EnforceLinkHop("micro capture", w.S.EnsureMicroCaptureLink, linkData, st.hopFailTicks, HopFailTicks)

	// ── Streamer mode mix ──
	if err := w.streamMixPass(st, linkData); err != nil {
		lg.Error("_loopback_watchdog: stream mix pass failed", "err", err)
	}

	if overridesNeeded {
		if err := w.E.ReapplyRoutingOverrides(); err != nil {
			lg.Error("_loopback_watchdog: error reapplying routing overrides", "err", err)
		}
	}

	if err := w.idlePass(st, now, linkData); err != nil {
		lg.Error("idle_detect: tick failed", "err", err)
	}
}

// safeAudioHealthTick is _safe_audio_health_tick: errors are only logged.
func (w *Watchdog) safeAudioHealthTick(ok bool) {
	if err := w.E.AudioHealthTick(ok); err != nil {
		w.log().Debug("_audio_health_tick failed", "ok", ok, "err", err)
	}
}

// linkPass is the loopback→EQ link loop; a returned error is the exception
// that aborted it.
func (w *Watchdog) linkPass(st *loopState, data pw.Dump, cooled, restarted map[string]bool,
	recordIntervention func(string), overridesNeeded *bool) error {
	lg := w.log()
	for _, spec := range w.L.Specs() {
		channel := spec.Channel
		if cooled[channel] {
			continue
		}
		if restarted[channel] {
			delete(st.noneTicks, channel)
			continue
		}
		if !w.L.IsRunning(channel) {
			continue
		}
		linked, outcome, err := w.E.EnsureLoopbackLink(spec.PlaybackName, spec.Target, data)
		if err != nil {
			return err
		}
		if linked {
			delete(st.noneTicks, channel)
			delete(st.targetAbsentTicks, channel)
			continue
		}
		if outcome != nil && outcome.Denied != 0 {
			delete(st.noneTicks, channel)
			delete(st.targetAbsentTicks, channel)
			if !st.permDeniedLogged[channel] {
				st.permDeniedLogged[channel] = true
				lg.Warn("_loopback_watchdog: PipeWire refused links on permissions — not recreating it, that would only drop what still plays. This system starts our clients restricted (#181).",
					"denied", outcome.Denied, "total", outcome.Total, "channel", channel)
			}
			count := st.permDeniedTicks[channel] + 1
			st.permDeniedTicks[channel] = count
			if count >= PermFallbackTicks {
				delete(st.permDeniedTicks, channel)
				w.DegradeChannelMediaClass(channel)
			}
			continue
		}
		delete(st.permDeniedTicks, channel)
		delete(st.permDeniedLogged, channel)

		count := st.noneTicks[channel] + 1
		st.noneTicks[channel] = count
		if count < OrphanGraceTicks {
			continue
		}
		delete(st.noneTicks, channel)
		lg.Warn("_loopback_watchdog: loopback unlinkable — checking target", "channel", channel, "ticks", count)

		if spec.Target != "" {
			exists, err := w.E.PwNodeExists(spec.Target)
			if err != nil {
				return err
			}
			if !exists {
				ta := st.targetAbsentTicks[channel] + 1
				st.targetAbsentTicks[channel] = ta
				lg.Warn("_loopback_watchdog: loopback unlinkable and target absent from PW graph (filter-chain dead?) — skipping recreate",
					"channel", channel, "target", spec.Target, "ticks", ta)
				if ta >= TargetAbsentTicks {
					delete(st.targetAbsentTicks, channel)
					if err := w.regenOrHeal(spec.Target, ta); err != nil {
						lg.Error("_loopback_watchdog: config regen / health check failed", "err", err)
					}
				}
				continue
			}
			delete(st.targetAbsentTicks, channel)
			lg.Warn("_loopback_watchdog: loopback unlinkable (target present) — recreating",
				"channel", channel, "ticks", count)
		}

		if err := w.L.Recreate(spec); err != nil {
			return err
		}
		recordIntervention(channel)
		*overridesNeeded = true
	}
	return nil
}

func (w *Watchdog) regenOrHeal(target string, ta int) error {
	regenerated, err := w.S.EnsureSonarEQConfigs()
	if err != nil {
		return err
	}
	if regenerated {
		w.log().Warn("_loopback_watchdog: target absent — regenerated missing EQ config(s), restarting filter-chain to load them",
			"target", target)
		return w.S.RestartFilterChain()
	}
	w.log().Warn("_loopback_watchdog: target absent and no config to regenerate — calling ensure_filter_chain_healthy()",
		"target", target, "ticks", ta)
	return w.S.EnsureFilterChainHealthy()
}

func (w *Watchdog) streamMixPass(st *loopState, data pw.Dump) error {
	if !StreamerModeOn(w.E.ReadStreamerMode) {
		st.streamMixNodeID = nil
		return nil
	}
	ids := nodeIDsByName(data, StreamMixInputNode)
	if len(ids) != 1 || ids[0] == nil {
		// `_mix_ids[0] if len(_mix_ids) == 1 else None`, then `is not None`.
		st.streamMixNodeID = nil
		return nil
	}
	mixID := ids[0]
	w.EnforceLinkHop("stream mix", w.S.EnsureStreamMixLinks, data, st.hopFailTicks, HopFailTicks)
	if !pyEq(mixID, st.streamMixNodeID) {
		ok, err := w.E.ApplyStreamMix()
		if err != nil {
			return err
		}
		if ok {
			st.streamMixNodeID = mixID
			w.log().Info("_loopback_watchdog: stream mix node (re)created — gains re-applied")
		}
	}
	return nil
}

func (w *Watchdog) idlePass(st *loopState, now float64, data pw.Dump) error {
	lg := w.log()
	minutes := w.IdleOffMinutes()
	w.mu.Lock()
	t := w.idle
	if minutes > 0 {
		t.IdleAfterS = float64(minutes * 60)
	}
	w.mu.Unlock()

	active := session.ActiveChannels(dumpAny(data))
	w.mu.Lock()
	transition := t.Feed(now, len(active) > 0)
	idleAfter, disarmed := t.IdleAfterS, t.Disarmed
	w.mu.Unlock()
	sort.Strings(active)

	switch transition {
	case session.TransitionCut:
		if minutes > 0 {
			n, err := w.S.ReleasePhysicalOutputLinks(data)
			if err != nil {
				return err
			}
			lg.Info("idle_detect: CUT — no channel active, released link(s) into the physical output (#180)",
				"idle_s", int(idleAfter), "released", n)
		} else {
			lg.Info("idle_detect: would CUT now — no channel active (#180, observation only, not acted on)",
				"idle_s", int(idleAfter))
		}
	case session.TransitionRestore:
		if minutes > 0 {
			chans := w.S.SpatialChannels()
			if _, err := w.S.EnsureSpatialEQLinks(chans, data, nil); err != nil {
				return err
			}
			if _, err := w.S.EnsurePhysicalOutputLinks(data, nil); err != nil {
				return err
			}
			lg.Info("idle_detect: RESTORE — active again, relinked the physical output (#180)", "active", active)
		} else {
			lg.Info("idle_detect: would RESTORE now — active again (#180, observation only, not acted on)", "active", active)
		}
	default:
		if disarmed && !st.idleDisarmedLogged {
			st.idleDisarmedLogged = true
			suffix := ""
			if minutes <= 0 {
				suffix = ", observation only"
			}
			lg.Warn("idle_detect: disarmed for this session — too many transitions in the last hour (#180" + suffix + ")")
		}
	}
	return nil
}

// IdleOffMinutes is _idle_off_minutes: int(headset_idle_off_minutes or 0),
// 0 on TypeError/ValueError.
func (w *Watchdog) IdleOffMinutes() int {
	n, ok := pyIntOf(w.E.Setting("headset_idle_off_minutes"))
	if !ok {
		return 0
	}
	return int(n)
}

// HopResultOK is _hop_result_ok for a dict result: all(values); an empty
// dict (nothing to enforce) is success. A bool result is its own answer.
func HopResultOK(r map[string]bool) bool {
	for _, v := range r {
		if !v {
			return false
		}
	}
	return true
}

// RediscoverPhysicalInputIfMissing is _rediscover_physical_input_if_missing.
func (w *Watchdog) RediscoverPhysicalInputIfMissing() {
	vendor, product, ok := w.E.DeviceIDs()
	if !ok {
		return
	}
	if w.D.PhysicalIn() != "" {
		return
	}
	_, _, source, err := w.E.DiscoverPhysicalNodes(vendor, product, 1, 0.0)
	if err != nil {
		w.log().Debug("mic node re-discovery failed", "err", err)
		return
	}
	if source == "" {
		return
	}
	game := w.D.PhysicalOutGame()
	chat := w.D.PhysicalOutChat()
	spatial := w.D.SpatialEngine()
	name := w.D.DeviceName()
	w.D.SetCurrentDevice(game, chat, source, spatial, name, "")
	w.log().Info("Microphone node appeared after the initial discovery window — the capture link can be established now.",
		"node", source)
}

// DegradeChannelMediaClass is _degrade_channel_media_class (#203).
func (w *Watchdog) DegradeChannelMediaClass(channel string) {
	err := func() error {
		newly, err := w.S.MarkLinkPermissionFallback(channel)
		if err != nil || !newly {
			return err
		}
		if _, err := w.S.EnsureSonarEQConfigs(); err != nil {
			return err
		}
		if err := w.E.RestartService("filter-chain", 20); err != nil {
			return err
		}
		w.log().Warn("_loopback_watchdog: channel regenerated as a pickable sink after repeated permission refusals — it will appear in output pickers, which is the price of it carrying audio at all.",
			"channel", channel)
		return nil
	}()
	if err != nil {
		w.log().Error("_loopback_watchdog: could not degrade channel", "channel", channel, "err", err)
	}
}

// EnforceLinkHop is _enforce_link_hop: run fn on data, retry once on a
// fresh pw-dump, and after maxFailTicks consecutive failed ticks call
// ensure_filter_chain_healthy() once and reset the counter. fn reports
// _hop_result_ok of its result (use HopResultOK for dict results); its
// error is the Python exception (logged, nothing counted).
func (w *Watchdog) EnforceLinkHop(hop string, fn func(pw.Dump) (bool, error), data pw.Dump,
	failTicks map[string]int, maxFailTicks int) {
	err := func() error {
		ok, err := fn(data)
		if err != nil {
			return err
		}
		if ok {
			delete(failTicks, hop)
			return nil
		}
		fresh, readable := w.E.PwDumpOrNone()
		if !readable {
			return nil
		}
		if fresh == nil {
			fresh = pw.Dump{}
		}
		ok, err = fn(fresh)
		if err != nil {
			return err
		}
		if ok {
			w.log().Info("_loopback_watchdog: hop recovered on a fresh pw-dump (the shared snapshot was stale)", "hop", hop)
			delete(failTicks, hop)
			return nil
		}
		count := failTicks[hop] + 1
		failTicks[hop] = count
		if count < maxFailTicks {
			return nil
		}
		delete(failTicks, hop)
		w.log().Warn("_loopback_watchdog: hop still unlinked after consecutive ticks — calling ensure_filter_chain_healthy()",
			"hop", hop, "ticks", count)
		return w.S.EnsureFilterChainHealthy()
	}()
	if err != nil {
		w.log().Error("_loopback_watchdog: error enforcing hop", "hop", hop, "err", err)
	}
}

// StreamerModeOn is _streamer_mode_on: the on-disk streamer_mode, false on
// any error.
func StreamerModeOn(read func() (bool, error)) bool {
	on, err := read()
	return err == nil && on
}

// nodeIDsByName is _index_nodes_by_name(data).get(name, []).
func nodeIDsByName(data pw.Dump, name string) []any {
	var out []any
	for _, o := range data {
		typ, _ := o["type"].(string)
		if !strings.HasSuffix(typ, "Node") {
			continue
		}
		info, _ := o["info"].(map[string]any)
		props, _ := info["props"].(map[string]any)
		if n, _ := props["node.name"].(string); n != "" && n == name {
			out = append(out, o["id"])
		}
	}
	return out
}

func dumpAny(d pw.Dump) []any {
	out := make([]any, len(d))
	for i, o := range d {
		out[i] = o
	}
	return out
}
