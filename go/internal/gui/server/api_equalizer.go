package server

// Equalizer page backend, part 1: paths, the EQ mode (Sonar / Custom) and
// its toggle worker (equalizer_page._ToggleWorker), the custom 10-band
// presets (eq_presets.json).

import (
	"encoding/json"
	"errors"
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
	"github.com/loteran/arctis-sound-manager/go/internal/pwconf"
	"github.com/loteran/arctis-sound-manager/go/internal/svc"
)

// ── paths ───────────────────────────────────────────────────────────────────

// eqHome is Path.home().
func eqHome() string {
	if h := os.Getenv("HOME"); h != "" {
		return h
	}
	h, _ := os.UserHomeDir()
	return h
}

// eqCfg is ~/.config/arctis_manager/<name...>.
func eqCfg(name ...string) string {
	return filepath.Join(append([]string{eqHome(), ".config", "arctis_manager"}, name...)...)
}

func eqModeFile() string      { return eqCfg(".eq_mode") }
func eqPresetsFile() string   { return eqCfg("eq_presets.json") }
func eqOverridesFile() string { return eqCfg("routing_overrides.json") }

// eqCurrentMode is equalizer_page._current_mode.
func eqCurrentMode() string {
	b, err := os.ReadFile(eqModeFile())
	if err != nil {
		return "custom"
	}
	return strings.TrimSpace(string(b))
}

// ── shared runtime objects ──────────────────────────────────────────────────

var (
	eqToolsOnce sync.Once
	eqToolsV    *pw.Tools
)

// eqTools is the pw_utils toolbox (real commands).
func eqTools(log *slog.Logger) *pw.Tools {
	eqToolsOnce.Do(func() {
		eqToolsV = pw.NewTools(eqCfg())
		eqToolsV.Log = log
	})
	return eqToolsV
}

// eqServices is service_control, with the reconfig window and the
// filter-chain quiesce wired like the Python module does.
func eqServices(log *slog.Logger) *svc.Controller {
	c := svc.New(log)
	t := eqTools(log)
	c.BeginReconfig = func() error {
		return t.ReconfigBegin(pw.ReconfigMarkerPath(os.Getenv("XDG_RUNTIME_DIR"), eqHome()), pw.DefaultReconfigWindowS)
	}
	c.QuiesceFilterChain = func() error { t.QuiesceFilterChain(); return nil }
	return c
}

// ── yaml swap (_apply_yaml) ─────────────────────────────────────────────────

var sonarOnSwaps = [][2]string{
	{"[0x06, 0x3b, 0x01]", "[0x06, 0x3b, 0x00]"},
	{"[0x06, 0x8d, 0x00]", "[0x06, 0x8d, 0x01]"},
	{"[0x06, 0x49, 0x00]", "[0x06, 0x49, 0x01]"},
}

// eqApplyYAML is equalizer_page._apply_yaml.
func eqApplyYAML(mode string) bool {
	files, err := filepath.Glob(filepath.Join(eqCfg("devices"), "*.yaml"))
	if err != nil {
		return false
	}
	sort.Strings(files)
	for _, f := range files {
		raw, err := os.ReadFile(f)
		if err != nil {
			return false
		}
		content := string(raw)
		n := content
		for _, sw := range sonarOnSwaps {
			old, nw := sw[0], sw[1]
			if mode != "sonar" {
				old, nw = nw, old
			}
			n = strings.ReplaceAll(n, old, nw)
		}
		if n != content {
			if err := writeText(f, n); err != nil {
				return false
			}
		}
	}
	return true
}

// ── routing overrides remap (_update_routing_overrides) ─────────────────────

var eqSinkRemap = map[string]string{
	"effect_input.sonar-game-eq": "Arctis_Game",
	"effect_input.sonar-chat-eq": "Arctis_Chat",
}

func eqUpdateRoutingOverrides(newMode string) {
	if newMode != "sonar" && newMode != "custom" {
		return
	}
	o, ok := pyLoadObject(eqOverridesFile())
	if !ok {
		return
	}
	changed := false
	upd := pwconf.NewObject()
	for _, k := range o.Keys {
		v := o.M[k]
		if s, ok := v.(string); ok {
			if r, ok := eqSinkRemap[s]; ok {
				v, changed = r, true
			}
		}
		upd.Set(k, v)
	}
	if changed {
		_ = writeText(eqOverridesFile(), pyDumps(upd, pyDumpOpts{Indent: 2}))
	}
}

// ── toggle worker ───────────────────────────────────────────────────────────

var modeNodes = map[string][2][]string{
	"sonar":  {{"effect_input.sonar-game-eq", "effect_input.sonar-chat-eq"}, {"effect_output.sonar-micro-eq"}},
	"custom": {{"Arctis_Game", "Arctis_Chat"}, nil},
}

func runOut(timeout time.Duration, argv ...string) (string, int, error) {
	cmd := exec.Command(argv[0], argv[1:]...)
	done := make(chan struct{})
	var out []byte
	var err error
	go func() { out, err = cmd.Output(); close(done) }()
	select {
	case <-done:
	case <-time.After(timeout):
		if cmd.Process != nil {
			_ = cmd.Process.Kill()
		}
		<-done
		return "", -1, errors.New("timeout")
	}
	rc := 0
	var ee *exec.ExitError
	if errors.As(err, &ee) {
		rc, err = ee.ExitCode(), nil
	}
	return string(out), rc, err
}

