// Package core is the CoreEngine orchestration of core.py and
// core_loopbacks.py: device configuration, the loopback rebuild with its
// output hush, volume restore, stream snapshots, the mix and mic switches,
// sleep/resume and teardown. The decisions themselves live in the ported
// packages (loopback, pw, pwconf, sonarrt, watchdog, ...); this package
// sequences them the way CoreEngine does.
package core

import (
	"encoding/json"
	"fmt"
	"log/slog"
	"os"
	"os/exec"
	"path/filepath"
	"sort"
	"strings"
	"sync"
	"time"

	"github.com/loteran/arctis-sound-manager/go/internal/pw"
)

// RebuildHush is LoopbacksMixin._REBUILD_HUSH_S.
const RebuildHush = 3 * time.Second

// HushStateFile is _hush_state_file(): $XDG_STATE_HOME/arctis_manager/hush.json.
func HushStateFile() string {
	base := os.Getenv("XDG_STATE_HOME")
	if base == "" {
		home, _ := os.UserHomeDir()
		base = filepath.Join(home, ".local", "state")
	}
	return filepath.Join(base, "arctis_manager", "hush.json")
}

// Hush mutes the physical outputs while the chain is rebuilt (the
// _hush_* methods of LoopbacksMixin).
type Hush struct {
	Run       pw.Runner
	Log       *slog.Logger
	StateFile string
	// ChannelOutputs is sonar_to_pipewire._load_channel_outputs().
	ChannelOutputs func() map[string]any
	// LookPath is shutil.which.
	LookPath func(string) (string, error)
	// AfterFunc schedules the unhush (loop.call_later); nil = run it now
	// (Python's "no event loop" branch).
	AfterFunc func(time.Duration, func()) *time.Timer

	mu             sync.Mutex
	hushed         map[string]bool
	timer          *time.Timer
	warned         bool
	shutdownHushed bool
}

// NewHush returns a Hush on the real system.
func NewHush(run pw.Runner, log *slog.Logger) *Hush {
	return &Hush{Run: run, Log: log, StateFile: HushStateFile(), LookPath: exec.LookPath,
		AfterFunc: time.AfterFunc, hushed: map[string]bool{}}
}

func (h *Hush) tools(needSysrun bool) (pactl, sysrun string, ok bool) {
	p, err := h.LookPath("pactl")
	sOK := true
	if needSysrun {
		var err2 error
		sysrun, err2 = h.LookPath("systemd-run")
		sOK = err2 == nil
	}
	if err == nil && sOK {
		return p, sysrun, true
	}
	if !h.warned {
		h.warned = true
		extra := ""
		if needSysrun {
			extra = "/systemd-run"
		}
		h.Log.Warn(fmt.Sprintf("pactl%s not found — output hush while rebuilding disabled", extra))
	}
	return "", "", false
}

func (h *Hush) pactl(bin string, args ...string) (string, error) {
	r, err := h.Run.Run(pw.Cmd{Argv: append([]string{bin}, args...), Timeout: 2 * time.Second})
	return string(r.Stdout), err
}

func sortedKeys(m map[string]bool) []string {
	out := make([]string, 0, len(m))
	for k := range m {
		out = append(out, k)
	}
	sort.Strings(out)
	return out
}

// pyJSONList is json.dumps(sorted(devices)).
func pyJSONList(devs []string) string {
	parts := make([]string, len(devs))
	for i, d := range devs {
		b, _ := json.Marshal(d)
		parts[i] = pyEscape(string(b))
	}
	return "[" + strings.Join(parts, ", ") + "]"
}

// pyEscape turns Go's JSON string escapes into json.dumps' ensure_ascii ones.
func pyEscape(s string) string {
	var b strings.Builder
	for _, r := range s {
		switch {
		case r == '<' || r == '>' || r == '&':
			b.WriteRune(r)
		case r > 0x7e:
			if r > 0xffff {
				r -= 0x10000
				fmt.Fprintf(&b, "\\u%04x\\u%04x", 0xd800+(r>>10), 0xdc00+(r&0x3ff))
			} else {
				fmt.Fprintf(&b, "\\u%04x", r)
			}
		default:
			b.WriteRune(r)
		}
	}
	return strings.NewReplacer(`<`, "<", `>`, ">", `&`, "&").Replace(b.String())
}

