package sonarrt

import (
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"syscall"
	"time"
	"unicode/utf8"

	"github.com/loteran/arctis-sound-manager/go/internal/pw"
	"github.com/loteran/arctis-sound-manager/go/internal/pwconf"
	"github.com/loteran/arctis-sound-manager/go/internal/pyfmt"
	"github.com/loteran/arctis-sound-manager/go/internal/svc"
)

// ErrMarkerNotDict is the AttributeError maybe_recover_from_safe_mode raises
// when the marker holds valid JSON that is not an object.
var ErrMarkerNotDict = errors.New("safe-mode marker is not a JSON object")

// ResetFilterChainSafeMode is reset_filter_chain_safe_mode: clear the latch
// and remove the marker.
func (r *Runtime) ResetFilterChainSafeMode() {
	r.Env.SafeMode = false
	if err := os.Remove(r.Env.SafeModeMarker()); err != nil && !os.IsNotExist(err) {
		r.log().Warn("reset_filter_chain_safe_mode: could not remove marker", "err", err)
	}
}

// IsFilterChainSafeModeArmed is is_filter_chain_safe_mode_armed.
func (r *Runtime) IsFilterChainSafeModeArmed() bool { return exists(r.Env.SafeModeMarker()) }

// RestoreDisabledConfigs is _restore_disabled_configs: move the ASM confs
// safe mode set aside back into the active dir and drop the (empty) backup
// dir.
func (r *Runtime) RestoreDisabledConfigs() {
	dis := r.ConfDirDisabled()
	if !exists(dis) {
		return
	}
	if err := os.MkdirAll(r.Env.ConfDir(), 0o777); err != nil {
		r.log().Debug("safe mode: restore step failed", "err", err)
		return
	}
	for _, name := range ASMConfNames {
		src := filepath.Join(dis, name)
		if !exists(src) {
			continue
		}
		if err := os.Rename(src, filepath.Join(r.Env.ConfDir(), name)); err != nil {
			r.log().Warn("safe mode: could not restore", "name", name, "err", err)
		}
	}
	_ = syscall.Rmdir(dis) // only succeeds once empty
}

// ClearSafeModeAndRestore is clear_safe_mode_and_restore (the GUI's
// "Re-enable EQ"): restore, clear the latch, restart filter-chain.
func (r *Runtime) ClearSafeModeAndRestore() {
	r.RestoreDisabledConfigs()
	r.ResetFilterChainSafeMode()
	r.RestartFilterChain()
}

// MaybeRecoverFromSafeMode is maybe_recover_from_safe_mode: clear safe mode
// once when the ASM or PipeWire version differs from the one recorded in the
// marker. The error mirrors the AttributeError Python raises for a marker
// that is valid JSON but not an object (its caller logs it).
func (r *Runtime) MaybeRecoverFromSafeMode() (bool, error) {
	if !r.Env.SafeMode {
		return false, nil
	}
	stored := pwconf.NewObject()
	if s, err := readText(r.Env.SafeModeMarker()); err == nil && utf8.ValidString(s) {
		if v, err := pwconf.JSONLoads(s); err == nil {
			o, ok := v.(*pwconf.Object)
			if !ok {
				r.currentEnvVersions() // evaluated before the comparison raises
				return false, ErrMarkerNotDict
			}
			stored = o
		}
	}
	asm, pwv := r.currentEnvVersions()
	changed := false
	for _, kv := range [][2]string{{"asm_version", asm}, {"pipewire_version", pwv}} {
		v := stored.Get(kv[0], nil)
		if s, ok := v.(string); !ok || s != kv[1] {
			changed = true
			break
		}
	}
	if !changed {
		r.log().Info("safe mode armed, environment unchanged — staying in safe mode, not re-testing",
			"asm", asm, "pipewire", pwv)
		return false, nil
	}
	r.log().Warn("safe mode: environment changed since arming — auto-clearing to re-test the filter-chain",
		"asm", asm, "pipewire", pwv)
	r.RestoreDisabledConfigs()
	r.ResetFilterChainSafeMode()
	return true, nil
}

// CurrentEnvVersions is _current_env_versions: (asm_version,
// pipewire_version), "unknown" where they cannot be read. Runs
// `pw-cli --version` (2 s timeout).
func (r *Runtime) CurrentEnvVersions() (string, string) { return r.currentEnvVersions() }

func (r *Runtime) currentEnvVersions() (string, string) {
	asm := r.ASMVersion
	if asm == "" {
		asm = "unknown"
	}
	pwv := "unknown"
	res, err := r.Tools.Run.Run(pw.Cmd{Argv: []string{"pw-cli", "--version"}, Timeout: 2 * time.Second})
	if err == nil && utf8.Valid(res.Stdout) {
		for _, line := range pyfmt.Splitlines(string(res.Stdout)) {
			if strings.Contains(line, "libpipewire") {
				f := strings.FieldsFunc(line, pyfmt.IsSpace)
				pwv = f[len(f)-1]
				break
			}
		}
	}
	return asm, pwv
}

// isoformat is datetime.isoformat() of a naive local datetime.
func isoformat(t time.Time) string {
	s := t.Format("2006-01-02T15:04:05")
	if us := t.Nanosecond() / 1000; us != 0 {
		s += fmt.Sprintf(".%06d", us)
	}
	return s
}