func firstFields(out string) []string {
	var ids []string
	for _, l := range strings.Split(out, "\n") {
		if f := strings.Fields(l); len(f) > 0 {
			ids = append(ids, f[0])
		}
	}
	return ids
}

// eqWaitForNode is _wait_for_node: poll pw-cli list-objects Node.
func eqWaitForNode(name string, timeout time.Duration, step time.Duration, callTimeout time.Duration) bool {
	deadline := time.Now().Add(timeout)
	for time.Now().Before(deadline) {
		if out, _, err := runOut(callTimeout, "pw-cli", "list-objects", "Node"); err == nil && strings.Contains(out, name) {
			return true
		}
		time.Sleep(step)
	}
	return false
}

func eqFindPactlIndex(name, kind string, log *slog.Logger) string {
	cmd := "sources"
	if kind == "sink" {
		cmd = "sinks"
	}
	out, _, err := runOut(3*time.Second, "pactl", "list", cmd, "short")
	if err != nil {
		log.Warn(fmt.Sprintf("Could not list %s: %v", cmd, err))
		return ""
	}
	for _, l := range strings.Split(out, "\n") {
		if strings.Contains(l, name) {
			if f := strings.Fields(l); len(f) > 0 {
				return f[0]
			}
		}
	}
	return ""
}

func eqMoveStreams(ids []string, target, kind string, log *slog.Logger) {
	cmd := "move-source-output"
	if kind == "sink" {
		cmd = "move-sink-input"
	}
	for _, id := range ids {
		for attempt := 0; attempt < 3; attempt++ {
			c := exec.Command("pactl", cmd, id, target)
			var stderr strings.Builder
			c.Stderr = &stderr
			err := c.Run()
			if err == nil {
				break
			}
			if attempt < 2 {
				time.Sleep(time.Duration(300*(attempt+1)) * time.Millisecond)
			} else {
				log.Warn(fmt.Sprintf("Failed to %s %s → %s: %s", cmd, id, target, strings.TrimSpace(stderr.String())))
			}
		}
	}
}

func eqPwMetadata(key, value string, log *slog.Logger) {
	if _, err := exec.LookPath("pw-metadata"); err != nil {
		log.Warn("pw-metadata is not installed — cannot set " + key)
		return
	}
	if _, _, err := runOut(5*time.Second, "pw-metadata", "0", key, value); err != nil {
		log.Warn(fmt.Sprintf("could not set %s: %v", key, err))
	}
}

func eqNodeJSON(name string) string {
	return pyDumps(pwconf.NewObject().Set("name", name), pyDumpOpts{})
}

var (
	eqToggleMu   sync.Mutex
	eqToggleBusy bool
)

// eqToggleRun is _ToggleWorker.run: events {kind:"toggle", countdown} and
// {kind:"toggle-done", ok, mode} go out on the "equalizer" event.
func eqToggleRun(s *Server, newMode, oldMode string) {
	log := s.Log
	done := func(ok bool, mode string) {
		s.Publish("equalizer", map[string]any{"kind": "toggle-done", "ok": ok, "mode": mode})
	}
	defer func() {
		eqToggleMu.Lock()
		eqToggleBusy = false
		eqToggleMu.Unlock()
		if r := recover(); r != nil {
			log.Error(fmt.Sprintf("EQ mode toggle failed: %v", r))
			done(false, oldMode)
		}
	}()
	if !eqApplyYAML(newMode) {
		done(false, oldMode)
		return
	}
	if newMode == "sonar" {
		eqEnv(s).EnsureSonarEQConfigs()
	}
	_ = writeText(eqModeFile(), newMode)

	var si, so []string
	if out, _, err := runOut(3*time.Second, "pactl", "list", "sink-inputs", "short"); err == nil {
		si = firstFields(out)
	} else {
		log.Warn(fmt.Sprintf("Could not snapshot sink-inputs: %v", err))
	}
	if out, _, err := runOut(3*time.Second, "pactl", "list", "source-outputs", "short"); err == nil {
		so = firstFields(out)
	} else {
		log.Warn(fmt.Sprintf("Could not snapshot source-outputs: %v", err))
	}

	if !eqServices(log).Restart(svc.Opts{Timeout: 20 * time.Second}, "filter-chain") {
		eqApplyYAML(oldMode)
		_ = writeText(eqModeFile(), oldMode)
		done(false, oldMode)
		return
	}
	time.Sleep(1500 * time.Millisecond)
	if _, err := CallDaemon("Config", "RecreateLoopbacksGameMedia", 120*time.Second); err != nil {
		log.Error(fmt.Sprintf("Error in recreate_loopbacks_game_media_sync: %v", err))
	}
	for r := 5; r > 0; r-- {
		s.Publish("equalizer", map[string]any{"kind": "toggle", "countdown": r})
		time.Sleep(time.Second)
	}

	// _restore_streams
	nodes := modeNodes[newMode]
	restore := func() {
		if len(nodes[0]) > 0 {
			primary := nodes[0][0]
			if !eqWaitForNode(primary, 8*time.Second, 250*time.Millisecond, 3*time.Second) {
				log.Warn(fmt.Sprintf("Node %s did not appear after toggle", primary))
				return
			}
			j := eqNodeJSON(primary)
			eqPwMetadata("default.configured.audio.sink", j, log)
			eqPwMetadata("default.audio.sink", j, log)
			if len(si) > 0 {
				if idx := eqFindPactlIndex(primary, "sink", log); idx != "" {
					eqMoveStreams(si, idx, "sink", log)
				}
			}
		}
		if len(nodes[1]) > 0 {
			src := nodes[1][0]
			if eqWaitForNode(src, 8*time.Second, 250*time.Millisecond, 3*time.Second) {
				j := eqNodeJSON(src)
				eqPwMetadata("default.configured.audio.source", j, log)
				eqPwMetadata("default.audio.source", j, log)
				if len(so) > 0 {
					if idx := eqFindPactlIndex(src, "source", log); idx != "" {
						eqMoveStreams(so, idx, "source", log)
					}
				}
			} else {
				log.Warn(fmt.Sprintf("Source node %s did not appear after toggle", src))
			}
		}
	}
	restore()
	eqUpdateRoutingOverrides(newMode)
	eqTools(log).ReapplyRoutingOverrides(6.0)
	label := "Custom EQ"
	if newMode == "sonar" {
		label = "Sonar"
	}
	if _, err := exec.LookPath("notify-send"); err == nil {
		_, _, _ = runOut(5*time.Second, "notify-send", "-a", "Arctis EQ", "Arctis EQ", label+" mode enabled")
	}
	done(true, newMode)
}

