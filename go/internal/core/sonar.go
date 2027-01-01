package core

import (
	"encoding/json"
	"os"
	"path/filepath"
	"sync"
	"time"

	"github.com/loteran/arctis-sound-manager/go/internal/devstate"
	"github.com/loteran/arctis-sound-manager/go/internal/general"
	"github.com/loteran/arctis-sound-manager/go/internal/pw"
	"github.com/loteran/arctis-sound-manager/go/internal/sonarrt"
	"github.com/loteran/arctis-sound-manager/go/internal/watchdog"
)

// SonarRT is the sonar_to_pipewire module over sonarrt.Runtime. Python
// re-reads device_state and general_settings on every call; refresh() does
// the same into the shared pwconf.Env before each one. Calls are serialised
// (the Runtime is not safe for concurrent use).
type SonarRT struct {
	RT      *sonarrt.Runtime
	General *general.Settings
	// State is device_state; nil = devstate.Default.
	State *devstate.State

	mu sync.Mutex
}

func (s *SonarRT) state() *devstate.State {
	if s.State != nil {
		return s.State
	}
	return devstate.Default
}

func (s *SonarRT) str(name string) string {
	v, _ := s.General.Get(name).(string)
	return v
}

func (s *SonarRT) flag(name string, def bool) bool {
	if b, ok := s.General.Get(name).(bool); ok {
		return b
	}
	return def
}

func (s *SonarRT) refresh() {
	e := s.RT.Env
	st := s.state()
	e.PhysicalOutGame = st.PhysicalOutGame()
	e.PhysicalOutChat = st.PhysicalOutChat()
	e.PhysicalIn = st.PhysicalIn()
	e.DeviceName = st.DeviceName()
	e.ChannelLabel = st.ChannelLabel()
	e.AuxEnabled = s.flag("aux_enabled", false)
	e.StreamerMode = s.flag("streamer_mode", false)
	e.ExternalOutputSetting = s.str("external_output_device")
	e.HrirID = s.str("hrir_id")
	s.RT.MicroInputSource = s.str("micro_input_source")
}

// do runs fn serialised with a fresh snapshot.
func (s *SonarRT) do(fn func()) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.refresh()
	fn()
}

// ---- shared (core.Sonar / watchdog.Sonar) ----

func (s *SonarRT) EnsureFilterChainHealthy() error {
	s.do(func() { s.RT.EnsureFilterChainHealthy() })
	return nil
}

func (s *SonarRT) RestartFilterChain() error {
	s.do(s.RT.RestartFilterChain)
	return nil
}

func (s *SonarRT) EnsureSonarEQConfigs() (r bool, err error) {
	s.do(func() { r = s.RT.Env.EnsureSonarEQConfigs() })
	return
}

func (s *SonarRT) MarkLinkPermissionFallback(ch string) (r bool, err error) {
	s.do(func() { r = s.RT.Env.MarkLinkPermissionFallback(ch) })
	return
}

// ---- core.Sonar (loopback.SonarBackend + extras) ----

func (s *SonarRT) CheckAndFixStaleConfigs() (fixed, restart bool, err error) {
	s.do(func() { fixed, restart = s.RT.Env.CheckAndFixStaleConfigs() })
	return
}

func (s *SonarRT) ApplySpatialAudioChange() (r bool, err error) {
	s.do(func() { r = s.RT.ApplySpatialAudioChange() })
	return
}

func (s *SonarRT) SpatialChannels() (r []string) {
	s.do(func() { r = s.RT.SpatialChannels() })
	return
}

func (s *SonarRT) StreamerModeEnabled() (bool, error) {
	return s.flag("streamer_mode", false), nil
}

func (s *SonarRT) SyncStreamMixConf(enabled bool) (r bool, err error) {
	s.do(func() { r = s.RT.Env.SyncStreamMixConf(&enabled) })
	return
}

func (s *SonarRT) ApplyStreamMix() (r bool, err error) {
	s.do(func() { r = s.RT.ApplyStreamMix(nil) })
	return
}

func (s *SonarRT) RegenerateHesuviIfChanged() (r bool, err error) {
	s.do(func() { r = s.RT.RegenerateHesuviIfChanged(false) })
	return
}

func (s *SonarRT) SafeModeArmed() (r bool, err error) {
	s.do(func() { r = s.RT.IsFilterChainSafeModeArmed() })
	return
}

func (s *SonarRT) MaybeRecoverFromSafeMode() (err error) {
	s.do(func() { _, err = s.RT.MaybeRecoverFromSafeMode() })
	return
}

func (s *SonarRT) ResetFilterChainSafeMode() bool {
	s.do(s.RT.ResetFilterChainSafeMode)
	return true
}

