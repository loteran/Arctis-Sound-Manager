package health

import (
	"fmt"
	"log/slog"
	"sync"

	"github.com/loteran/arctis-sound-manager/go/internal/pyfmt"
	"github.com/loteran/arctis-sound-manager/go/internal/svc"
)

// FCProbeIntervalS: how often the tick probes the filter-chain unit while
// healthy (every tick once something looks wrong).
const FCProbeIntervalS = 30.0

// RestartAudioService is HealthMixin._restart_audio_service bound to a
// service controller: only filter-chain (forced past the #233 coalescing)
// and wireplumber; anything else is refused with an error.
func RestartAudioService(c *svc.Controller) func(string) (bool, error) {
	return func(what string) (bool, error) {
		switch what {
		case StepFilterChain:
			return c.Restart(svc.Opts{Force: true}, what), nil
		case StepWireplumber:
			return c.Restart(svc.Opts{}, what), nil
		}
		return false, fmt.Errorf("refusing to restart %s", pyfmt.ReprString(what))
	}
}

// Snapshot is what audio_health_json reads off the engine besides the
// AudioHealth itself.
type Snapshot struct {
	// DeviceAbsent: device_config is None and usb_device is None.
	DeviceAbsent bool
	// IsOnline is is_device_online(); an error counts as offline. Only
	// called when !DeviceAbsent; nil counts as offline.
	IsOnline func() (bool, error)
	// FilterChainState is _filter_chain_state ("ok", "down", "unknown";
	// "" means "unknown"). Ticker.FilterChainState supplies it.
	FilterChainState string
	// Transport is usb_transport_active; anything but libusb/hidraw is null.
	Transport string
	// SettingsFindings are the settings_sanity messages.
	SettingsFindings []string
}

// HealthJSON is audio_health_json(): the D-Bus GetHealth / HealthChanged
// payload, byte-identical to Python's json.dumps.
func HealthJSON(h *AudioHealth, s Snapshot) string {
	headset := "absent"
	if !s.DeviceAbsent {
		headset = "offline"
		if s.IsOnline != nil {
			func() {
				defer func() { _ = recover() }()
				if on, err := s.IsOnline(); err == nil && on {
					headset = "online"
				}
			}()
		}
	}
	var transport any
	if s.Transport == "libusb" || s.Transport == "hidraw" {
		transport = s.Transport
	}
	fc := s.FilterChainState
	if fc == "" {
		fc = "unknown"
	}
	findings := s.SettingsFindings
	if findings == nil {
		findings = []string{}
	}
	var last any
	if lr := h.LastRepairJSON(); lr != nil {
		last = lr
	}
	h.mu.Lock()
	state, fails := h.state(), h.consecutiveFailures
	h.mu.Unlock()
	return pyfmt.Dumps(pyfmt.Obj{
		{Key: "pipewire", Value: state},
		{Key: "filter_chain", Value: fc},
		{Key: "transport", Value: transport},
		{Key: "headset", Value: headset},
		{Key: "consecutive_failures", Value: fails},
		{Key: "last_repair", Value: last},
		{Key: "settings_findings", Value: findings},
	})
}

// Ticker is HealthMixin._audio_health_tick plus the engine attributes it
// keeps (_fc_probe_at, _filter_chain_state).
type Ticker struct {
	Health *AudioHealth
	// PulseTimeouts is audio_actions.get_queue().stats()[0] (orchestrator).
	PulseTimeouts func() int
	// AutoRepair is general_settings.auto_repair_audio (nil = true).
	AutoRepair func() bool
	// IsActive is service_control.is_active (svc.Controller.IsActive).
	IsActive func(service string) bool
	// Clock is time.monotonic (nil = Monotonic).
	Clock func() float64
	Log   *slog.Logger

	mu        sync.Mutex
	fcProbeAt float64
	fcState   string
}

// FilterChainState is _filter_chain_state ("unknown" until first probed).
func (t *Ticker) FilterChainState() string {
	t.mu.Lock()
	defer t.mu.Unlock()
	if t.fcState == "" {
		return "unknown"
	}
	return t.fcState
}

// Tick feeds one watchdog tick (pw-dump readable or not), runs any repair
// step AudioHealth asks for (blocking) and re-probes filter-chain when due.
// Never panics out (Python: never crash the watchdog).
func (t *Ticker) Tick(pwOK bool) {
	log := t.Log
	if log == nil {
		log = slog.Default()
	}
	defer func() {
		if r := recover(); r != nil {
			log.Warn(fmt.Sprintf("audio health tick failed: %v", r))
		}
	}()
	h := t.Health
	if t.PulseTimeouts != nil {
		h.RecordPulseTimeouts(t.PulseTimeouts())
	}
	auto := true
	if t.AutoRepair != nil {
		auto = t.AutoRepair()
	}
	if step := h.RecordPwDump(pwOK, auto); step != "" {
		h.RunStep(step, true)
	}
	clock := t.Clock
	if clock == nil {
		clock = Monotonic
	}
	now := clock()
	t.mu.Lock()
	due := !pwOK || now-t.fcProbeAt >= FCProbeIntervalS || t.fcState == "" || t.fcState == "unknown"
	if due {
		t.fcProbeAt = now
	}
	t.mu.Unlock()
	if !due || t.IsActive == nil {
		return
	}
	state := "down"
	if t.IsActive("filter-chain") {
		state = "ok"
	}
	t.mu.Lock()
	t.fcState = state
	t.mu.Unlock()
}
