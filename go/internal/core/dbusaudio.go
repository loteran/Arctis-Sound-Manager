package core

import (
	"github.com/loteran/arctis-sound-manager/go/internal/dbussvc"
	"github.com/loteran/arctis-sound-manager/go/internal/device"
	"github.com/loteran/arctis-sound-manager/go/internal/devstate"
	"github.com/loteran/arctis-sound-manager/go/internal/health"
	"github.com/loteran/arctis-sound-manager/go/internal/profile"
)

// DbusAudio is the CoreEngine surface the Config / Status D-Bus
// interfaces call (dbus_service.py), over Core.
type DbusAudio struct {
	C      *Core
	SR     *SonarRT
	Health *health.AudioHealth
	Ticker *health.Ticker
	// Engine is the attached headset, or nil.
	Engine func() *device.Engine
	// LoadProfiles is load_device_configurations(); SetProfiles stores them
	// where the attach loop reads them.
	LoadProfiles func() []*profile.Profile
	SetProfiles  func([]*profile.Profile)
}

var _ dbussvc.Audio = (*DbusAudio)(nil)

// ReloadConfigs is reload_device_configurations: reload the profiles, then
// configure_virtual_sinks.
func (a *DbusAudio) ReloadConfigs() {
	if a.LoadProfiles != nil {
		ps := a.LoadProfiles()
		a.C.mu.Lock()
		a.C.Profiles = ps
		a.C.mu.Unlock()
		if a.SetProfiles != nil {
			a.SetProfiles(ps)
		}
	}
	if e := a.Engine(); e != nil {
		a.C.Configure(e)
	} else {
		a.C.NoDevice()
	}
}

// ApplyChannelOutputs: ensure_spatial_eq_links(); ensure_physical_output_links().
func (a *DbusAudio) ApplyChannelOutputs() {
	a.SR.do(func() {
		a.SR.RT.EnsureSpatialEQLinks(nil, nil, nil)
		a.SR.RT.EnsurePhysicalOutputLinks(nil, nil)
	})
}

func (a *DbusAudio) RecreateLoopbacks()       { a.C.RecreateLoopbacks() }
func (a *DbusAudio) RecreateGameMedia()       { a.C.RecreateGameMedia() }
func (a *DbusAudio) RecreateSingle(ch string) { a.C.RecreateSingle(ch) }
func (a *DbusAudio) ResetFilterChainSafeMode() bool {
	return a.C.ResetFilterChainSafeMode()
}

func (a *DbusAudio) ApplySpatialAudio() { a.C.Ops.ApplySpatialAudio(devstate.IsDeviceSet()) }

func (a *DbusAudio) RegenerateHesuvi() bool { return a.C.Ops.RegenerateHesuvi(devstate.IsDeviceSet()) }

func (a *DbusAudio) HealthJSON() string {
	e := a.Engine()
	snap := health.Snapshot{
		DeviceAbsent:     e == nil,
		FilterChainState: a.Ticker.FilterChainState(),
		SettingsFindings: a.C.SettingsFindings(),
	}
	if e != nil {
		snap.Transport = "hidraw"
		snap.IsOnline = func() (bool, error) { return e.Online(), nil }
	}
	return health.HealthJSON(a.Health, snap)
}

func (a *DbusAudio) RepairAudioJSON() string { return a.Health.RepairNow().JSON() }
