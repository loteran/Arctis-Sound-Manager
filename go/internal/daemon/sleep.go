package daemon

import (
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"sync"
	"time"

	"github.com/godbus/dbus/v5"
	"github.com/loteran/arctis-sound-manager/go/internal/device"
	"github.com/loteran/arctis-sound-manager/go/internal/hidraw"
)

const (
	usbResetMinInterval = 60 * time.Second // _USB_RESET_MIN_INTERVAL_S
	usbResetSettle      = 2 * time.Second  // _USB_RESET_SETTLE_S
	resumeProbeTimeout  = 3 * time.Second  // _RESUME_STATUS_PROBE_TIMEOUT_S
	resumeConfigureWait = 12 * time.Second // _RESUME_CONFIGURE_WAIT_TIMEOUT_S
	wakeSettle          = 3 * time.Second  // DbusAwake._WAKE_SETTLE_S
	wakeRecheck         = 5 * time.Second  // DbusAwake._WAKE_RECHECK_S
)

// sleepState is the suspend bookkeeping of CoreEngine (#238).
type sleepState struct {
	mu             sync.Mutex
	sleeping       bool
	wake           chan struct{}
	resetAttempted bool
	lastReset      time.Time
	// keepAudio: the next detach is a suspend, not a disconnect.
	keepAudio bool
	// configured is closed once the next serve() finished Finish().
	configured chan struct{}
}

func resumeResetStatePath() string {
	home, _ := os.UserHomeDir()
	return filepath.Join(home, ".config", "arctis_manager", "usb_resume_reset_state.json")
}

// PrepareForSleep is prepare_for_sleep: release the handle, keep the audio graph.
func (d *Daemon) PrepareForSleep() {
	d.sleep.mu.Lock()
	d.sleep.sleeping = true
	d.sleep.wake = make(chan struct{})
	d.sleep.resetAttempted = false
	d.sleep.keepAudio = true
	d.sleep.mu.Unlock()
	d.Log.Info("prepare_for_sleep: releasing USB handle before system suspend")
	d.mu.Lock()
	e := d.engine
	d.mu.Unlock()
	if e != nil {
		e.Close()
	}
}

// ResumeFromSleep is resume_from_sleep plus DbusAwake's routing reconcile.
func (d *Daemon) ResumeFromSleep() {
	d.Log.Info("resume_from_sleep: re-acquiring device (was: init_device on the old handle, #238)")
	d.sleep.mu.Lock()
	d.sleep.sleeping = false
	configured := make(chan struct{})
	d.sleep.configured = configured
	if d.sleep.wake != nil {
		close(d.sleep.wake)
		d.sleep.wake = nil
	}
	d.sleep.mu.Unlock()

	if d.ReconcileRouting != nil {
		go func() {
			for _, delay := range []time.Duration{wakeSettle, wakeRecheck} {
				time.Sleep(delay)
				d.ReconcileRouting()
			}
		}()
	}
	go func() {
		select {
		case <-configured:
		case <-time.After(resumeConfigureWait):
		}
		e := d.Engine()
		if e == nil {
			return
		}
		probeOK := d.probeAwake(e)
		if !(e.Profile.ResetOnResume || !probeOK) {
			return
		}
		d.sleep.mu.Lock()
		if d.sleep.resetAttempted {
			d.sleep.mu.Unlock()
			return
		}
		if since := time.Since(d.sleep.lastReset); !d.sleep.lastReset.IsZero() && since < usbResetMinInterval {
			d.sleep.mu.Unlock()
			d.Log.Info(fmt.Sprintf("resume_from_sleep: skipping reset (last one %.0fs ago, minimum %.0fs)",
				since.Seconds(), usbResetMinInterval.Seconds()))
			return
		}
		d.sleep.resetAttempted = true
		d.sleep.lastReset = time.Now()
		d.sleep.mu.Unlock()
		reason := "status probe timeout"
		if e.Profile.ResetOnResume {
			reason = "reset_on_resume"
		}
		d.escalateUSBReset(e, reason)
	}()
}

// probeAwake is _probe_device_awake.
func (d *Daemon) probeAwake(e *device.Engine) bool {
	st := e.Profile.Status
	if st == nil || st.Request > 0xFF {
		return true
	}
	started := time.Now()
	if e.ProbeStatus(resumeProbeTimeout) {
		d.Log.Info(fmt.Sprintf("resume_from_sleep: status probe OK in %.2fs", time.Since(started).Seconds()))
		return true
	}
	d.Log.Warn(fmt.Sprintf("resume_from_sleep: no status reply within %.1fs — device is not answering",
		resumeProbeTimeout.Seconds()))
	return false
}

// escalateUSBReset is _escalate_to_usb_reset: the serve loop sees the handle
// go stale and reattaches (configure_virtual_sinks).
func (d *Daemon) escalateUSBReset(e *device.Engine, reason string) {
	d.Log.Info(fmt.Sprintf("usb_reenumerate: resetting %04x:%04x at /sys/bus/usb/devices/%s (reason=%s)",
		e.Profile.VendorID, e.ProductID, e.USBPath, reason))
	err := hidraw.ResetUSB(e.USBPath)
	if err != nil {
		d.Log.Warn(fmt.Sprintf("usb_reenumerate: reset failed: %v — not escalating", err))
	}
	recordResetAttempt(reason, err == nil)
	if err != nil {
		return
	}
	d.sleep.mu.Lock()
	d.sleep.keepAudio = true
	d.sleep.mu.Unlock()
	e.Close()
	time.Sleep(usbResetSettle)
}

// recordResetAttempt is _record_usb_reset_attempt.
func recordResetAttempt(reason string, success bool) {
	path := resumeResetStatePath()
	state := map[string]any{}
	if b, err := os.ReadFile(path); err == nil {
		_ = json.Unmarshal(b, &state)
	}
	attempts := 0
	if f, ok := state["attempts"].(float64); ok {
		attempts = int(f)
	}
	state["last_attempt_epoch"] = float64(time.Now().UnixNano()) / 1e9
	state["last_reason"] = reason
	state["last_success"] = success
	state["attempts"] = attempts + 1
	b, _ := json.Marshal(state)
	_ = os.MkdirAll(filepath.Dir(path), 0o755)
	_ = os.WriteFile(path, b, 0o644)
}

// WatchSleep subscribes to logind's PrepareForSleep (DbusAwake).
func (d *Daemon) WatchSleep(stop <-chan struct{}) {
	conn, err := dbus.ConnectSystemBus()
	if err != nil {
		d.Log.Error(fmt.Sprintf("Failed to connect to org.freedesktop.login1 : /org/freedesktop/login1. Unexpected error: %v", err))
		return
	}
	if err := conn.AddMatchSignal(dbus.WithMatchInterface("org.freedesktop.login1.Manager"),
		dbus.WithMatchMember("PrepareForSleep"), dbus.WithMatchObjectPath("/org/freedesktop/login1")); err != nil {
		d.Log.Error(fmt.Sprintf("Failed to connect to org.freedesktop.login1 : /org/freedesktop/login1. DBus error: %v", err))
		conn.Close()
		return
	}
	ch := make(chan *dbus.Signal, 8)
	conn.Signal(ch)
	go func() {
		defer conn.Close()
		for {
			select {
			case <-stop:
				return
			case s := <-ch:
				if s == nil || len(s.Body) != 1 {
					continue
				}
				if going, ok := s.Body[0].(bool); ok {
					if going {
						d.PrepareForSleep()
					} else {
						d.ResumeFromSleep()
					}
				}
			}
		}
	}()
}
