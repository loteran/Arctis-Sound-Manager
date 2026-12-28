package daemon

import (
	"log/slog"
	"testing"

	"github.com/loteran/arctis-sound-manager/go/internal/device"
	"github.com/loteran/arctis-sound-manager/go/internal/profile"
)

type fakeAudio struct{ teardowns int }

func (f *fakeAudio) Configure(*device.Engine) bool           { return true }
func (f *fakeAudio) Finish(*device.Engine)                   {}
func (f *fakeAudio) StopOLED()                               {}
func (f *fakeAudio) Teardown()                               { f.teardowns++ }
func (f *fakeAudio) NoDevice() bool                          { return false }
func (f *fakeAudio) OnStatusKey(*device.Engine, string, any) {}

// A suspend without a headset must not make the next unplug look like one.
func TestUnplugAfterSuspendWithoutHeadset(t *testing.T) {
	a := &fakeAudio{}
	d := &Daemon{Audio: a, Log: slog.Default()}
	d.PrepareForSleep()
	d.ResumeFromSleep()
	d.mu.Lock()
	d.engine = &device.Engine{Profile: &profile.Profile{}}
	d.mu.Unlock()
	d.detach(false)
	if a.teardowns != 1 {
		t.Errorf("teardowns after the unplug: %d, want 1", a.teardowns)
	}
}
