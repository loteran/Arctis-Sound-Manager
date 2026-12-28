// Package daemon keeps a headset attached: init on connect, status poll,
// settings replay when the headset comes back on, reattach when the dongle
// re-enumerates. It is the Go counterpart of core.py's device lifecycle.
package daemon

import (
	"encoding/json"
	"errors"
	"fmt"
	"io/fs"
	"log/slog"
	"sync"
	"syscall"
	"time"

	"github.com/loteran/arctis-sound-manager/go/internal/device"
	"github.com/loteran/arctis-sound-manager/go/internal/general"
	"github.com/loteran/arctis-sound-manager/go/internal/hidraw"
	"github.com/loteran/arctis-sound-manager/go/internal/profile"
)

const (
	pollPeriod            = 2 * time.Second
	attachRetry           = 2 * time.Second
	configureRetry        = 5 * time.Second
	radioReconnectRetries = 10
	// statusPollLogEvery: a failing status poll is logged once, then every
	// 30 polls (about a minute).
	statusPollLogEvery = 30
	// wedgedPolls unanswered status requests in a row mean the headset hangs.
	wedgedPolls = 5
)

// Audio is the PipeWire half of CoreEngine (internal/core).
type Audio interface {
	// Configure runs once the headset is attached, before init_sleep.
	Configure(e *device.Engine) bool
	// Finish runs after init_device: OLED, redirect, ready.
	Finish(e *device.Engine)
	// StopOLED gives the screen back; runs before the handle is released.
	StopOLED()
	// Teardown runs when the headset goes away.
	Teardown()
	// NoDevice runs on every scan that found no headset (generic mode).
	NoDevice() bool
	// OnStatusKey is on_device_status_changed(key, value).
	OnStatusKey(e *device.Engine, key string, value any)
}

type Daemon struct {
	// Audio is nil in device-only / read-only runs.
	Audio    Audio
	Profiles []*profile.Profile
	Log      *slog.Logger
	// ReadOnly: never send device_init or a replay (status queries only).
	// Used while the Python daemon still owns the headset.
	ReadOnly bool
	// General is general_settings.yaml.
	General *general.Settings
	// OnGeneralChange runs after SetSetting changed a general setting, for
	// the parts (PipeWire, OLED) that act on it.
	OnGeneralChange func(name string, value any)
	// ListOptions answers GetListOptions for the PipeWire lists
	// (pulse_audio_devices, external_audio_devices, pulse_audio_sources).
	ListOptions func(name string) []any
	// PhysicalOut is the headset's own sink (device_state.get_physical_out_game).
	PhysicalOut func() string

	// ShowSplash draws the OLED splash; false without a screen.
	ShowSplash func() bool

	// ReconcileRouting is reconcile_audio_routing_for_power_state (post-wake).
	ReconcileRouting func()

	sleep      sleepState
	attachErr  string // the attach error last logged
	mu         sync.Mutex
	engine     *device.Engine
	ready      bool
	wasOnline  bool
	replaying  bool
	statusJSON string
	listeners  []func(string)
}

// OnStatusJSON registers a callback for every change of GetStatus' payload.
func (d *Daemon) OnStatusJSON(fn func(string)) {
	d.mu.Lock()
	d.listeners = append(d.listeners, fn)
	d.mu.Unlock()
}

// Reattach drops the current headset; Run attaches again (preferred_device).
func (d *Daemon) Reattach() {
	d.mu.Lock()
	e := d.engine
	d.mu.Unlock()
	if e != nil {
		if d.Audio != nil && !d.ReadOnly {
			d.Audio.StopOLED()
		}
		e.Close()
	}
}

// Engine is the attached headset, or nil.
func (d *Daemon) Engine() *device.Engine {
	d.mu.Lock()
	defer d.mu.Unlock()
	return d.engine
}

func (d *Daemon) Ready() bool {
	d.mu.Lock()
	defer d.mu.Unlock()
	return d.ready
}

// Run attaches, serves and reattaches until stop closes.
func (d *Daemon) Run(stop <-chan struct{}) {
	for {
		select {
		case <-stop:
			d.detach(true)
			return
		default:
		}
		d.sleep.mu.Lock()
		wake := d.sleep.wake
		sleeping := d.sleep.sleeping
		d.sleep.mu.Unlock()
		if sleeping && wake != nil {
			select {
			case <-stop:
				d.detach(true)
				return
			case <-wake:
			}
		}
		preferred, _ := d.General.Get("preferred_device").(string)
		e, err := device.Attach(d.Profiles, preferred, d.Log)
		d.noteAttach(err)
		if err != nil {
			if d.Audio != nil && !d.ReadOnly {
				d.Audio.NoDevice()
			}
			d.publish()
			sleep(stop, attachRetry)
			continue
		}
		d.serve(e, stop)
	}
}

