package pwconf

import (
	"io"
	"log/slog"
	"path/filepath"
	"sync"
)

// Env carries every runtime fact the Python generators read from globals,
// device_state, GeneralSettings, PipeWire or the filesystem search for
// LADSPA plugins. The orchestrator fills it; nil funcs fall back to the
// documented "nothing found" behaviour.
type Env struct {
	// Home replaces Path.home(): every conf/state path hangs off it.
	Home string

	// device_state snapshot. The device counts as attached when either
	// physical output is set (device_state.is_device_set).
	PhysicalOutGame string
	PhysicalOutChat string
	PhysicalIn      string
	DeviceName      string // device_state.get_device_name() ("SteelSeries " already stripped)
	ChannelLabel    string // device_state's channel label; "" falls back to DeviceName

	// GeneralSettings values.
	AuxEnabled            bool
	StreamerMode          bool
	ExternalOutputSetting string // raw external_output_device ("" = unset)
	HrirID                string // GeneralSettings.hrir_id ("" = None)

	// SafeMode is the daemon's in-memory _filter_chain_safe_mode flag; the
	// on-disk marker is checked as well.
	SafeMode bool

	// LadspaRef resolves a LADSPA plugin pattern ("sc4m_1916.so",
	// "gate_1410.so", "librnnoise_ladspa.so", "plate_1423.so",
	// "fast_lookahead_limiter_1913.so") to the value written after
	// "plugin =" (absolute path, staged copy, or bare name); "" = not found.
	// Port of _ladspa_plugin_ref, which stays with the orchestrator.
	LadspaRef func(pattern string) string
	// DeepFilterRef is _deepfilter_plugin_ref(); "" = not found.
	DeepFilterRef func() string

	// PickExternalSink is the pulsectl part of _resolve_external_output:
	// pick the sink for *override* (already defaulted to
	// ExternalOutputSetting when empty) and report its node.name and channel
	// count. ok=false means no suitable sink.
	PickExternalSink func(override string) (sink string, channels int, ok bool)

	// ResolveOutputNode is channel_destination's graph lookup for a saved
	// per-channel device: the node name itself when it is in the graph, its
	// renamed counterpart under another card profile, or "" when absent.
	ResolveOutputNode func(name string) string

	// PackageHRIRPath is hrir_catalog.package_hrir_path: absolute path of a
	// bundled WAV for a valid id, or "".
	PackageHRIRPath func(id string) string

	// Absent remembers which missing saved outputs were already logged, so a
	// lookup every few seconds says it once (nil: every time).
	Absent *AbsentOutputs

	Log *slog.Logger
}

// AbsentOutputs is the last missing output logged per channel.
type AbsentOutputs struct {
	mu   sync.Mutex
	last map[string]string
}

// Note records channel's missing output (saved "" = present again) and
// reports whether that is news.
func (a *AbsentOutputs) Note(channel, saved string) bool {
	if a == nil {
		return true
	}
	a.mu.Lock()
	defer a.mu.Unlock()
	if a.last[channel] == saved {
		return false
	}
	if a.last == nil {
		a.last = map[string]string{}
	}
	a.last[channel] = saved
	return true
}

func (e *Env) log() *slog.Logger {
	if e.Log != nil {
		return e.Log
	}
	return slog.New(slog.NewTextHandler(io.Discard, nil))
}

func (e *Env) deviceAttached() bool { return e.PhysicalOutGame != "" || e.PhysicalOutChat != "" }

func (e *Env) channelLabel() string {
	if e.ChannelLabel != "" {
		return e.ChannelLabel
	}
	return e.DeviceName
}

func (e *Env) ladspa(pattern string) string {
	if e.LadspaRef == nil {
		return ""
	}
	return e.LadspaRef(pattern)
}

func (e *Env) spatialChannels() []string {
	if e.AuxEnabled {
		return []string{"game", "media", "aux"}
	}
	return []string{"game", "media"}
}

// SpatialChannels is spatial_channels(): the channels owning a HeSuVi chain.
func (e *Env) SpatialChannels() []string { return e.spatialChannels() }

// ── paths ────────────────────────────────────────────────────────────────

func (e *Env) cfg(name string) string {
	return filepath.Join(e.Home, ".config", "arctis_manager", name)
}

// ConfDir is _CONF_DIR (~/.config/pipewire/filter-chain.conf.d).
func (e *Env) ConfDir() string {
	return filepath.Join(e.Home, ".config", "pipewire", "filter-chain.conf.d")
}

// SinksConfDir is _SINKS_CONF_DIR (~/.config/pipewire/pipewire.conf.d).
func (e *Env) SinksConfDir() string {
	return filepath.Join(e.Home, ".config", "pipewire", "pipewire.conf.d")
}

// HRIRDest is _HRIR_DEST, the WAV every HeSuVi convolver loads.
func (e *Env) HRIRDest() string {
	return filepath.Join(e.Home, ".local", "share", "pipewire", "hrir_hesuvi", "hrir.wav")
}

// SafeModeMarker is _SAFE_MODE_MARKER.
func (e *Env) SafeModeMarker() string { return e.cfg("filter_chain_safe_mode.json") }

func (e *Env) safeModeActive() bool { return e.SafeMode || exists(e.SafeModeMarker()) }

// EQConfPath is the live sonar-<channel>-eq.conf path.
func (e *Env) EQConfPath(channel string) string {
	return filepath.Join(e.ConfDir(), "sonar-"+channel+"-eq.conf")
}

// MicroConfPath is the live sonar-micro-eq.conf path.
func (e *Env) MicroConfPath() string { return filepath.Join(e.ConfDir(), "sonar-micro-eq.conf") }

// HesuviConfPath is the live HeSuVi conf path of *channel*.
func (e *Env) HesuviConfPath(channel string) string {
	return filepath.Join(e.ConfDir(), HesuviConfName(channel))
}

// StreamMixConfPath is the live sonar-stream-mix.conf path.
func (e *Env) StreamMixConfPath() string { return filepath.Join(e.ConfDir(), StreamMixConfName) }

func (e *Env) eqStatePath(channel string) string { return e.cfg("sonar_eq_state_" + channel + ".json") }

func (e *Env) microStatePath() string { return e.cfg("sonar_micro_state.json") }

func (e *Env) spatialPath(channel string) string {
	suffix := ""
	if channel != "game" {
		suffix = "_" + channel
	}
	return e.cfg("sonar_spatial_audio" + suffix + ".json")
}

func (e *Env) linkFallbackPath() string { return e.cfg("link_permission_fallback.json") }

func (e *Env) outputSnapshotPath() string { return e.cfg(".sonar_output_setting_snapshot") }

func (e *Env) channelOutputsPath() string { return e.cfg("channel_output_devices.json") }

func (e *Env) streamMixStatePath() string { return e.cfg("stream_mix.json") }
