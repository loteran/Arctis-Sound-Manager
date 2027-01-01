package videorouter

import (
	"strings"

	"github.com/loteran/arctis-sound-manager/go/internal/pw"
	"github.com/loteran/arctis-sound-manager/go/internal/pwconf"
)

// ProcessTick is _process_tick: one routing reconciliation pass. An error is
// an exception the Python main loop logs as "Error: ..." before sleeping 1 s.
func (r *Router) ProcessTick() error {
	r.init()
	t := r.Tools

	sinks, err := t.PulseSinks()
	if err != nil {
		return err
	}
	power := r.headsetPower()
	if power != PowerUnknown {
		fixed, err := r.ensureCardProfile(sinks)
		if err != nil {
			return err
		}
		if fixed {
			if sinks, err = t.PulseSinks(); err != nil {
				return err
			}
		}
	}

	info, err := t.PulseServerInfo()
	if err != nil {
		return err
	}
	defaultSinkName := ""
	if info.DefaultSinkName != nil {
		defaultSinkName = *info.DefaultSinkName
	}
	var defaultSink *pw.Sink
	for i := range sinks {
		if sinks[i].Name == defaultSinkName {
			defaultSink = &sinks[i]
			break
		}
	}
	arctisIsDefault := strings.Contains(defaultSinkName, "Arctis_") || strings.Contains(defaultSinkName, "SteelSeries_Arctis")

	present := map[string]bool{}
	sinkMap := map[string]int64{}
	sinkIdxToName := map[int64]string{}
	for _, s := range sinks {
		present[s.Name] = true
		sinkMap[s.Name] = s.Index
		sinkIdxToName[s.Index] = s.Name
	}

	live := map[string]bool{}
	if power == PowerOff {
		if live, err = LiveChannelSinks(r.channelOutputsFile(), present); err != nil {
			return err
		}
	}
	if power == PowerOff && len(live) == 0 {
		return r.headsetOffAllDead(defaultSink, defaultSinkName, sinkIdxToName, sinkMap)
	}

	overrides, err := r.loadOverrides()
	if err != nil {
		return err
	}
	overrides, pruned := PruneDeadOverrides(overrides, present)
	if len(pruned) > 0 {
		r.Log.Warningf("Pruned %d routing override(s) pointing at filter-chain nodes that "+
			"are not in the graph and are not ASM's: %s. Devices are never "+
			"pruned — only a chain that is gone.", len(pruned), strings.Join(pruned, ", "))
		if err := r.saveOverrides(overrides); err != nil {
			return err
		}
	}
	inputs, err := t.PulseSinkInputs()
	if err != nil {
		return err
	}
	ptEnabled := t.LoadOutputPassthrough()
	ptDevice := ""
	if ptEnabled {
		ptDevice = t.PassthroughSinkName(sinks)
	}

	// _reachable: would a stream on name be audible right now.
	reachable := func(name any) (bool, error) {
		if power != PowerOff {
			return true, nil
		}
		s, ok := name.(string)
		if !ok {
			return false, errType // `in` / _is_physical_arctis on a non-str
		}
		if live[s] {
			return true, nil
		}
		return !(exactVirtual(s) || IsPhysicalArctis(s)), nil
	}

	if power == PowerOff && defaultSink != nil {
		if ok, err := reachable(defaultSinkName); err != nil {
			return err
		} else if ok {
			for _, si := range inputs {
				current := sinkIdxToName[si.Sink]
				if si.Props["application.name"] == "" || current == "" {
					continue
				}
				if live[current] {
					continue
				}
				if ok, _ := reachable(current); ok {
					continue
				}
				if si.Sink != defaultSink.Index {
					r.Log.Infof("Headset off: '%s' -> %s (its channel leads nowhere)",
						si.Props["application.name"], defaultSinkName)
					if err := t.MoveSinkInput(si.Index, defaultSink.Index); err != nil {
						return err
					}
				}
			}
		}
	}

	if err := r.pulsePass(inputs, sinks, sinkMap, sinkIdxToName, overrides, ptEnabled, ptDevice, arctisIsDefault, reachable); err != nil {
		return err
	}

	now := t.Clock.Monotonic()
	if now-r.lastNativeCheck < NativeInterval {
		t.Clock.Sleep(0)
		return nil
	}
	r.lastNativeCheck = now
	if err := r.nativePass(now, sinks, sinkMap, overrides, ptEnabled, ptDevice, arctisIsDefault, reachable); err != nil {
		return err
	}
	return r.routeCaptureStreams(power, overrides)
}

