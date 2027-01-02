package core

import (
	"errors"
	"fmt"
	"log/slog"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"sync"
	"syscall"
	"time"

	"github.com/loteran/arctis-sound-manager/go/internal/device"
	"github.com/loteran/arctis-sound-manager/go/internal/hidraw"
	"github.com/loteran/arctis-sound-manager/go/internal/oled"
	"github.com/loteran/arctis-sound-manager/go/internal/session"
)

func (c *Core) currentOLED() OLED {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.oled
}

// StopOLED stops the display and gives it back to the firmware; it has to
// run while the headset's handle is still open.
func (c *Core) StopOLED() {
	c.mu.Lock()
	o := c.oled
	c.oled = nil
	c.mu.Unlock()
	if o != nil {
		o.Stop()
	}
}

// OLEDSettingChanged puts an oled_* or weather_* general setting on the
// screen at once (#172).
func (c *Core) OLEDSettingChanged(name string) {
	o := c.currentOLED()
	if o == nil {
		return
	}
	var err error
	switch {
	case name == "oled_brightness":
		o.SetBrightness(c.gint(name))
	case name == "oled_custom_display":
		err = o.SetCustomDisplay(c.gbool(name))
	case strings.HasPrefix(name, "weather_"):
		o.InvalidateWeatherCache()
		err = o.Refresh()
	default:
		err = o.Refresh()
	}
	if err != nil {
		c.Log.Warn(fmt.Sprintf("OLED: could not apply %s: %v", name, err))
	}
}

// ShowSplash is D-Bus ShowSplash; false without a screen.
func (c *Core) ShowSplash() bool {
	o := c.currentOLED()
	if o != nil {
		o.ShowSplash()
	}
	return o != nil
}

// StartOLED is the NewOLED of the daemon: the display manager of a headset
// with a screen, nil for the others. weather is shared by every attach.
func (c *Core) StartOLED(e *device.Engine, weather *oled.WeatherService) (OLED, error) {
	cfg, err := oled.ForProfile(e.Profile)
	if err != nil || cfg == nil {
		return nil, err
	}
	return c.startScreen(&oledHost{c: c, e: e, log: c.Log, send: e.SendReport}, cfg, weather)
}

func (c *Core) startScreen(host *oledHost, cfg *oled.Config, weather *oled.WeatherService) (OLED, error) {
	m, err := oled.NewManager(host, c.General, session.New(session.NewDBusCaller(c.Log), c.Log), cfg, weather, c.Log)
	if err != nil {
		return nil, err
	}
	s := &oledScreen{Manager: m, started: make(chan struct{})}
	// Drawing the splash can wait seconds on a panel that does not
	// acknowledge; the audio setup does not wait for it.
	go func() {
		defer close(s.started)
		m.Start()
	}()
	return s, nil
}

// oledScreen is a Manager started in the background.
type oledScreen struct {
	*oled.Manager
	started chan struct{}
}

func (s *oledScreen) Stop() {
	<-s.started
	s.Manager.Stop()
}

const (
	// A write the panel leaves unacknowledged holds the headset's control
	// channel until the kernel gives up (5 s); there is no shorter timeout
	// through hidraw. A panel that never acknowledges (the wired GameDAC,
	// #197) would keep every other command waiting, so it is left alone.
	oledSlowWrite  = time.Second
	oledSlowStreak = 2
)

// oledHost is what the display manager needs from the daemon.
type oledHost struct {
	c    *Core
	e    *device.Engine
	log  *slog.Logger
	send func(iface int, feature bool, data []byte) error

	mu    sync.Mutex
	slow  int
	muted bool
}

func (h *oledHost) SendReport(iface, reportType int, data []byte, _ time.Duration) error {
	h.mu.Lock()
	muted := h.muted
	h.mu.Unlock()
	if muted {
		return oled.ErrNoDevice
	}
	start := time.Now()
	err := h.send(iface, reportType == 3, data)
	h.note(err, time.Since(start))
	if errors.Is(err, hidraw.ErrGone) {
		return oled.ErrNoDevice
	}
	return err
}

func (h *oledHost) note(err error, took time.Duration) {
	h.mu.Lock()
	defer h.mu.Unlock()
	if !errors.Is(err, syscall.ETIMEDOUT) || took < oledSlowWrite {
		h.slow = 0
		return
	}
	if h.slow++; h.slow >= oledSlowStreak && !h.muted {
		h.muted = true
		h.log.Warn("OLED: the screen does not acknowledge what it is sent, which blocks the headset's " +
			"other commands — leaving the screen alone until the headset is reconnected")
	}
}

// DeviceID: one manager drives one attached device.
func (h *oledHost) DeviceID() uint64 { return 1 }

func (h *oledHost) ParsedStatus() (map[string]any, bool) {
	st := h.e.Status()
	return st, len(st) > 0
}

func (h *oledHost) ActiveProfileName() string {
	if b, err := os.ReadFile(asmConfig(".active_profile")); err == nil {
		if name := strings.TrimSpace(string(b)); name != "" {
			return name
		}
	}
	if h.e.Profile.Name != "" {
		return h.e.Profile.Name
	}
	return "Unknown"
}

func (h *oledHost) PlayingChannels() []string {
	playing, ok := h.c.Tools.PlayingChannels(nil)
	if !ok {
		return nil
	}
	out := make([]string, 0, len(playing))
	for ch, on := range playing {
		if on {
			out = append(out, ch)
		}
	}
	sort.Strings(out)
	return out
}

func (h *oledHost) HardwareEqActive() bool {
	return h.e.Profile.HasHardwareEq() && !h.c.EQModeIsSonar()
}

func (h *oledHost) SonarPreset(channel string) string {
	b, err := os.ReadFile(asmConfig(".sonar_preset_" + channel))
	if err != nil {
		return "Flat"
	}
	return strings.TrimSpace(string(b))
}

func asmConfig(name string) string {
	home, _ := os.UserHomeDir()
	return filepath.Join(home, ".config", "arctis_manager", name)
}