// noteAttach logs why a headset that is plugged in could not be opened: once
// per reason, not on every retry.
func (d *Daemon) noteAttach(err error) {
	msg := ""
	if err != nil && !errors.Is(err, device.ErrNoHeadset) {
		msg = err.Error()
	}
	if msg != "" && msg != d.attachErr {
		hint := ""
		if errors.Is(err, fs.ErrPermission) {
			hint = " — the udev rules do not give access to it. Run: sudo asm-cli udev write-rules --force --reload"
		}
		d.Log.Warn("Could not open the headset, retrying: " + msg + hint)
	}
	d.attachErr = msg
}

const (
	replaySettle      = 1500 * time.Millisecond
	replayMinInterval = 5 * time.Second
)

func (d *Daemon) serve(e *device.Engine, stop <-chan struct{}) {
	d.mu.Lock()
	d.engine, d.ready, d.wasOnline, d.replaying = e, false, false, false
	d.mu.Unlock()
	d.sleep.mu.Lock()
	if !d.sleep.sleeping {
		d.sleep.keepAudio = false // meant for an earlier handle
	}
	d.sleep.mu.Unlock()
	e.OnStatusChange(func(map[string]any) { d.onStatus() })
	audio := d.Audio
	if d.ReadOnly {
		audio = nil
	}
	if audio != nil {
		e.OnStatusKey(func(k string, v any) { audio.OnStatusKey(e, k, v) })
	}

	// The readback replies arrive on the read loop, so it runs before init.
	gone := make(chan error, 1)
	go func() { gone <- e.ReadLoop(stop) }()

	wedged := false
	configured := audio == nil || audio.Configure(e)
	lastConfigure := time.Now()
	if !d.ReadOnly {
		if ms := e.Profile.InitSleepMs; ms > 0 {
			d.Log.Info(fmt.Sprintf("configure_virtual_sinks: waiting %.1fs for the transmitter "+
				"to finish booting before init_device (init_sleep_length_ms)", float64(ms)/1000))
			time.Sleep(time.Duration(ms) * time.Millisecond)
		}
		wedged = e.Init()
	}
	if audio != nil {
		audio.Finish(e)
	}
	d.sleep.mu.Lock()
	if c := d.sleep.configured; c != nil {
		close(c)
		d.sleep.configured = nil
	}
	d.sleep.mu.Unlock()
	d.mu.Lock()
	d.ready = true
	d.mu.Unlock()

	if wedged {
		go d.recoverWedged(e, "init_device transport failures")
	}

	polls := pollStreak{log: d.Log}
	if err := e.RequestStatus(); !errors.Is(err, hidraw.ErrGone) {
		polls.note(err)
		if err == nil && !wedged {
			d.rearmWedgedReset()
		}
	}
	// _status_poll_loop: wake every 2 s, ask for the status when the
	// profile's interval has passed (0: never), keep the on-device EQ in
	// step with the EQ mode.
	tick := time.NewTicker(pollPeriod)
	defer tick.Stop()
	var lastRequest time.Time
	interval := time.Duration(e.Profile.StatusPollInterval * float64(time.Second))
	for {
		select {
		case <-stop:
			d.detach(true)
			return
		case err := <-gone:
			if errors.Is(err, hidraw.ErrGone) {
				d.Log.Info("device gone, reattaching")
			} else if err != nil {
				d.Log.Warn("read loop ended", "err", err)
			}
			d.detach(false)
			return
		case <-tick.C:
			if e.PollPaused() {
				// a probe is running
			} else if interval > 0 && time.Since(lastRequest) >= interval {
				lastRequest = time.Now()
				err := e.RequestStatus()
				if errors.Is(err, hidraw.ErrGone) {
					d.detach(false)
					return
				}
				if polls.note(err) && !d.ReadOnly {
					go d.recoverWedged(e, "status requests time out")
				}
			}
			if !d.ReadOnly {
				e.ReconcileEq()
			}
			// The sound card can show up in PipeWire well after the HID
			// device (login, resume): build the channels once it does.
			if !configured && time.Since(lastConfigure) >= configureRetry {
				if configured = audio.Configure(e); configured {
					audio.Finish(e)
				}
				lastConfigure = time.Now()
			}
		}
	}
}

// pollStreak is _note_status_poll_error / _note_status_poll_ok.
type pollStreak struct {
	log      *slog.Logger
	fails    int
	timeouts int
}

// note records one status request; true once the headset has left enough of
// them in a row unanswered to be taken for wedged.
func (s *pollStreak) note(err error) bool {
	if err == nil {
		if s.fails > 0 {
			s.log.Info(fmt.Sprintf("Status poll recovered after %d failed attempts", s.fails))
		}
		s.fails, s.timeouts = 0, 0
		return false
	}
	s.fails++
	timeout := errors.Is(err, syscall.ETIMEDOUT)
	if timeout {
		s.timeouts++
	} else {
		s.timeouts = 0
	}
	if s.fails == 1 || s.fails%statusPollLogEvery == 0 {
		hint := ""
		if timeout {
			hint = " — the device is not answering status requests, so no battery or mode will be shown"
		}
		s.log.Warn(fmt.Sprintf("Status poll USB error (x%d): %v%s", s.fails, err, hint))
	}
	return s.timeouts == wedgedPolls
}

