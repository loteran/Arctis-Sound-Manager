// Package watchdog ports core_watchdog.py (the periodic loopback watchdog,
// WatchdogMixin) and core_redirect.py (default-sink redirection on headset
// connect/disconnect and the idle-cut wake, RedirectMixin).
//
// Everything those mixins read from or do through the CoreEngine, the
// sonar_to_pipewire runtime (go/internal/sonarrt), pw_utils, the loopback
// manager, device_state and the pulse manager is behind the interfaces in
// this file; the daemon orchestrator implements them with the other ported
// packages. One Watchdog value holds the state the Python mixins kept on the
// engine (_idle_tracker, _offline_redirect_timer, _disconnect_redirected_to)
// so the watchdog loop and the redirect entry points share it as in Python.
//
// A nil pw.Dump argument always means Python's None ("take a fresh pw-dump
// yourself"); an empty graph is a non-nil, zero-length Dump.
package watchdog

import (
	"context"
	"errors"

	"github.com/loteran/arctis-sound-manager/go/internal/loopback"
	"github.com/loteran/arctis-sound-manager/go/internal/pw"
)

// Engine is the CoreEngine surface (self.* in the mixins).
type Engine interface {
	// Stopping is self._stopping.
	Stopping() bool
	// DeviceSessionID is self._device_session_id (bumped on every rebuild of
	// the loopback set).
	DeviceSessionID() int
	// Setting is getattr(self.general_settings, name): the raw attribute
	// value with Python semantics (bool, int64/float64, string, nil). nil
	// when general_settings or the attribute is missing.
	Setting(name string) any
	// IsDeviceOnline is self.is_device_online().
	IsDeviceOnline() bool
	// HaveDevice is, under self._device_lock,
	// `self.usb_device is not None and self.device_config is not None`.
	HaveDevice() bool
	// DeviceIDs is, under self._device_lock, (device_config.vendor_id,
	// usb_device.idProduct); ok is false when HaveDevice() is false or
	// vendor_id is None.
	DeviceIDs() (vendorID, productID int64, ok bool)
	// DeviceGeneric is getattr(self.device_config, 'generic', False)
	// (truthiness; false when there is no device_config).
	DeviceGeneric() bool
	// DiscoverPhysicalNodes is self._discover_physical_nodes(vendor,
	// product, attempts=attempts, delay=delay) -> (game, chat, source); a
	// non-nil error is the Python exception.
	DiscoverPhysicalNodes(vendorID, productID int64, attempts int, delay float64) (game, chat, source string, err error)

	// QueueVolumeRestore is self._queue_volume_restore(channels) (#134).
	QueueVolumeRestore(channels []string)
	// MarkVolumeRestore is
	// self._volume_restore_pending[channel] = self._VOLUME_RESTORE_TICKS.
	MarkVolumeRestore(channel string)
	// ProcessVolumeRestore is self._process_volume_restore().
	ProcessVolumeRestore() error
	// AudioHealthTick is self._audio_health_tick(ok).
	AudioHealthTick(ok bool) error
	// ApplyOutputBalance is self.apply_output_balance().
	ApplyOutputBalance() error

	// BluetoothTick is BluetoothReconnector.tick(_load_channel_outputs(),
	// pw_node_exists, now) on a reconnector the orchestrator creates once
	// per Run (Python makes one per _loopback_watchdog call).
	BluetoothTick(now float64) error
	// PipeWireSocketSignature is
	// loopback_manager.current_pipewire_socket_signature().
	PipeWireSocketSignature() (string, error)
	// ReadStreamerMode is GeneralSettings.read_from_file().streamer_mode,
	// truthiness applied; any error makes _streamer_mode_on() false.
	ReadStreamerMode() (bool, error)
	// EnsureMaxChannelsPass is external_output.ensure_max_channels_pass(data).
	EnsureMaxChannelsPass(data pw.Dump) error
	// ReapplyRoutingOverrides is pw_utils.reapply_routing_overrides()
	// (default timeout_s=6.0).
	ReapplyRoutingOverrides() error
	// PwDumpOrNone is pw_utils.pw_dump_or_none(); ok=false is None.
	PwDumpOrNone() (pw.Dump, bool)
	// PwNodeExists is pw_utils.pw_node_exists(name) (fresh dump).
	PwNodeExists(name string) (bool, error)
	// EnsureLoopbackLink is pw_utils.ensure_loopback_link(playback, target,
	// data, outcome); outcome may be nil when nothing was attempted.
	EnsureLoopbackLink(playbackName, target string, data pw.Dump) (bool, *pw.LinkOutcome, error)
	// ApplyStreamMix is stream_mix.apply_stream_mix().
	ApplyStreamMix() (bool, error)
	// RestartService is service_control.restart(name, timeout=timeoutS).
	RestartService(name string, timeoutS float64) error

	// RunAudioAction is audio_actions.get_queue().run(fn, timeout=timeoutS).
	// It returns ErrAudioActionTimeout when the job did not finish in time,
	// otherwise fn's own error.
	RunAudioAction(fn func() error, timeoutS float64) error
}

