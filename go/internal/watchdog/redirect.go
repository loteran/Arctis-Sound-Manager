package watchdog

import (
	"errors"
	"fmt"
	"strings"

	"github.com/loteran/arctis-sound-manager/go/internal/pw"
)

// OfflineRedirectDelayS is _OFFLINE_REDIRECT_DELAY_S (#349).
const OfflineRedirectDelayS = 5.0

// offlineRedirectTimeoutS is the audio-action timeout of the offline redirect.
const offlineRedirectTimeoutS = 90.0

// steelSeriesVendor is constants.STEELSERIES_VENDOR_ID.
const steelSeriesVendor = 0x1038

// RedirectChannels is _REDIRECT_CHANNELS: redirect_audio_on_connect_channel's
// value -> the sink it targets (Media, Game, Chat).
var RedirectChannels = []string{"Arctis_Media", "Arctis_Game", "Arctis_Chat"}

// ArctisOwnedSinkNames is _ARCTIS_OWNED_SINK_NAMES (exact names, #269).
var ArctisOwnedSinkNames = []string{
	"Arctis_Game", "Arctis_Chat", "Arctis_Media", "Arctis_Aux",
	"effect_input.sonar-game-eq",
	"effect_input.sonar-chat-eq",
	"effect_input.sonar-media-eq",
	"effect_input.sonar-output-eq",
	"effect_input.virtual-surround-7.1-hesuvi",
	"effect_input.virtual-surround-7.1-hesuvi-media",
}

func arctisOwned(name string) bool {
	for _, n := range ArctisOwnedSinkNames {
		if n == name {
			return true
		}
	}
	return false
}

// DisconnectRedirectedTo is self._disconnect_redirected_to ("" = None).
func (w *Watchdog) DisconnectRedirectedTo() string {
	w.mu.Lock()
	defer w.mu.Unlock()
	return w.disconnectRedirectedTo
}

func (w *Watchdog) setRedirectedTo(s string) {
	w.mu.Lock()
	w.disconnectRedirectedTo = s
	w.mu.Unlock()
}

// redirectChannelTarget is `_REDIRECT_CHANNELS[channel_index]` with the
// IndexError/TypeError fallback to Media; v is the raw setting value.
func redirectChannelTarget(v any) string {
	if !pyTruthy(v) {
		v = int64(0)
	}
	var idx int64
	switch x := v.(type) {
	case bool:
		if x {
			idx = 1
		}
	case int:
		idx = int64(x)
	case int64:
		idx = x
	default: // float, str, … → TypeError
		return RedirectChannels[0]
	}
	n := int64(len(RedirectChannels))
	if idx < 0 {
		idx += n
	}
	if idx < 0 || idx >= n {
		return RedirectChannels[0]
	}
	return RedirectChannels[idx]
}

// RedirectToMediaSink is redirect_to_media_sink.
func (w *Watchdog) RedirectToMediaSink() {
	if !pyTruthy(w.E.Setting("redirect_audio_on_connect")) || !w.E.IsDeviceOnline() {
		return
	}
	w.P.RedirectAudio(redirectChannelTarget(w.E.Setting("redirect_audio_on_connect_channel")))
}

// ScheduleOfflineRedirect is _schedule_offline_redirect: after
// OfflineRedirectDelayS, re-check and redirect as one audio-action job.
func (w *Watchdog) ScheduleOfflineRedirect() {
	w.mu.Lock()
	defer w.mu.Unlock()
	if w.offlineTimer != nil {
		return
	}
	w.offlineTimer = w.C.AfterFunc(OfflineRedirectDelayS, w.fireOfflineRedirect)
}

func (w *Watchdog) fireOfflineRedirect() {
	w.mu.Lock()
	w.offlineTimer = nil
	w.mu.Unlock()
	if w.E.Stopping() {
		return
	}
	err := w.E.RunAudioAction(func() error {
		if w.E.IsDeviceOnline() {
			return nil
		}
		return w.RedirectAudioOnDisconnect()
	}, offlineRedirectTimeoutS)
	if errors.Is(err, ErrAudioActionTimeout) {
		w.log().Warn("offline redirect skipped: the audio server did not answer in time")
	} else if err != nil {
		w.log().Error("offline redirect failed", "err", err)
	}
}

// CancelOfflineRedirect is _cancel_offline_redirect.
func (w *Watchdog) CancelOfflineRedirect() {
	w.mu.Lock()
	t := w.offlineTimer
	w.offlineTimer = nil
	w.mu.Unlock()
	if t != nil {
		t.Stop()
	}
}

// settingString is a string setting's value ("" for None/missing).
func settingString(v any) string {
	if s, ok := v.(string); ok {
		return s
	}
	if v == nil {
		return ""
	}
	return fmt.Sprint(v)
}

// isSteelSeriesALSA is `name.startswith('alsa_output') and
// int(proplist.get('device.vendor.id', '0') or '0', 16) == STEELSERIES`;
// the error is the uncaught ValueError.
func isSteelSeriesALSA(s *pw.Sink) (bool, error) {
	if !strings.HasPrefix(s.Name, "alsa_output") {
		return false, nil
	}
	raw := s.Props["device.vendor.id"]
	if raw == "" {
		raw = "0"
	}
	n, ok := pyParseInt(raw, 16)
	if !ok {
		return false, fmt.Errorf("invalid literal for int() with base 16: %q", raw)
	}
	return n == steelSeriesVendor, nil
}