// ── custom presets (eq_presets.json) ───────────────────────────────────────

func eqLoadCustomPresets() *pwconf.Object {
	if o, ok := pyLoadObject(eqPresetsFile()); ok {
		return o
	}
	return pwconf.NewObject()
}

func eqSaveCustomPresets(o *pwconf.Object) error {
	return writeText(eqPresetsFile(), pyDumps(o, pyDumpOpts{Indent: 2}))
}

func intList(v []int) []any {
	out := make([]any, len(v))
	for i, x := range v {
		out[i] = x
	}
	return out
}

func init() {
	// equalizer.mode → {mode}: the stored EQ mode (.eq_mode, default custom).
	Handle("equalizer.mode", func(s *Server, _ json.RawMessage) (any, error) {
		return map[string]any{"mode": eqCurrentMode()}, nil
	})
	// equalizer.mode.toggle → starts the toggle worker; progress arrives as
	// "equalizer" events {kind:"toggle"|"toggle-done"}.
	Handle("equalizer.mode.toggle", func(s *Server, _ json.RawMessage) (any, error) {
		eqToggleMu.Lock()
		if eqToggleBusy {
			eqToggleMu.Unlock()
			return false, nil
		}
		eqToggleBusy = true
		eqToggleMu.Unlock()
		old := eqCurrentMode()
		nw := "custom"
		if old == "custom" {
			nw = "sonar"
		}
		go eqToggleRun(s, nw, old)
		return map[string]any{"from": old, "to": nw}, nil
	})
	// equalizer.mode.force_sonar: set_hardware_eq_available(False) — a
	// headset with no on-device EQ only gets the Sonar mode.
	Handle("equalizer.mode.force_sonar", func(s *Server, _ json.RawMessage) (any, error) {
		if eqCurrentMode() != "sonar" {
			mkdirFor(eqModeFile())
			if err := writeText(eqModeFile(), "sonar"); err != nil {
				return nil, err
			}
		}
		return true, nil
	})
	// equalizer.custom.list → [{name, bands}] (eq_presets.json order).
	Handle("equalizer.custom.list", func(s *Server, _ json.RawMessage) (any, error) {
		o := eqLoadCustomPresets()
		out := []map[string]any{}
		for _, k := range o.Keys {
			out = append(out, map[string]any{"name": k, "bands": jsVal(o.M[k])})
		}
		return out, nil
	})
	// equalizer.custom.save {name, bands}: _on_save_preset.
	Handle("equalizer.custom.save", func(s *Server, raw json.RawMessage) (any, error) {
		var a struct {
			Name  string `json:"name"`
			Bands []int  `json:"bands"`
		}
		if err := json.Unmarshal(raw, &a); err != nil {
			return nil, err
		}
		o := eqLoadCustomPresets()
		o.Set(a.Name, intList(a.Bands))
		return true, eqSaveCustomPresets(o)
	})
	// equalizer.custom.delete {name}: _LoadPresetDialog._on_delete.
	Handle("equalizer.custom.delete", func(s *Server, raw json.RawMessage) (any, error) {
		var a struct {
			Name string `json:"name"`
		}
		if err := json.Unmarshal(raw, &a); err != nil {
			return nil, err
		}
		o := eqLoadCustomPresets()
		objDelete(o, a.Name)
		return true, eqSaveCustomPresets(o)
	})
}
