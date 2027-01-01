// Package health is audio_health.py (the stalled-PipeWire state machine and
// its repair ladder), core_health.py (the GetHealth payload, the restart
// helper and the periodic tick) and core_status.py (the xrun watcher and the
// status-poll error notes).
//
// Clocks, the restart function, the pulse-queue counter, the service probe,
// the xrun sampler and the notifier are all injected.
package health

import (
	"fmt"
	"log/slog"
	"math"
	"sync"
	"time"

	"github.com/loteran/arctis-sound-manager/go/internal/pyfmt"
)

// Thresholds, verbatim from audio_health.py.
const (
	StallThreshold                  = 3
	StallThresholdAfterPulseTimeout = 2
	PulseTimeoutWindowS             = 60.0
	Step2AfterTicks                 = 2
	MaxAutoRepairsPerHour           = 2
	CooldownS                       = 600.0

	StepFilterChain = "filter-chain"
	StepWireplumber = "wireplumber"
)

var monoStart = time.Now()

// Monotonic is time.monotonic() (seconds; only differences matter).
func Monotonic() float64 { return time.Since(monoStart).Seconds() }

// WallClock is time.time().
func WallClock() float64 { return float64(time.Now().UnixNano()) / 1e9 }

// LastRepair is AudioHealth.last_repair.
type LastRepair struct {
	At   string
	What string
	OK   bool
	Auto bool
}

// Obj is the dict last_repair_json returns, keys in Python's order.
func (r LastRepair) Obj() pyfmt.Obj {
	return pyfmt.Obj{{Key: "at", Value: r.At}, {Key: "what", Value: r.What}, {Key: "ok", Value: r.OK}, {Key: "auto", Value: r.Auto}}
}

// AudioHealth is audio_health.AudioHealth. Construct with NewAudioHealth.
type AudioHealth struct {
	clock     func() float64
	wall      func() float64
	restartFn func(what string) (bool, error)
	log       *slog.Logger

	mu                  sync.Mutex
	consecutiveFailures int
	stalled             bool
	busy                bool
	step                int
	ticksSinceStep      int
	sequenceStarts      []float64
	cooldownUntil       float64
	lastPulseTimeouts   int
	lastPulseTimeoutAt  *float64
	lastRepair          *LastRepair
}

// NewAudioHealth: clock is time.monotonic (nil = Monotonic), wall is
// time.time (nil = WallClock), restartFn may be nil (every step fails).
// An error from restartFn is Python's exception: logged, step not ok.
func NewAudioHealth(clock, wall func() float64, restartFn func(string) (bool, error), log *slog.Logger) *AudioHealth {
	if clock == nil {
		clock = Monotonic
	}
	if wall == nil {
		wall = WallClock
	}
	if log == nil {
		log = slog.Default()
	}
	return &AudioHealth{clock: clock, wall: wall, restartFn: restartFn, log: log}
}

// State is the state property: "repairing", "stalled" or "ok".
func (h *AudioHealth) State() string {
	h.mu.Lock()
	defer h.mu.Unlock()
	return h.state()
}

func (h *AudioHealth) state() string {
	if h.busy || (h.step == 1 && h.consecutiveFailures > 0) {
		return "repairing"
	}
	if h.stalled {
		return "stalled"
	}
	return "ok"
}

// ConsecutiveFailures is the consecutive_failures attribute.
func (h *AudioHealth) ConsecutiveFailures() int {
	h.mu.Lock()
	defer h.mu.Unlock()
	return h.consecutiveFailures
}

// LastRepairJSON is last_repair_json(): nil for None.
func (h *AudioHealth) LastRepairJSON() pyfmt.Obj {
	h.mu.Lock()
	defer h.mu.Unlock()
	if h.lastRepair == nil {
		return nil
	}
	return h.lastRepair.Obj()
}

// RecordPulseTimeouts is record_pulse_timeouts(total) at the clock's now.
func (h *AudioHealth) RecordPulseTimeouts(total int) { h.RecordPulseTimeoutsAt(total, h.clock()) }

// RecordPulseTimeoutsAt is record_pulse_timeouts(total, now).
func (h *AudioHealth) RecordPulseTimeoutsAt(total int, now float64) {
	h.mu.Lock()
	defer h.mu.Unlock()
	if total > h.lastPulseTimeouts {
		at := now
		h.lastPulseTimeoutAt = &at
		h.log.Warn(fmt.Sprintf("audio health: pulse queue timed out (%d total)", total))
	}
	h.lastPulseTimeouts = total
}

// RecordPwDump is record_pw_dump(ok, auto_repair=autoRepair) at the clock's
// now. Returns the repair step to run (via RunStep), or "".
func (h *AudioHealth) RecordPwDump(ok, autoRepair bool) string {
	return h.RecordPwDumpAt(ok, h.clock(), autoRepair)
}