func exactVirtual(s string) bool {
	for _, v := range ArctisVirtualSinks {
		if s == v {
			return true
		}
	}
	return false
}

// headsetOffAllDead is the branch for a powered-down headset with no channel
// that has an output of its own: park streams on the default sink, forget
// the placement tracking.
func (r *Router) headsetOffAllDead(defaultSink *pw.Sink, defaultSinkName string,
	idxToName map[int64]string, nameToIdx map[string]int64) error {
	defaultIsArctis := containsAny(defaultSinkName, ArctisVirtualSinks) || IsPhysicalArctis(defaultSinkName)
	if defaultSink != nil && !defaultIsArctis {
		inputs, err := r.Tools.PulseSinkInputs()
		if err != nil {
			return err
		}
		for _, si := range inputs {
			app := si.Props["application.name"]
			if app == "" {
				continue
			}
			if ExplicitPinTarget(strMap(si.Props), nameToIdx) != "" {
				continue
			}
			onArctis := containsAny(idxToName[si.Sink], ArctisVirtualSinks)
			if onArctis && si.Sink != defaultSink.Index {
				r.Log.Infof("Headset off: déplacement '%s' -> %s", app, defaultSinkName)
				if err := r.Tools.MoveSinkInput(si.Index, defaultSink.Index); err != nil {
					return err
				}
			}
		}
	}
	r.clearTracking()
	return nil
}

func displacedByUs(current string) bool {
	return containsAny(current, ArctisVirtualSinks) || strings.HasPrefix(current, "effect_input.")
}

// pulsePass is the "PulseAudio streams" block of _process_tick.
func (r *Router) pulsePass(inputs []pw.SinkInput, sinks []pw.Sink, sinkMap map[string]int64,
	sinkIdxToName map[int64]string, overrides *pwconf.Object, ptEnabled bool, ptDevice string,
	arctisIsDefault bool, reachable func(any) (bool, error)) error {
	t := r.Tools
	paNow := t.Clock.Monotonic()
	for _, si := range inputs {
		app := si.Props["application.name"]
		if app == "" {
			continue
		}
		key := pw.AppOverrideKey(app, si.Props["application.process.binary"])
		props := strMap(si.Props)

		if pinned := ExplicitPinTarget(props, sinkMap); pinned != "" {
			pinnedIndex := sinkMap[pinned]
			if si.Sink != pinnedIndex && displacedByUs(sinkIdxToName[si.Sink]) {
				r.Log.Infof("Pinned stream: '%s' back -> %s", app, pinned)
				if err := t.MoveSinkInput(si.Index, pinnedIndex); err != nil {
					return err
				}
			}
			continue
		}

		seenOn := sinkIdxToName[si.Sink]
		previousChannel, hasPrevious := r.lastChannel[key]
		if channelSinkValues[seenOn] {
			r.lastChannel[key] = seenOn
		}

		placed, isPlaced := r.paPlaced[key]
		if isPlaced && si.Sink != placed {
			currentName := ""
			for _, s := range sinks {
				if s.Index == si.Sink {
					currentName = s.Name
					break
				}
			}
			if currentName != "" {
				saveName, saveable := OverrideTarget(currentName)
				_, placedSinkThere := sinkIdxToName[placed]
				switch {
				case !saveable:
					r.paPlaced[key] = si.Sink
				case !placedSinkThere:
					delete(r.paPlaced, key)
					delete(r.pendingMoves, key)
				case hasPrevious && saveName == previousChannel && !IsAsmChannel(sinkIdxToName[placed]):
					r.paPlaced[key] = si.Sink
					delete(r.pendingMoves, key)
				default:
					ok, err := r.confirmManualMove(key, app, saveName, overrides, paNow)
					if err != nil {
						return err
					}
					if ok {
						r.paPlaced[key] = si.Sink
					}
				}
			} else {
				r.paPlaced[key] = si.Sink
			}
		} else if isPlaced {
			delete(r.pendingMoves, key)
		}

		if _, p := r.pendingMoves[key]; p {
			continue
		}

		wanted, err := resolvePin(lookupOverride(overrides, key, app), sinks)
		if err != nil {
			return err
		}
		var current any
		if seenOn != "" {
			current = seenOn
		}
		wanted = r.passthroughTarget(key, wanted, current, ptEnabled, ptDevice, false)

		if wanted == nil && arctisIsDefault {
			auto := r.AutoRoute(app, props)
			adopted := false
			if auto == "" {
				currentName := sinkIdxToName[si.Sink]
				if currentName != "" && !IsAsmChannel(currentName) {
					remembered, has := r.lastChannel[key]
					_, rememberedThere := sinkMap[remembered]
					_, mediaThere := sinkMap["Arctis_Media"]
					switch {
					case has && !rememberedThere:
						auto = ""
					case has:
						auto = remembered
					case mediaThere:
						auto = "Arctis_Media"
					}
					if auto != "" {
						adopted = true
						r.Log.Infof("Adopt: '%s' was on '%s' while Arctis is default — moving to %s",
							app, currentName, auto)
					}
				}
			}
			if auto != "" && adopted {
				wanted = auto
			} else if auto != "" {
				r.Log.Infof("Auto-route: '%s' -> %s", app, auto)
				overrides.Set(key, auto)
				if err := r.saveOverrides(overrides); err != nil {
					return err
				}
				wanted = auto
			}
		}

		if wanted == nil {
			r.paPlaced[key] = si.Sink
			continue
		}
		ok, err := reachable(wanted)
		if err != nil {
			return err
		}
		if !ok {
			r.paPlaced[key] = si.Sink
			continue
		}
		if unhashable(wanted) {
			return errType // sink_map.get(<list>)
		}
		ws, _ := wanted.(string)
		wantedIndex, found := sinkMap[ws]
		if found && isStr(wanted) && si.Sink != wantedIndex {
			r.Log.Infof("Override: moving '%s' -> %s", app, ws)
			if err := t.MoveSinkInput(si.Index, wantedIndex); err != nil {
				return err
			}
			r.paPlaced[key] = wantedIndex
		} else {
			r.paPlaced[key] = si.Sink
		}
	}
	return nil
}

