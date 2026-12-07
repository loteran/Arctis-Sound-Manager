package sonarrt

import (
	"io"
	"log/slog"
	"math"
	"os"
	"path/filepath"
	"strings"
	"time"

	"github.com/loteran/arctis-sound-manager/go/internal/pw"
	"github.com/loteran/arctis-sound-manager/go/internal/pwconf"
	"github.com/loteran/arctis-sound-manager/go/internal/svc"
)

// Services is the slice of service_control the runtime uses. *svc.Controller
// satisfies it through ControllerServices.
type Services interface {
	// Restart is sc.restart(*services, timeout=...).
	Restart(o svc.Opts, services ...string) bool
	// Start is sc.start(*services).
	Start(o svc.Opts, services ...string) bool
	// IsActive is sc.is_active(service).
	IsActive(service string) bool
	// NRestarts is sc.nrestarts(service): ok=false is None.
	NRestarts(service string) (int, bool)
	// Init is sc.detect_init().
	Init() string
}

type controllerServices struct{ *svc.Controller }

func (c controllerServices) Init() string { return c.Controller.DetectInit() }

// ControllerServices adapts a *svc.Controller (New() already filled) to
// Services.
func ControllerServices(c *svc.Controller) Services { return controllerServices{c} }

// FilterChain is the logical service name every restart here targets.
const FilterChain = "filter-chain"

// restartTimeout is sc.restart(..., timeout=15).
const restartTimeout = 15 * time.Second

// Node names (sonar_pw_settings / sonar_pw_confparse constants).
const (
	ChatOutputName     = "effect_output.sonar-chat-eq"
	OutputEQOutputName = "effect_output.sonar-output-eq"
	OutputEQInputName  = "effect_input.sonar-output-eq"
	MicroCaptureName   = "effect_input.sonar-micro-eq"
	MicroOutputName    = "effect_output.sonar-micro-eq"
)

// Timings (seconds), as in the Python.
const (
	AutoSpatialEngageS   = 10.0
	OutputFallbackGraceS = 10.0
	pollChecks           = 3
	pollIntervalS        = 1.0
	DinitWindowS         = 12.0
	DinitIntervalS       = 1.0
)

// ASMConfNames is _ASM_CONF_NAMES (sorted: the Python frozenset has no
// meaningful order; only the log line's list order could differ).
var ASMConfNames = []string{
	"sink-virtual-surround-7.1-hesuvi-media.conf",
	"sink-virtual-surround-7.1-hesuvi.conf",
	"sonar-chat-eq.conf",
	"sonar-game-eq.conf",
	"sonar-media-eq.conf",
	"sonar-micro-eq.conf",
	"sonar-output-eq.conf",
	"sonar-stream-mix.conf",
}

type autoState struct {
	on    bool
	since *float64
}

// Runtime is the daemon-side state of sonar_to_pipewire.py: the safe-mode
// latch (kept in Env.SafeMode so pwconf sees the same flag), the Auto
// Spatial debounce and the Output channel's fallback bookkeeping. Not safe
// for concurrent use: the Python runs all of this on the daemon's threads
// under the GIL with the same races; callers serialise.
type Runtime struct {
	// Env carries the device/settings snapshot and the pwconf generators.
	// Env.SafeMode IS the _filter_chain_safe_mode latch.
	Env *pwconf.Env
	// Tools runs every pw-* / pactl command; Tools.Clock is time.monotonic
	// and time.sleep for every poll and grace window here.
	Tools *pw.Tools
	Svc   Services

	// ASMVersion is importlib.metadata.version("arctis-sound-manager"); ""
	// records "unknown".
	ASMVersion string
	// MicroInputSource is GeneralSettings.micro_input_source ("" = "__auto__").
	MicroInputSource string
	// Now is datetime.now() for the safe-mode marker's timestamp (nil =
	// time.Now). Formatted as naive local isoformat().
	Now func() time.Time
	Log *slog.Logger

	autoSpatial map[string]*autoState
	// outputFallbackActive is _output_fallback_active ("" = None).
	outputFallbackActive string
	// outputAbsentSince is _output_absent_since (nil = None).
	outputAbsentSince *float64
}

// New returns a Runtime. Like the Python module import, the safe-mode latch
// starts armed when the on-disk marker exists.
func New(env *pwconf.Env, tools *pw.Tools, services Services) *Runtime {
	env.SafeMode = exists(env.SafeModeMarker())
	return &Runtime{Env: env, Tools: tools, Svc: services, autoSpatial: map[string]*autoState{}}
}

func (r *Runtime) log() *slog.Logger {
	if r.Log != nil {
		return r.Log
	}
	return slog.New(slog.NewTextHandler(io.Discard, nil))
}

func (r *Runtime) clock() pw.Clock {
	if r.Tools.Clock == nil {
		r.Tools.Clock = pw.RealClock()
	}
	return r.Tools.Clock
}

// SafeMode reports the in-memory latch (_filter_chain_safe_mode).
func (r *Runtime) SafeMode() bool { return r.Env.SafeMode }

// ConfDirDisabled is _CONF_DIR_DISABLED.
func (r *Runtime) ConfDirDisabled() string {
	return filepath.Join(filepath.Dir(r.Env.ConfDir()), "filter-chain.conf.d.disabled")
}

// SpatialChannels is spatial_channels().
func (r *Runtime) SpatialChannels() []string { return r.Env.SpatialChannels() }

func (r *Runtime) cfg(name string) string {
	return filepath.Join(r.Env.Home, ".config", "arctis_manager", name)
}

// ── small helpers ────────────────────────────────────────────────────────

func exists(path string) bool {
	_, err := os.Stat(path)
	return err == nil
}

// readText is Path.read_text(): universal newlines.
func readText(path string) (string, error) {
	b, err := os.ReadFile(path)
	if err != nil {
		return "", err
	}
	s := string(b)
	if strings.ContainsRune(s, '\r') {
		s = strings.ReplaceAll(s, "\r\n", "\n")
		s = strings.ReplaceAll(s, "\r", "\n")
	}
	return s, nil
}

func contains(l []string, s string) bool {
	for _, x := range l {
		if x == s {
			return true
		}
	}
	return false
}

func capitalize(s string) string {
	if s == "" {
		return s
	}
	rs := []rune(strings.ToLower(s))
	rs[0] = []rune(strings.ToUpper(string(rs[0])))[0]
	return string(rs)
}

// pyRoundHalfEven is round(x) for a float.
func pyRoundHalfEven(x float64) float64 { return math.RoundToEven(x) }