// ErrAudioActionTimeout is audio_actions.AudioActionTimeout.
var ErrAudioActionTimeout = errors.New("audio action timed out")

// Loopbacks is the LoopbackManager surface; *loopback.Manager satisfies it.
// A non-nil error from Recreate/RecreateAll is the Python exception.
type Loopbacks interface {
	Specs() []loopback.Spec
	RestartDead(skip map[string]bool) []string
	IsRunning(channel string) bool
	Recreate(s loopback.Spec) error
	RecreateAll(specs []loopback.Spec) error
}

// DeviceState is the device_state module; *devstate.State satisfies it.
type DeviceState interface {
	IsDeviceSet() bool
	PhysicalOutGame() string
	PhysicalOutChat() string
	PhysicalIn() string
	SpatialEngine() string
	DeviceName() string
	SetCurrentDevice(outGame, outChat, in, spatialEngine, deviceName, channelLabel string)
}

// Sonar is the sonar_to_pipewire runtime half (go/internal/sonarrt). skip
// nil is skip_targets=None (the keyword is not passed); non-nil is the set.
// A non-nil error is the Python exception.
type Sonar interface {
	// SpatialChannels is spatial_channels().
	SpatialChannels() []string
	// EnsureSpatialEQLinks is ensure_spatial_eq_links(channels, data, skip_targets=skip).
	EnsureSpatialEQLinks(channels []string, data pw.Dump, skip map[string]bool) (map[string]bool, error)
	// EnsurePhysicalOutputLinks is ensure_physical_output_links(data, skip_targets=skip).
	EnsurePhysicalOutputLinks(data pw.Dump, skip map[string]bool) (map[string]bool, error)
	// EnsureMicroCaptureLink is ensure_micro_capture_link(data).
	EnsureMicroCaptureLink(data pw.Dump) (bool, error)
	// EnsureStreamMixLinks is ensure_stream_mix_links(data).
	EnsureStreamMixLinks(data pw.Dump) (bool, error)
	// ReleasePhysicalOutputLinks is release_physical_output_links(data) -> count.
	ReleasePhysicalOutputLinks(data pw.Dump) (int, error)
	// EnsureFilterChainHealthy is ensure_filter_chain_healthy().
	EnsureFilterChainHealthy() error
	// EnsureSonarEQConfigs is ensure_sonar_eq_configs() -> regenerated.
	EnsureSonarEQConfigs() (bool, error)
	// RestartFilterChain is _restart_filter_chain().
	RestartFilterChain() error
	// MarkLinkPermissionFallback is mark_link_permission_fallback(channel) -> newly.
	MarkLinkPermissionFallback(channel string) (bool, error)
}

// Pulse is the pa_audio_manager surface; *pw.Tools satisfies it.
type Pulse interface {
	RedirectAudio(output string)
	GetDefaultDevice() *pw.Sink
	SinkListWrapper() []pw.Sink
}

// Timer is a pending threading.Timer.
type Timer interface{ Stop() bool }

// Clock is time.monotonic / asyncio.sleep / threading.Timer, injectable so
// watchdog ticks are deterministic in tests.
type Clock interface {
	// Now is time.monotonic() in seconds.
	Now() float64
	// Sleep is asyncio.sleep(seconds); a non-nil error (context cancelled)
	// ends Run like a task cancellation.
	Sleep(ctx context.Context, seconds float64) error
	// AfterFunc is threading.Timer(seconds, f).start() (daemon thread).
	AfterFunc(seconds float64, f func()) Timer
}