// nativeAppKey is app_override_key(app, props.get("application.process.binary", "")).
func nativeAppKey(app string, binary any) string {
	if binary == nil || !truthy(binary) {
		return pw.AppOverrideKey(app, "")
	}
	return pw.AppOverrideKey(app, pyStr(binary))
}

// nativePass is the "Native PipeWire streams" block of _process_tick.
func (r *Router) nativePass(now float64, sinks []pw.Sink, sinkMap map[string]int64,
	overrides *pwconf.Object, ptEnabled bool, ptDevice string, arctisIsDefault bool,
	reachable func(any) (bool, error)) error {
	streams := r.Tools.GetNativeStreams(nil)
	liveIDs := map[int64]bool{}
	for _, s := range streams {
		liveIDs[s.ID] = true
	}
	for id := range r.nativeTargeted {
		if !liveIDs[id] {
			delete(r.nativeTargeted, id)
		}
	}
	for _, s := range streams {
		app := s.AppName
		props := s.Props
		if props == nil {
			props = map[string]any{}
		}
		binary, has := props["application.process.binary"]
		if !has {
			binary = ""
		}
		key := nativeAppKey(app, binary)

		if DontReconnect(props) {
			continue
		}
		if pinned := ExplicitPinTarget(props, sinkMap); pinned != "" {
			currentName := ""
			if s.SinkName != nil {
				currentName = *s.SinkName
			}
			if currentName != pinned && displacedByUs(currentName) {
				r.Log.Infof("Pinned native stream: '%s' back -> %s", app, pinned)
				r.moveNativeStream(s.ID, pinned)
			}
			continue
		}

		if placed, ok := r.nativePlaced[key]; ok {
			if s.SinkName != nil && *s.SinkName != "" && !eqAny(placed, *s.SinkName) {
				current := *s.SinkName
				saveName, saveable := OverrideTarget(current)
				if !saveable {
					r.nativePlaced[key] = current
				} else {
					if unhashable(placed) {
						return errType // `placed not in sink_map`
					}
					ps, isS := placed.(string)
					_, inMap := sinkMap[ps]
					if !isS || !inMap {
						delete(r.nativePlaced, key)
						delete(r.pendingMoves, key)
					} else {
						ok, err := r.confirmManualMove(key, app, saveName, overrides, now)
						if err != nil {
							return err
						}
						if ok {
							r.nativePlaced[key] = current
						}
					}
				}
			} else {
				delete(r.pendingMoves, key)
			}
		}

		if _, p := r.pendingMoves[key]; p {
			continue
		}

		wanted, err := resolvePin(lookupOverride(overrides, key, app), sinks)
		if err != nil {
			return err
		}
		targeted, hasTargeted := r.nativeTargeted[s.ID]
		hinted := eqStr(props["target.object"], pw.OutputEQSink) || eqStr(props["node.target"], pw.OutputEQSink) ||
			(hasTargeted && targeted == pw.OutputEQSink)
		var current any
		if s.SinkName != nil {
			current = *s.SinkName
		}
		wanted = r.passthroughTarget(key, wanted, current, ptEnabled, ptDevice, hinted)

		if app != "" && wanted == nil && arctisIsDefault {
			auto := r.AutoRoute(app, props)
			if auto == "" {
				cur := ""
				if s.SinkName != nil {
					cur = *s.SinkName
				}
				if cur != "" && !IsAsmChannel(cur) {
					auto = "Arctis_Media"
					r.Log.Infof("Adopt (native): '%s' was on '%s' while Arctis is default — moving to %s",
						app, cur, auto)
				}
			}
			if auto != "" {
				r.Log.Infof("Auto-route (native): '%s' -> %s", app, auto)
				overrides.Set(key, auto)
				if err := r.saveOverrides(overrides); err != nil {
					return err
				}
				wanted = auto
			}
		}

		if wanted == nil {
			continue
		}
		ok, err := reachable(wanted)
		if err != nil {
			return err
		}
		if !ok {
			r.nativePlaced[key] = current
			continue
		}
		switch {
		case s.SinkName == nil && hasTargeted && eqAny(wanted, targeted):
			r.nativePlaced[key] = wanted
		case s.SinkName == nil || !eqAny(wanted, *s.SinkName):
			r.Log.Infof("Override native: moving '%s' -> %s", app, pyStr(wanted))
			if r.moveNativeStream(s.ID, wanted) {
				r.nativeTargeted[s.ID] = wanted.(string)
			}
			r.nativePlaced[key] = wanted
		default:
			r.nativePlaced[key] = *s.SinkName
		}
	}
	return nil
}