func (h *Hush) writeState(devs map[string]bool) {
	if len(devs) == 0 {
		if err := os.Remove(h.StateFile); err != nil && !os.IsNotExist(err) {
			h.Log.Debug(fmt.Sprintf("hush state file update failed: %v", err))
		}
		return
	}
	if err := os.MkdirAll(filepath.Dir(h.StateFile), 0o755); err == nil {
		err = os.WriteFile(h.StateFile, []byte(pyJSONList(sortedKeys(devs))), 0o644)
		if err != nil {
			h.Log.Debug(fmt.Sprintf("hush state file update failed: %v", err))
		}
	}
}

func (h *Hush) schedule() {
	if h.timer != nil {
		h.timer.Stop()
	}
	if h.AfterFunc == nil {
		h.timer = nil
		h.unhushLocked()
		return
	}
	h.timer = h.AfterFunc(RebuildHush, h.Unhush)
}

// Recover is _recover_hushed_outputs (daemon start).
func (h *Hush) Recover() {
	h.mu.Lock()
	defer h.mu.Unlock()
	raw, err := os.ReadFile(h.StateFile)
	if os.IsNotExist(err) {
		return
	}
	var devices []any
	if err == nil {
		if json.Unmarshal(raw, &devices) != nil {
			devices = nil
		}
	}
	bin, _, ok := h.tools(false)
	if !ok {
		return
	}
	pending := map[string]bool{}
	var done []string
	for _, d := range devices {
		dev, isStr := d.(string)
		if !isStr || dev == "" {
			continue
		}
		_, err1 := h.pactl(bin, "set-sink-mute", dev, "0")
		state, err2 := h.pactl(bin, "get-sink-mute", dev)
		if err1 != nil || err2 != nil || strings.Contains(state, "yes") || !strings.Contains(state, "no") {
			pending[dev] = true
			h.Log.Warn(fmt.Sprintf("could not unmute %s left muted by a previous run; will retry", dev))
			continue
		}
		done = append(done, dev)
	}
	if len(done) > 0 {
		h.Log.Info("recovered outputs left muted by a previous run: " + strings.Join(done, ", "))
	}
	if len(pending) > 0 {
		for d := range pending {
			h.hushed[d] = true
		}
		h.writeState(h.hushed)
		h.schedule()
		return
	}
	h.writeState(h.hushed)
}

// WhileRebuilding is _hush_outputs_while_rebuilding(devices).
func (h *Hush) WhileRebuilding(devices []string) {
	h.mu.Lock()
	defer h.mu.Unlock()
	h.whileRebuildingLocked(devices)
}

func (h *Hush) whileRebuildingLocked(devices []string) {
	set := map[string]bool{}
	for _, d := range devices {
		set[d] = true
	}
	if h.ChannelOutputs != nil {
		for _, v := range h.ChannelOutputs() {
			if s, ok := v.(string); ok && s != "" {
				set[s] = true
			}
		}
	}
	delete(set, "")
	if len(set) == 0 {
		return
	}
	bin, _, ok := h.tools(false)
	if !ok {
		return
	}
	newly := map[string]bool{}
	for _, dev := range sortedKeys(set) {
		if h.hushed[dev] {
			continue
		}
		muted, err := h.pactl(bin, "get-sink-mute", dev)
		if err != nil || strings.Contains(muted, "yes") {
			continue
		}
		rec := map[string]bool{dev: true}
		for k := range h.hushed {
			rec[k] = true
		}
		for k := range newly {
			rec[k] = true
		}
		h.writeState(rec)
		if _, err := h.pactl(bin, "set-sink-mute", dev, "1"); err != nil {
			continue
		}
		newly[dev] = true
	}
	for d := range newly {
		h.hushed[d] = true
	}
	if len(newly) > 0 {
		h.writeState(h.hushed)
	}
	if len(h.hushed) == 0 {
		return
	}
	h.schedule()
}