// RecordPwDumpAt is record_pw_dump(ok, now, auto_repair).
func (h *AudioHealth) RecordPwDumpAt(ok bool, now float64, autoRepair bool) string {
	h.mu.Lock()
	defer h.mu.Unlock()
	if ok {
		if h.stalled || h.step != 0 {
			h.log.Info("audio health: pw-dump readable again, PipeWire recovered")
			if h.step != 0 {
				h.cooldownUntil = math.Max(h.cooldownUntil, now+CooldownS)
			}
		}
		h.consecutiveFailures = 0
		h.stalled = false
		h.step = 0
		h.ticksSinceStep = 0
		return ""
	}
	h.consecutiveFailures++
	threshold := StallThreshold
	if h.lastPulseTimeoutAt != nil && now-*h.lastPulseTimeoutAt <= PulseTimeoutWindowS {
		threshold = StallThresholdAfterPulseTimeout
	}
	if h.consecutiveFailures < threshold {
		return ""
	}
	if !h.stalled {
		h.stalled = true
		h.log.Warn(fmt.Sprintf("audio health: PipeWire looks stalled (%d consecutive pw-dump failures)", h.consecutiveFailures))
	}
	if h.step != 0 {
		h.ticksSinceStep++
	}
	if !autoRepair {
		return ""
	}
	if h.step == 0 {
		if now < h.cooldownUntil {
			return ""
		}
		for len(h.sequenceStarts) > 0 && now-h.sequenceStarts[0] >= 3600.0 {
			h.sequenceStarts = h.sequenceStarts[1:]
		}
		if len(h.sequenceStarts) >= MaxAutoRepairsPerHour {
			h.log.Warn(fmt.Sprintf("audio health: stalled but %d automatic repairs already ran this hour — not repairing again", MaxAutoRepairsPerHour))
			return ""
		}
		h.sequenceStarts = append(h.sequenceStarts, now)
		h.step = 1
		h.ticksSinceStep = 0
		h.log.Warn("audio health: auto-repair step 1, restarting the filter-chain")
		return StepFilterChain
	}
	if h.step == 1 && h.ticksSinceStep >= Step2AfterTicks {
		h.step = 2
		h.cooldownUntil = now + CooldownS
		h.log.Warn("audio health: still stalled after the filter-chain restart, auto-repair step 2, restarting WirePlumber")
		return StepWireplumber
	}
	return ""
}

// RunStep is run_step(what, auto): blocking.
func (h *AudioHealth) RunStep(what string, auto bool) bool {
	h.mu.Lock()
	h.busy = true
	h.mu.Unlock()
	ok := false
	func() {
		defer func() {
			if r := recover(); r != nil {
				h.log.Error(fmt.Sprintf("audio health: restarting %s failed: %v", what, r))
				ok = false
			}
		}()
		if h.restartFn != nil {
			res, err := h.restartFn(what)
			if err != nil {
				h.log.Error(fmt.Sprintf("audio health: restarting %s failed: %v", what, err))
			} else {
				ok = res
			}
		}
	}()
	h.mu.Lock()
	h.busy = false
	h.lastRepair = &LastRepair{At: IsoUTC(h.wall()), What: what, OK: ok, Auto: auto}
	h.mu.Unlock()
	res, mode := "FAILED", "manual"
	if ok {
		res = "succeeded"
	}
	if auto {
		mode = "auto"
	}
	h.log.Info(fmt.Sprintf("audio health: %s restart %s (%s)", what, res, mode))
	return ok
}

// RepairStep is one entry of RepairResult.Steps.
type RepairStep struct {
	What string
	OK   bool
}

// RepairResult is repair_now()'s dict.
type RepairResult struct {
	OK    bool
	Steps []RepairStep
	Error *string
}

// Obj is the dict, keys in Python's order.
func (r RepairResult) Obj() pyfmt.Obj {
	steps := make([]any, len(r.Steps))
	for i, s := range r.Steps {
		steps[i] = pyfmt.Obj{{Key: "what", Value: s.What}, {Key: "ok", Value: s.OK}}
	}
	var e any
	if r.Error != nil {
		e = *r.Error
	}
	return pyfmt.Obj{{Key: "ok", Value: r.OK}, {Key: "steps", Value: steps}, {Key: "error", Value: e}}
}

// JSON is the RepairAudio D-Bus reply: json.dumps(repair_now()).
func (r RepairResult) JSON() string { return pyfmt.Dumps(r.Obj()) }

// RepairFailureJSON is RepairAudio's reply when repair_now itself raised:
// json.dumps({"ok": False, "steps": [], "error": repr(e)}). errRepr is the
// error's text in the caller's chosen form.
func RepairFailureJSON(errRepr string) string {
	return pyfmt.Dumps(pyfmt.Obj{{Key: "ok", Value: false}, {Key: "steps", Value: []any{}}, {Key: "error", Value: errRepr}})
}

// RepairNow is repair_now(): filter-chain then WirePlumber, ignoring the
// cooldown and the hourly limit.
func (h *AudioHealth) RepairNow() RepairResult {
	var steps []RepairStep
	var errMsg *string
	for _, what := range []string{StepFilterChain, StepWireplumber} {
		ok := h.RunStep(what, false)
		steps = append(steps, RepairStep{what, ok})
		if !ok {
			m := fmt.Sprintf("restart of %s failed", what)
			errMsg = &m
		}
	}
	h.mu.Lock()
	h.step = 0
	h.ticksSinceStep = 0
	h.mu.Unlock()
	return RepairResult{OK: errMsg == nil, Steps: steps, Error: errMsg}
}

// IsoUTC is datetime.fromtimestamp(ts, timezone.utc).isoformat().
func IsoUTC(ts float64) string {
	whole, frac := math.Modf(ts)
	us := math.RoundToEven(frac * 1e6)
	sec := int64(whole)
	if us >= 1e6 {
		sec++
		us -= 1e6
	} else if us < 0 {
		sec--
		us += 1e6
	}
	t := time.Unix(sec, int64(us)*1000).UTC()
	s := t.Format("2006-01-02T15:04:05")
	if us != 0 {
		s += fmt.Sprintf(".%06d", int64(us))
	}
	return s + "+00:00"
}