// eqAny is Python's == between a tracked value and a sink name.
func eqAny(v any, s string) bool { return eqStr(v, s) }

// captureTargetSource is _capture_target_source; nil to leave the stream.
func captureTargetSource(props map[string]any, sources []pw.Sink, overrides *pwconf.Object) (*pw.Sink, error) {
	app, _ := props["application.name"].(string)
	binary, _ := props["application.process.binary"].(string)
	key := pw.AppOverrideKey(app, binary)
	channelSink := lookupOverride(overrides, key, app)
	if channelSink == nil {
		if !IsGameRecorder(props) {
			return nil, nil
		}
		channelSink = ChannelSinks["game"]
	}
	cs, ok := channelSink.(string)
	if !ok {
		return nil, errType // channel_sink + ".monitor"
	}
	wanted := cs + monitorSuffix
	for i := range sources {
		if sources[i].Name == wanted {
			return &sources[i], nil
		}
	}
	return nil, nil
}

// routeCaptureStreams is _route_capture_streams: recorders reading a monitor
// go to the monitor of their channel. Never a microphone feed.
func (r *Router) routeCaptureStreams(power HeadsetPower, overrides *pwconf.Object) error {
	if power == PowerOff {
		return nil
	}
	sources, err := r.Tools.PulseSources()
	if err != nil {
		r.Log.Debugf("Capture pass skipped: %s", err)
		return nil
	}
	outputs, err := r.sourceOutputs()
	if err != nil {
		r.Log.Debugf("Capture pass skipped: %s", err)
		return nil
	}
	srcName := map[int64]string{}
	for _, s := range sources {
		srcName[s.Index] = s.Name
	}
	for _, so := range outputs {
		props := strMap(so.Props)
		app := so.Props["application.name"]
		if app == "" {
			continue
		}
		if pw.IsAsmInternalStream(so.Props["node.name"]) {
			continue
		}
		current := srcName[so.Source]
		if !IsMonitorSource(current) {
			continue
		}
		target, err := captureTargetSource(props, sources, overrides)
		if err != nil {
			return err
		}
		if target == nil || so.Source == target.Index {
			continue
		}
		was := current
		if was == "" {
			was = "?"
		}
		r.Log.Infof("Capture: '%s' -> %s (was %s)", app, target.Name, was)
		if _, err := r.pactl("move-source-output", itoa(so.Index), itoa(target.Index)); err != nil {
			r.Log.Warningf("Could not move capture stream '%s': %s", app, err)
		}
	}
	return nil
}
