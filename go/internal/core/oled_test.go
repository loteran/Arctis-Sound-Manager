package core

import (
	"errors"
	"log/slog"
	"path/filepath"
	"sync"
	"syscall"
	"testing"
	"time"

	"github.com/loteran/arctis-sound-manager/go/internal/device"
	"github.com/loteran/arctis-sound-manager/go/internal/general"
	"github.com/loteran/arctis-sound-manager/go/internal/hidraw"
	"github.com/loteran/arctis-sound-manager/go/internal/oled"
	"github.com/loteran/arctis-sound-manager/go/internal/profile"
)

type fakeOLED struct{ calls []string }

func (f *fakeOLED) OnStatusChanged(string, any) { f.calls = append(f.calls, "status") }
func (f *fakeOLED) SetBrightness(int)           { f.calls = append(f.calls, "brightness") }
func (f *fakeOLED) SetCustomDisplay(bool) error { f.calls = append(f.calls, "custom"); return nil }
func (f *fakeOLED) Refresh() error              { f.calls = append(f.calls, "refresh"); return nil }
func (f *fakeOLED) InvalidateWeatherCache()     { f.calls = append(f.calls, "invalidate") }
func (f *fakeOLED) ShowSplash()                 { f.calls = append(f.calls, "splash") }
func (f *fakeOLED) Stop()                       { f.calls = append(f.calls, "stop") }

func TestOLEDStopsOnce(t *testing.T) {
	c, o := New(slog.Default()), &fakeOLED{}
	if c.ShowSplash() {
		t.Error("splash without a screen")
	}
	c.oled = o
	if !c.ShowSplash() {
		t.Error("no splash with a screen")
	}
	c.StopOLED()
	c.StopOLED()
	if len(o.calls) != 2 || o.calls[1] != "stop" {
		t.Errorf("calls: %v", o.calls)
	}
}

func TestOLEDHostErrors(t *testing.T) {
	var gotFeature bool
	err := error(nil)
	h := &oledHost{log: slog.Default(), send: func(_ int, feature bool, _ []byte) error {
		gotFeature = feature
		return err
	}}
	if h.SendReport(4, 3, nil, 0) != nil || !gotFeature {
		t.Error("type 3 is a feature report")
	}
	if h.SendReport(4, 2, nil, 0) != nil || gotFeature {
		t.Error("type 2 is an output report")
	}
	err = hidraw.ErrGone
	if got := h.SendReport(4, 2, nil, 0); !errors.Is(got, oled.ErrNoDevice) {
		t.Errorf("a gone device: %v", got)
	}
}

// A panel that never acknowledges must not keep the headset's other
// commands waiting; a quick or a single timeout is no such panel.
func TestOLEDHostLeavesAnUnacknowledgingPanelAlone(t *testing.T) {
	h := &oledHost{log: slog.Default()}
	h.note(syscall.ETIMEDOUT, 5*time.Second)
	h.note(nil, time.Millisecond)
	h.note(syscall.ETIMEDOUT, 5*time.Second)
	h.note(syscall.ETIMEDOUT, 20*time.Millisecond)
	if h.muted {
		t.Fatal("muted without a streak")
	}
	h.note(syscall.ETIMEDOUT, 5*time.Second)
	h.note(syscall.ETIMEDOUT, 5*time.Second)
	if !h.muted {
		t.Error("not muted after two slow writes in a row")
	}
}

func TestGenericScanPace(t *testing.T) {
	var g genericScan
	want := [2]string{"sink", ""}
	now := time.Unix(1000, 0)
	asked := 0
	for i := 0; i < 150; i++ { // five minutes of passes, output missing
		if g.due(want, false, now) {
			asked++
		}
		now = now.Add(2 * time.Second)
	}
	if asked < 30 || asked > 45 {
		t.Errorf("asked PipeWire %d times in 150 passes", asked)
	}
	g.done = want
	for i := 0; i < 5; i++ {
		if g.due(want, true, now) {
			t.Fatal("asks PipeWire although the channels are built")
		}
	}
	if !g.due([2]string{"other", ""}, true, now) {
		t.Error("a new output in the settings is not looked up")
	}
}

type noSafeMode struct{ Sonar }

func (noSafeMode) SafeModeArmed() (bool, error) { return false, nil }

// From the bundled profile to the reports on the wire: brightness and splash
// at start, the screen handed back at the end.
func TestScreenReportsReachTheDevice(t *testing.T) {
	t.Setenv("HOME", t.TempDir())
	t.Setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/nonexistent")
	p, err := profile.LoadFile(filepath.Join("../../../src/arctis_sound_manager/devices", "arctis_nova_pro_wired.yaml"))
	if err != nil {
		t.Fatal(err)
	}
	cfg, err := oled.ForProfile(p)
	if err != nil || cfg == nil {
		t.Fatalf("config %v, %v", cfg, err)
	}
	c := New(slog.Default())
	c.Sonar = noSafeMode{}
	c.General = general.Load(slog.Default(), func(string) bool { return true })
	var mu sync.Mutex
	var features, outputs [][]byte
	host := &oledHost{c: c, e: &device.Engine{Profile: p}, log: c.Log, send: func(iface int, feature bool, data []byte) error {
		mu.Lock()
		defer mu.Unlock()
		if iface != 4 {
			t.Errorf("report on interface %d", iface)
		}
		if feature {
			features = append(features, data)
		} else {
			outputs = append(outputs, data)
		}
		return nil
	}}
	o, err := c.startScreen(host, cfg, nil)
	if err != nil {
		t.Fatal(err)
	}
	o.Stop()
	mu.Lock()
	defer mu.Unlock()
	if len(features) == 0 || features[0][0] != 0x06 || features[0][1] != oled.CmdScreen {
		t.Errorf("no splash frame: %d feature reports", len(features))
	}
	if len(outputs) < 2 || outputs[0][1] != oled.CmdBrightness || outputs[len(outputs)-1][1] != oled.CmdReturnUI {
		t.Errorf("%d output reports, want brightness first and return-to-UI last", len(outputs))
	}
}
