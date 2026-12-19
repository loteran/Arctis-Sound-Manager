package core

import (
	"fmt"
	"time"

	"github.com/loteran/arctis-sound-manager/go/internal/devstate"
	"github.com/loteran/arctis-sound-manager/go/internal/health"
	"github.com/loteran/arctis-sound-manager/go/internal/loopback"
	"github.com/loteran/arctis-sound-manager/go/internal/pw"
	"github.com/loteran/arctis-sound-manager/go/internal/svc"
	"github.com/loteran/arctis-sound-manager/go/internal/watchdog"
)

// WatchdogEngine is the watchdog.Engine view of Core.
type WatchdogEngine struct {
	C      *Core
	Health *health.Ticker
	Queue  *AudioQueue
	BT     *BTReconnector
}

var _ watchdog.Engine = (*WatchdogEngine)(nil)

func (w *WatchdogEngine) Stopping() bool {
	w.C.mu.Lock()
	defer w.C.mu.Unlock()
	return w.C.stopping
}
func (w *WatchdogEngine) DeviceSessionID() int    { return w.C.SessionID() }
func (w *WatchdogEngine) Setting(name string) any { return w.C.General.Get(name) }
func (w *WatchdogEngine) IsDeviceOnline() bool {
	c := w.C
	c.mu.Lock()
	p, e := c.profile, c.engine
	c.mu.Unlock()
	if c.gbool("generic_device_mode") && e == nil {
		return devstate.PhysicalOutGame() != ""
	}
	if p == nil || e == nil {
		return false
	}
	return e.Online()
}
func (w *WatchdogEngine) HaveDevice() bool {
	w.C.mu.Lock()
	defer w.C.mu.Unlock()
	return w.C.engine != nil
}
func (w *WatchdogEngine) DeviceIDs() (int64, int64, bool) {
	w.C.mu.Lock()
	defer w.C.mu.Unlock()
	if w.C.engine == nil || w.C.profile == nil {
		return 0, 0, false
	}
	return int64(w.C.profile.VendorID), int64(w.C.engine.ProductID), true
}
func (w *WatchdogEngine) DeviceGeneric() bool {
	w.C.mu.Lock()
	defer w.C.mu.Unlock()
	return w.C.profile != nil && w.C.profile.Generic
}
func (w *WatchdogEngine) DiscoverPhysicalNodes(vid, pid int64, attempts int, delay float64) (string, string, string, error) {
	w.C.mu.Lock()
	p := w.C.profile
	w.C.mu.Unlock()
	if p == nil {
		return "", "", "", fmt.Errorf("no device")
	}
	g, ch, s := w.C.discoverNodes(p, int(pid), attempts, time.Duration(delay*float64(time.Second)))
	return g, ch, s, nil
}
func (w *WatchdogEngine) QueueVolumeRestore(ch []string) { w.C.QueueVolumeRestore(ch) }
func (w *WatchdogEngine) MarkVolumeRestore(ch string) {
	w.C.mu.Lock()
	w.C.volumePending[ch] = VolumeRestoreTicks
	w.C.mu.Unlock()
}
func (w *WatchdogEngine) ProcessVolumeRestore() error { w.C.ProcessVolumeRestore(); return nil }
func (w *WatchdogEngine) AudioHealthTick(ok bool) error {
	if w.Health != nil {
		w.Health.Tick(ok)
	}
	return nil
}
func (w *WatchdogEngine) ApplyOutputBalance() error {
	w.C.Ops.ApplyOutputBalance(w.C.deviceState(), nil)
	return nil
}
func (w *WatchdogEngine) BluetoothTick(now float64) error {
	w.BT.Tick(w.C.Sonar.ChannelOutputs(), func(n string) bool {
		ok, _ := w.PwNodeExists(n)
		return ok
	}, now)
	return nil
}
func (w *WatchdogEngine) PipeWireSocketSignature() (string, error) {
	return loopback.CurrentSocketSignature(loopback.OSEnv{}), nil
}
func (w *WatchdogEngine) ReadStreamerMode() (bool, error) {
	b, _ := w.C.General.Get("streamer_mode").(bool)
	return b, nil
}
func (w *WatchdogEngine) EnsureMaxChannelsPass(data pw.Dump) error {
	return w.C.Sonar.EnsureMaxChannelsPass(data)
}
func (w *WatchdogEngine) ReapplyRoutingOverrides() error {
	w.C.Tools.ReapplyRoutingOverrides(6.0)
	return nil
}
func (w *WatchdogEngine) PwDumpOrNone() (pw.Dump, bool) { return w.C.Tools.PwDumpOrNone() }
func (w *WatchdogEngine) PwNodeExists(name string) (bool, error) {
	return pw.PwNodeExists(name, w.C.Tools.PwDump()), nil
}
func (w *WatchdogEngine) EnsureLoopbackLink(pb, target string, data pw.Dump) (bool, *pw.LinkOutcome, error) {
	ok, out := w.C.Tools.EnsureLoopbackLink(pb, target, data)
	return ok, out, nil
}
func (w *WatchdogEngine) ApplyStreamMix() (bool, error) { return w.C.Sonar.ApplyStreamMix() }
func (w *WatchdogEngine) RestartService(name string, timeoutS float64) error {
	w.C.Svc.Restart(svc.Opts{Timeout: time.Duration(timeoutS * float64(time.Second))}, name)
	return nil
}
func (w *WatchdogEngine) RunAudioAction(fn func() error, timeoutS float64) error {
	return w.Queue.Run(fn, timeoutS)
}