// Unhush is _unhush_outputs (the timer callback).
func (h *Hush) Unhush() {
	h.mu.Lock()
	defer h.mu.Unlock()
	h.unhushLocked()
}

func (h *Hush) unhushLocked() {
	h.timer = nil
	hushed := h.hushed
	h.hushed = map[string]bool{}
	failed := map[string]bool{}
	var bin string
	ok := false
	if len(hushed) > 0 {
		bin, _, ok = h.tools(false)
	}
	for _, dev := range sortedKeys(hushed) {
		if !ok {
			failed[dev] = true
			h.Log.Warn(fmt.Sprintf("could not unmute %s after the rebuild", dev))
			continue
		}
		if _, err := h.pactl(bin, "set-sink-mute", dev, "0"); err != nil {
			failed[dev] = true
			h.Log.Warn(fmt.Sprintf("could not unmute %s after the rebuild", dev))
		}
	}
	h.writeState(failed)
	if len(hushed) > 0 {
		h.Log.Info("chain rebuilt — outputs unmuted: " + strings.Join(sortedKeys(hushed), ", "))
	}
}

// shQuote is shlex.quote.
func shQuote(s string) string {
	if s == "" {
		return "''"
	}
	safe := true
	for _, r := range s {
		if !(r >= 'a' && r <= 'z' || r >= 'A' && r <= 'Z' || r >= '0' && r <= '9' || strings.ContainsRune("@%+=:,./-_", r)) {
			safe = false
			break
		}
	}
	if safe {
		return s
	}
	return "'" + strings.ReplaceAll(s, "'", `'"'"'`) + "'"
}

// ForShutdown is _hush_outputs_for_shutdown(game, chat): mute now and hand
// the unmute to a transient systemd user timer.
func (h *Hush) ForShutdown(physicalGame, physicalChat string) {
	h.mu.Lock()
	defer h.mu.Unlock()
	if h.shutdownHushed {
		return
	}
	h.shutdownHushed = true
	if h.timer != nil {
		h.timer.Stop()
		h.timer = nil
	}
	if _, _, ok := h.tools(true); !ok {
		return
	}
	saved := h.AfterFunc
	h.AfterFunc = func(time.Duration, func()) *time.Timer { return nil }
	h.whileRebuildingLocked([]string{physicalGame, physicalChat})
	h.AfterFunc = saved
	hushed := h.hushed
	h.hushed = map[string]bool{}
	h.timer = nil
	if len(hushed) == 0 {
		return
	}
	pactl, sysrun, ok := h.tools(true)
	if !ok {
		return
	}
	sh, err := exec.LookPath("sh")
	if err != nil {
		sh = "/bin/sh"
	}
	devs := sortedKeys(hushed)
	cmds := make([]string, len(devs))
	for i, d := range devs {
		cmds[i] = fmt.Sprintf("%s set-sink-mute %s 0", shQuote(pactl), shQuote(d))
	}
	mine := shQuote(pyJSONList(devs))
	sq := shQuote(h.StateFile)
	script := fmt.Sprintf(`%s; [ "$(cat %s 2>/dev/null)" = %s ] && rm -f %s; true`,
		strings.Join(cmds, "; "), sq, mine, sq)
	res, err := h.Run.Run(pw.Cmd{Argv: []string{sysrun, "--user", "--quiet", "--collect",
		"--timer-property=AccuracySec=100ms",
		fmt.Sprintf("--on-active=%g", RebuildHush.Seconds()), sh, "-c", script},
		Timeout: 2 * time.Second})
	if err == nil && res.Code == 0 {
		return
	}
	h.Log.Warn(fmt.Sprintf("could not schedule the unmute of %s; unmuting now", strings.Join(devs, ", ")))
	failed := map[string]bool{}
	for _, d := range devs {
		if _, err := h.pactl(pactl, "set-sink-mute", d, "0"); err != nil {
			failed[d] = true
		}
	}
	h.writeState(failed)
}