// EnterFilterChainSafeMode is _enter_filter_chain_safe_mode: arm the latch,
// write the marker, move the ASM confs aside and restart filter-chain once.
// Idempotent and never recursive.
func (r *Runtime) EnterFilterChainSafeMode() {
	if r.Env.SafeMode {
		return
	}
	r.Env.SafeMode = true

	now := time.Now
	if r.Now != nil {
		now = r.Now
	}
	marker := r.Env.SafeModeMarker()
	ts := isoformat(now())
	asm, pwv := r.currentEnvVersions()
	body := pyfmt.Dumps(pyfmt.Obj{
		{Key: "timestamp", Value: ts},
		{Key: "reason", Value: "crash-loop detected after filter-chain restart"},
		{Key: "asm_version", Value: asm},
		{Key: "pipewire_version", Value: pwv},
	})
	err := os.MkdirAll(filepath.Dir(marker), 0o777)
	if err == nil {
		err = os.WriteFile(marker, []byte(body), 0o666)
	}
	if err != nil {
		r.log().Warn("safe_mode: could not write marker", "path", marker, "err", err)
	}

	dis := r.ConfDirDisabled()
	var moved []string
	if err := os.MkdirAll(dis, 0o777); err != nil {
		r.log().Warn("safe_mode: could not create backup dir", "dir", dis, "err", err)
	} else {
		for _, name := range ASMConfNames {
			src := filepath.Join(r.Env.ConfDir(), name)
			if !exists(src) {
				continue
			}
			if err := os.Rename(src, filepath.Join(dis, name)); err != nil {
				r.log().Warn("safe_mode: could not move", "name", name, "err", err)
				continue
			}
			moved = append(moved, name)
		}
	}
	r.log().Warn("filter-chain SAFE MODE: disabled ASM EQ configs because the filter-chain entered a "+
		"SEGV crash-loop after restart. Audio will be flat but stable.",
		"moved", len(moved), "dir", dis, "names", moved)
	r.Svc.Restart(svc.Opts{Timeout: restartTimeout}, FilterChain)
}

// PollFilterChainStable is _poll_filter_chain_stable: 3 checks, 1 s apart
// (sleep first); true as soon as one sees the service active.
func (r *Runtime) PollFilterChainStable() bool {
	for i := 0; i < pollChecks; i++ {
		r.clock().Sleep(pollIntervalS)
		if r.Svc.IsActive(FilterChain) {
			return true
		}
	}
	return false
}

// RestartFilterChain is _restart_filter_chain: restart (skipped in safe
// mode), then enter safe mode if it does not stay up.
func (r *Runtime) RestartFilterChain() {
	if r.Env.SafeMode {
		r.log().Warn("filter-chain restart skipped: safe mode active (EQ configs disabled after a prior crash-loop)")
		return
	}
	r.Svc.Restart(svc.Opts{Timeout: restartTimeout}, FilterChain)
	if !r.PollFilterChainStable() {
		r.log().Warn("filter-chain did not stay active after restart (crash-loop detected) — entering safe mode")
		r.EnterFilterChainSafeMode()
	}
}

// DinitCrashLoopSettled is _dinit_crash_loop_settled: sample is_active once
// per interval for window seconds; true when the last sample is inactive.
func (r *Runtime) DinitCrashLoopSettled(service string, windowS, intervalS float64) bool {
	samples := int(pyRoundHalfEven(windowS / intervalS))
	if samples < 1 {
		samples = 1
	}
	settled := false
	for i := 0; i < samples; i++ {
		r.clock().Sleep(intervalS)
		settled = !r.Svc.IsActive(service)
	}
	return settled
}

// EnsureFilterChainHealthy is ensure_filter_chain_healthy: detect a
// crash-looping filter-chain at boot/attach and arm safe mode. True when
// healthy (or nothing of ASM's is installed), false when safe mode was
// entered or already active.
func (r *Runtime) EnsureFilterChainHealthy() bool {
	if r.Env.SafeMode {
		return false
	}
	ours := false
	for _, name := range ASMConfNames {
		if exists(filepath.Join(r.Env.ConfDir(), name)) {
			ours = true
			break
		}
	}
	if !ours {
		return true
	}
	if !r.Svc.IsActive(FilterChain) {
		r.log().Warn("ensure_filter_chain_healthy: filter-chain is not active at boot/attach — starting it and checking for stability")
		r.Svc.Start(svc.Opts{}, FilterChain)
		if r.PollFilterChainStable() {
			return true
		}
		r.log().Warn("ensure_filter_chain_healthy: filter-chain did not stay active after start (crash-loop detected) — entering safe mode")
		r.EnterFilterChainSafeMode()
		return false
	}
	if n, ok := r.Svc.NRestarts(FilterChain); ok {
		if n >= 3 {
			r.log().Warn("ensure_filter_chain_healthy: crash-loop detected — entering safe mode", "NRestarts", n)
			r.EnterFilterChainSafeMode()
			return false
		}
	} else if r.Svc.Init() == svc.Dinit && r.DinitCrashLoopSettled(FilterChain, DinitWindowS, DinitIntervalS) {
		r.log().Warn("ensure_filter_chain_healthy: filter-chain settled into an inactive state (dinit restart-limit reached) — entering safe mode")
		r.EnterFilterChainSafeMode()
		return false
	}
	return true
}