func (s *SonarRT) ResolveMicroInputSource() (r string, err error) {
	s.do(func() { r = s.RT.ResolveMicroInputSource() })
	return
}

// ChannelOutputs is profile_manager._load_channel_outputs().
func (s *SonarRT) ChannelOutputs() map[string]any {
	raw, err := os.ReadFile(filepath.Join(s.RT.Env.Home, ".config", "arctis_manager", "channel_output_devices.json"))
	if err != nil {
		return map[string]any{}
	}
	var m map[string]any
	if json.Unmarshal(raw, &m) != nil || m == nil {
		return map[string]any{}
	}
	return m
}

// EnsureMaxChannelsPass is external_output.ensure_max_channels_pass(data).
func (s *SonarRT) EnsureMaxChannelsPass(data pw.Dump) error {
	t := s.RT.Tools
	max := s.flag("external_max_channels", true)
	dest := func() (out []string) {
		s.do(func() {
			var chans []string
			for _, c := range s.RT.SpatialChannels() {
				chans = append(chans, s.RT.ChannelDestination(c, data))
			}
			out = pw.ExternalDestinations(s.RT.Env.PhysicalOutGame, s.RT.Env.PhysicalOutChat,
				s.RT.GetConfiguredExternalOutput(), chans)
		})
		return
	}
	t.EnsureMaxChannelsPass(data, max, dest, s.followSinkRename)
	return nil
}

// followSinkRename is external_output._follow_sink_rename.
func (s *SonarRT) followSinkRename(old []string) {
	t := s.RT.Tools
	gone := map[string]bool{}
	for _, n := range old {
		gone[n] = true
	}
	deadline := time.Now().Add(6 * time.Second)
	for time.Now().Before(deadline) {
		time.Sleep(500 * time.Millisecond)
		still := false
		for _, sk := range t.SinkListWrapper() {
			if gone[sk.Name] {
				still = true
				break
			}
		}
		if !still {
			break
		}
	}
	time.Sleep(500 * time.Millisecond)
	regen, _ := s.EnsureSonarEQConfigs()
	if regen {
		s.RT.Log.Info("Output conf regenerated for the new profile; reloading the filter-chain")
		s.RestartFilterChain()
	}
}

// ---- loopback.SonarBackend link passes (no data, no skip) ----

func (s *SonarRT) EnsurePhysicalOutputLinks() error {
	s.do(func() { s.RT.EnsurePhysicalOutputLinks(nil, nil) })
	return nil
}

func (s *SonarRT) EnsureMicroCaptureLink() error {
	s.do(func() { s.RT.EnsureMicroCaptureLink(nil) })
	return nil
}

func (s *SonarRT) EnsureStreamMixLinks() error {
	s.do(func() { s.RT.EnsureStreamMixLinks(nil) })
	return nil
}

// CoreSonar is SonarRT as core.Sonar (loopback's signatures).
type CoreSonar struct{ *SonarRT }

var _ Sonar = CoreSonar{}

func (c CoreSonar) EnsureSpatialEQLinks(channels []string) error {
	c.do(func() { c.RT.EnsureSpatialEQLinks(channels, nil, nil) })
	return nil
}

func (c CoreSonar) SpatialChannels() ([]string, error) { return c.SonarRT.SpatialChannels(), nil }

// WatchdogSonar is SonarRT as watchdog.Sonar.
type WatchdogSonar struct{ *SonarRT }

var _ watchdog.Sonar = WatchdogSonar{}

func (w WatchdogSonar) EnsureSpatialEQLinks(ch []string, data pw.Dump, skip map[string]bool) (r map[string]bool, err error) {
	w.do(func() { r = w.RT.EnsureSpatialEQLinks(ch, data, skip) })
	return
}

func (w WatchdogSonar) EnsurePhysicalOutputLinks(data pw.Dump, skip map[string]bool) (r map[string]bool, err error) {
	w.do(func() { r = w.RT.EnsurePhysicalOutputLinks(data, skip) })
	return
}

func (w WatchdogSonar) EnsureMicroCaptureLink(data pw.Dump) (r bool, err error) {
	w.do(func() { r = w.RT.EnsureMicroCaptureLink(data) })
	return
}

func (w WatchdogSonar) EnsureStreamMixLinks(data pw.Dump) (r bool, err error) {
	w.do(func() { r = w.RT.EnsureStreamMixLinks(data) })
	return
}

func (w WatchdogSonar) ReleasePhysicalOutputLinks(data pw.Dump) (r int, err error) {
	w.do(func() { r = w.RT.ReleasePhysicalOutputLinks(data) })
	return
}