// detach drops the headset. shutdown: it is still there (daemon stopping),
// so the profile's shutdown_commands go out first.
func (d *Daemon) detach(shutdown bool) {
	d.mu.Lock()
	e := d.engine
	d.engine, d.ready = nil, false
	d.mu.Unlock()
	if e != nil {
		if shutdown && !d.ReadOnly {
			if d.Audio != nil {
				d.Audio.StopOLED()
			}
			e.SendShutdownCommands()
		}
		e.Close()
		d.sleep.mu.Lock()
		keep := d.sleep.keepAudio
		d.sleep.keepAudio = false
		d.sleep.mu.Unlock()
		if d.Audio != nil && !d.ReadOnly && !keep {
			d.Audio.Teardown()
		}
	}
	d.publish()
}

// onStatus runs on every status change: detects the headset coming back on
// (radio link, dongle still plugged) and replays the settings it forgot.
func (d *Daemon) onStatus() {
	d.mu.Lock()
	e := d.engine
	d.mu.Unlock()
	if e == nil {
		return
	}
	online := e.Online()
	d.mu.Lock()
	cameBack := online && !d.wasOnline && d.ready
	d.wasOnline = online
	d.mu.Unlock()
	if cameBack && !d.ReadOnly {
		d.scheduleReplay(e)
	}
	d.publish()
}

// scheduleReplay is _schedule_settings_replay: debounced, after a settle time.
func (d *Daemon) scheduleReplay(e *device.Engine) {
	if since := time.Since(e.LastPush()); since < replayMinInterval {
		d.Log.Debug("Headset back online — settings were pushed recently, not replaying", "ago", since)
		return
	}
	d.mu.Lock()
	if d.replaying {
		d.mu.Unlock()
		return
	}
	d.replaying = true
	d.mu.Unlock()
	time.AfterFunc(replaySettle, func() {
		defer func() {
			d.mu.Lock()
			d.replaying = false
			d.mu.Unlock()
		}()
		d.waitRadio(e)
		e.Replay()
	})
}

// waitRadio is _wait_for_device_ready_after_radio_reconnect.
func (d *Daemon) waitRadio(e *device.Engine) {
	ms := e.Profile.RadioReconnectProbeDelay
	if ms <= 0 {
		return
	}
	delay := time.Duration(ms) * time.Millisecond
	for i := 1; i <= radioReconnectRetries; i++ {
		time.Sleep(delay)
		if e.ProbeStatus(delay) {
			d.Log.Info("radio-reconnect: device answered", "attempt", i)
			return
		}
	}
	d.Log.Warn("radio-reconnect: device did not answer — replaying settings anyway")
}

// publish recomputes GetStatus' payload and notifies listeners if it changed.
func (d *Daemon) publish() {
	payload := d.StatusJSON()
	d.mu.Lock()
	if payload == d.statusJSON {
		d.mu.Unlock()
		return
	}
	d.statusJSON = payload
	ls := append([]func(string){}, d.listeners...)
	d.mu.Unlock()
	for _, fn := range ls {
		fn(payload)
	}
}

// StatusJSON builds GetStatus' payload exactly like dbus_service.py.
func (d *Daemon) StatusJSON() string {
	d.mu.Lock()
	e, ready := d.engine, d.ready
	d.mu.Unlock()
	if e == nil {
		return "{}"
	}
	p := e.Profile
	sentinel := `{"headset": {"headset_power_status": {"value": "online", "type": "label"}}}`
	onlineVar := ""
	var onlineVal any = "online"
	if p.Online != nil {
		onlineVar, onlineVal = p.Online.Variable, p.Online.Value
	}
	if p.Status == nil {
		if !ready {
			return "{}"
		}
		return sentinel
	}
	parsed := e.Status()
	if len(parsed) == 0 {
		if ready && onlineVar == "" {
			return sentinel
		}
		return "{}"
	}

	type entry struct {
		Value any    `json:"value"`
		Type  string `json:"type"`
	}
	result := &profile.OrderedMap{M: map[string]any{}}
	for _, cat := range p.Status.RepresentationOrder {
		c := &profile.OrderedMap{M: map[string]any{}}
		for _, name := range p.Status.Representation[cat] {
			v, ok := parsed[name]
			if !ok {
				continue
			}
			typ := p.StatusParse[name].Type
			if _, isStr := v.(string); isStr {
				typ = "label"
			}
			if v == nil && name == onlineVar && ready {
				v, typ = onlineVal, "label"
			}
			c.Set(name, entry{Value: v, Type: typ})
		}
		if len(c.Keys) > 0 {
			result.Set(cat, c)
		}
	}
	if len(result.Keys) == 0 && ready && onlineVar == "" {
		return sentinel
	}
	out, _ := json.Marshal(result)
	return string(out)
}

func sleep(stop <-chan struct{}, d time.Duration) {
	select {
	case <-stop:
	case <-time.After(d):
	}
}
