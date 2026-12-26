package health

import (
	"context"
	"fmt"
	"log/slog"
	"time"
)

// Xrun self-diagnostics (#183), verbatim from core_status.py.
const (
	XrunSamplePeriod  = 60 * time.Second
	XrunMinPerSample  = 3
	XrunConsecutive   = 3
	NotifyXrunTimeout = 5 * time.Second
)

// XrunNodeFragments are the node-name fragments get_xrun_counts filters on.
var XrunNodeFragments = []string{"virtual-surround-7.1-hesuvi", "sonar-"}

// NotifyXrunsArgv is the notify-send call _notify_xruns makes.
var NotifyXrunsArgv = []string{"notify-send", "-a", "Arctis Sound Manager",
	"Audio glitches detected",
	"The Spatial Audio processing is struggling to keep up, which " +
		"sounds like crackling. Settings → Audio stability (buffer " +
		"size) can fix it, at the cost of slightly more latency."}

// XrunWatch is the state of _xrun_watch_loop between samples.
type XrunWatch struct {
	previous map[string]int
	streak   int
	notified bool
}

// Notified reports whether the one notification of the session was sent.
func (w *XrunWatch) Notified() bool { return w.notified }

// Step is one loop iteration after the sleep. quantumSet is
// general_settings.pipewire_quantum being non-zero; sample is
// pw_utils.get_xrun_counts(XrunNodeFragments) (orchestrator, from
// go/internal/pw). Returns true when the caller must notify now (at most
// once per watch), with the delta that triggered it.
func (w *XrunWatch) Step(quantumSet bool, sample func() (map[string]int, error), log *slog.Logger) (bool, int) {
	if w.notified || quantumSet {
		return false, 0
	}
	current, err := sample()
	if err != nil {
		if log != nil {
			log.Debug(fmt.Sprintf("xrun sample failed: %v", err))
		}
		return false, 0
	}
	if len(current) == 0 {
		return false, 0
	}
	delta := 0
	for name, n := range current {
		prev, ok := w.previous[name]
		if !ok {
			prev = n
		}
		if d := n - prev; d > 0 {
			delta += d
		}
	}
	w.previous = current
	if delta >= XrunMinPerSample {
		w.streak++
	} else {
		w.streak = 0
	}
	if w.streak < XrunConsecutive {
		return false, delta
	}
	if log != nil {
		log.Warn(fmt.Sprintf("Audio glitches: %d xruns/min sustained over %d samples on the surround chain — suggesting stability mode (#183)", delta, XrunConsecutive))
	}
	w.notified = true
	return true, delta
}

// XrunLoop is _xrun_watch_loop's dependencies.
type XrunLoop struct {
	Period     time.Duration // 0 = XrunSamplePeriod
	Stopping   func() bool   // engine._stopping
	QuantumSet func() bool   // general_settings.pipewire_quantum != 0
	Sample     func() (map[string]int, error)
	Notify     func() // _notify_xruns; see NotifyXruns
	Log        *slog.Logger
}

// Run is _xrun_watch_loop: until ctx is done or Stopping() is true.
func (l XrunLoop) Run(ctx context.Context) {
	period := l.Period
	if period == 0 {
		period = XrunSamplePeriod
	}
	var w XrunWatch
	for l.Stopping == nil || !l.Stopping() {
		select {
		case <-ctx.Done():
			return
		case <-time.After(period):
		}
		q := l.QuantumSet != nil && l.QuantumSet()
		if fire, _ := w.Step(q, l.Sample, l.Log); fire && l.Notify != nil {
			l.Notify()
		}
	}
}

// NotifyXruns is _notify_xruns: run executes argv with a timeout; its
// failure is only logged at debug (notify-send is optional).
func NotifyXruns(run func(argv []string, timeout time.Duration) error, log *slog.Logger) {
	if err := run(NotifyXrunsArgv, NotifyXrunTimeout); err != nil && log != nil {
		log.Debug(fmt.Sprintf("notify-send unavailable: %v", err))
	}
}

// StatusPollLogEvery: a failing poll streak is logged at its start and every
// this many polls (~60 s at period 2 s).
const StatusPollLogEvery = 30

// StatusPollNotes is _note_status_poll_error / _note_status_poll_ok and the
// _status_poll_fail_streak they share.
type StatusPollNotes struct {
	streak int
}

// Streak is _status_poll_fail_streak.
func (n *StatusPollNotes) Streak() int { return n.streak }

// Error is _note_status_poll_error. errno < 0 means the exception had none;
// excRepr is the error as the log should show it (Python: repr(exc));
// driver names the kernel driver holding the command interface (nil when
// usb_device or device_config is None: "unknown"). Returns the warning line
// and whether it is logged this time.
func (n *StatusPollNotes) Error(errno int, excRepr string, driver func() string) (string, bool) {
	n.streak++
	if n.streak != 1 && n.streak%StatusPollLogEvery != 0 {
		return "", false
	}
	hint := ""
	switch errno {
	case 110:
		hint = " — the device is not answering status requests, so no battery or mode will be shown"
	case 16:
		d := "unknown"
		if driver != nil {
			d = driver()
		}
		hint = fmt.Sprintf(" — something else is holding the interface (driver=%s)", d)
	}
	return fmt.Sprintf("Status poll USB error (x%d): %s%s", n.streak, excRepr, hint), true
}

// OK is _note_status_poll_ok: the info line when a failing streak ends.
func (n *StatusPollNotes) OK() (string, bool) {
	if n.streak == 0 {
		return "", false
	}
	msg := fmt.Sprintf("Status poll recovered after %d failed attempts", n.streak)
	n.streak = 0
	return msg, true
}
