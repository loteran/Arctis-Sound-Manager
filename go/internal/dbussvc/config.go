package dbussvc

import (
	"time"

	"github.com/godbus/dbus/v5"
	"github.com/godbus/dbus/v5/introspect"
)

const (
	configIface = BusName + ".Config"
	configPath  = basePath + "/Config"
)

// Audio is the CoreEngine surface behind the Config interface and the
// Status health methods.
type Audio interface {
	ReloadConfigs()
	ApplyChannelOutputs()
	RecreateLoopbacks()
	RecreateGameMedia()
	RecreateSingle(channel string)
	ResetFilterChainSafeMode() bool
	ApplySpatialAudio()
	RegenerateHesuvi() bool
	// HealthJSON is audio_health_json().
	HealthJSON() string
	// RepairAudioJSON is json.dumps(health.repair_now()) (or the failure dict).
	RepairAudioJSON() string
}

type configObj struct{ a Audio }

func (c configObj) ReloadConfigs() (bool, *dbus.Error) { c.a.ReloadConfigs(); return true, nil }
func (c configObj) ApplyChannelOutputs() (bool, *dbus.Error) {
	c.a.ApplyChannelOutputs()
	return true, nil
}
func (c configObj) RecreateLoopbacks() (bool, *dbus.Error) { c.a.RecreateLoopbacks(); return true, nil }
func (c configObj) RecreateLoopbacksGameMedia() (bool, *dbus.Error) {
	c.a.RecreateGameMedia()
	return true, nil
}
func (c configObj) RecreateLoopbackSingle(channel string) (bool, *dbus.Error) {
	c.a.RecreateSingle(channel)
	return true, nil
}
func (c configObj) ResetFilterChainSafeMode() (bool, *dbus.Error) {
	return c.a.ResetFilterChainSafeMode(), nil
}
func (c configObj) ApplySpatialAudio() (bool, *dbus.Error) { c.a.ApplySpatialAudio(); return true, nil }
func (c configObj) RegenerateHesuvi() (bool, *dbus.Error)  { return c.a.RegenerateHesuvi(), nil }

type healthObj struct{ a Audio }

func (h healthObj) GetHealth() (string, *dbus.Error)   { return h.a.HealthJSON(), nil }
func (h healthObj) RepairAudio() (string, *dbus.Error) { return h.a.RepairAudioJSON(), nil }

// exportAudio adds the Config interface and the Status health methods, and
// starts the HealthChanged watcher (_watch_health: 1 s diff).
func exportAudio(conn *dbus.Conn, a Audio, st statusObj, stop <-chan struct{}) error {
	co := configObj{a}
	if err := conn.Export(co, configPath, configIface); err != nil {
		return err
	}
	conn.Export(introspect.NewIntrospectable(&introspect.Node{
		Name:       configPath,
		Interfaces: []introspect.Interface{introspect.IntrospectData, {Name: configIface, Methods: introspect.Methods(co)}},
	}), configPath, "org.freedesktop.DBus.Introspectable")
	go func() {
		last, first := "", true
		t := time.NewTicker(time.Second)
		defer t.Stop()
		for {
			cur := a.HealthJSON()
			if first || cur != last {
				if !first {
					conn.Emit(statusPath, statusIface+".HealthChanged", cur)
				}
				last, first = cur, false
			}
			select {
			case <-stop:
				return
			case <-t.C:
			}
		}
	}()
	return nil
}