// RedirectAudioOnDisconnect is redirect_audio_on_disconnect. A non-nil
// error is an exception Python would let propagate (an unparsable
// device.vendor.id / device.priority).
func (w *Watchdog) RedirectAudioOnDisconnect() error {
	if !pyTruthy(w.E.Setting("redirect_audio_on_disconnect")) {
		return nil
	}
	dev := w.E.Setting("redirect_audio_on_disconnect_device")
	device := settingString(dev)
	if !pyTruthy(dev) {
		fb, err := w.FallbackDisconnectSink()
		if err != nil {
			return err
		}
		if fb == "" {
			w.log().Warn("redirect on disconnect is enabled but no device is configured, and no other output is available — audio stays where it is. Pick a device in Settings.")
			return nil
		}
		device = fb
		w.log().Info("redirect on disconnect is enabled with no device configured — falling back. Pick one in Settings to choose.",
			"device", device)
	}

	cur := w.P.GetDefaultDevice()
	if cur == nil {
		w.P.RedirectAudio(device)
		w.setRedirectedTo(device)
		return nil
	}
	steel, err := isSteelSeriesALSA(cur)
	if err != nil {
		return err
	}
	if steel || arctisOwned(cur.Name) {
		w.P.RedirectAudio(device)
		w.setRedirectedTo(device)
	}
	return nil
}

// FollowDisconnectTarget is follow_disconnect_target.
func (w *Watchdog) FollowDisconnectTarget() error {
	if on, _ := w.E.Setting("redirect_audio_on_disconnect").(bool); !on {
		return nil // `is not True`
	}
	if w.E.DeviceGeneric() || w.E.IsDeviceOnline() {
		return nil
	}
	previous := w.DisconnectRedirectedTo()
	cur := w.P.GetDefaultDevice()
	if previous != "" && cur != nil && (previous == cur.Name || previous == cur.Props["node.nick"]) {
		dev := w.E.Setting("redirect_audio_on_disconnect_device")
		target := settingString(dev)
		if !pyTruthy(dev) {
			fb, err := w.FallbackDisconnectSink()
			if err != nil {
				return err
			}
			target = fb
		}
		if target != "" && target != previous {
			w.log().Info("Disconnect device changed while the headset is away — moving the sound", "target", target)
			w.P.RedirectAudio(target)
			w.setRedirectedTo(target)
		}
		return nil
	}
	return w.RedirectAudioOnDisconnect()
}

// FallbackDisconnectSink is _fallback_disconnect_sink: the highest
// (device.priority, name) sink that is neither ASM's nor the headset's; ""
// when there is none. The error is the uncaught int(device.priority).
func (w *Watchdog) FallbackDisconnectSink() (string, error) {
	sinks := w.P.SinkListWrapper()
	best, bestPrio, found := "", int64(0), false
	for _, s := range sinks {
		name := s.Name
		if name == "" || arctisOwned(name) {
			continue
		}
		vraw := s.Props["device.vendor.id"]
		if vraw == "" {
			vraw = "0"
		}
		vendor, ok := pyParseInt(vraw, 16)
		if !ok {
			vendor = 0
		}
		if strings.HasPrefix(name, "alsa_output") && vendor == steelSeriesVendor {
			continue
		}
		var prio int64
		if p, has := s.Props["device.priority"]; has && p != "" {
			n, ok := pyParseInt(p, 10)
			if !ok {
				return "", fmt.Errorf("invalid literal for int() with base 10: %q", p)
			}
			prio = n
		}
		if !found || prio > bestPrio || prio == bestPrio && name > best {
			best, bestPrio, found = name, prio, true
		}
	}
	return best, nil
}

// ReconcileAudioRoutingForPowerState is reconcile_audio_routing_for_power_state (#128).
func (w *Watchdog) ReconcileAudioRoutingForPowerState() error {
	if !w.E.HaveDevice() {
		return nil
	}
	if w.E.IsDeviceOnline() {
		w.RedirectToMediaSink()
		return nil
	}
	return w.RedirectAudioOnDisconnect()
}

// WakeFromIdleCut is _wake_from_idle_cut (#445): the headset came back on,
// undo an idle cut now.
func (w *Watchdog) WakeFromIdleCut() {
	w.mu.Lock()
	t := w.idle
	w.mu.Unlock()
	if t == nil {
		return
	}
	now := w.C.Now()
	w.mu.Lock()
	woke := t.Wake(now)
	w.mu.Unlock()
	if !woke {
		return
	}
	if w.IdleOffMinutes() <= 0 {
		return
	}
	chans := w.S.SpatialChannels()
	_, err := w.S.EnsureSpatialEQLinks(chans, nil, nil)
	if err == nil {
		_, err = w.S.EnsurePhysicalOutputLinks(nil, nil)
	}
	if err != nil {
		w.log().Warn("idle_detect: restore on power-on failed", "err", err)
		return
	}
	w.log().Info("idle_detect: RESTORE — headset came back on, relinked the physical output (#180, #445)")
}
