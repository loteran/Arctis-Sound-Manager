package oled

import (
	"errors"
	"fmt"
	"io"
	"log/slog"
	"strings"
	"sync"
	"syscall"
	"time"

	"github.com/loteran/arctis-sound-manager/go/internal/pyfmt"
)

// Host is what the OLED manager needs from the daemon (CoreEngine in
// Python). Every method must be safe to call from several goroutines.
type Host interface {
	// SendReport sends one OLED report on HID interface iface. reportType
	// is the SET_REPORT type: 3 (Feature: hidraw HIDIOCSFEATURE) or 2
	// (Output: hidraw write). data is the packet as built — report id first
	// except on unnumbered (report id 0) devices; framing it for the
	// transport is the host's job, as are serialising it with the other
	// writes to the device (core._usb_write_lock) and the wValue
	// (reportType<<8 | report id) on a control-transfer path. timeout is
	// how long to wait for the acknowledgement where the transport has one.
	// Errors: ErrNoDevice when no device is attached; otherwise an error
	// wrapping the OS errno (syscall.Errno) — ETIMEDOUT means "sent but not
	// acknowledged", EBUSY feeds the busy circuit breaker.
	SendReport(iface, reportType int, data []byte, timeout time.Duration) error
	// DeviceID identifies the attached USB device (0 = none); a change
	// resets the busy circuit breaker (id(core.usb_device)).
	DeviceID() uint64
	// ParsedStatus is config.parsed_status(core.device_status,
	// device_config): status key -> parsed value (int, float64, string,
	// ...). ok is false while the device has reported no status yet
	// (core.device_status is None).
	ParsedStatus() (status map[string]any, ok bool)
	// ActiveProfileName is profile_manager.active_profile_name(), else the
	// device's name, else "Unknown".
	ActiveProfileName() string
	// PlayingChannels is pw_utils.playing_channels(): the ASM channels
	// ("game", "chat", ...) an app plays into; nil when unknown.
	PlayingChannels() []string
	// HardwareEqActive is core.has_hardware_eq() and not
	// core._read_eq_mode_is_sonar(): the headset's own EQ plays.
	HardwareEqActive() bool
	// SonarPreset is oled_manager._active_eq_preset(channel): the stripped
	// contents of ~/.config/arctis_manager/.sonar_preset_<channel>, or
	// "Flat" when the file does not exist.
	SonarPreset(channel string) string
}

// Settings is the live general settings (*general.Settings).
type Settings interface {
	Get(name string) any
}

// Session is the desktop session (*session.DesktopSession).
type Session interface {
	NowPlaying() string
	UserAway() bool
	Close()
}

// ErrNoDevice is SendReport's answer when no device is attached.
var ErrNoDevice = errors.New("oled: no device")

// Timings from oled_manager.py.
const (
	RefreshInterval          = 5 * time.Second
	SplashDuration           = 3 * time.Second
	scrollPauseTop           = 5 * time.Second
	scrollPauseBottom        = 3 * time.Second
	scrollVerticalDeadzonePx = 3
	eqScrollPauseStart       = 2 * time.Second
	eqScrollPauseEnd         = 2 * time.Second
	busyFailThreshold        = 3
	busySuspend              = 60 * time.Second
	SendTimeout              = 250 * time.Millisecond
	SendTimeoutUnacked       = 20 * time.Millisecond
	unackedStreak            = 2
	burnInInterval           = 60 * time.Second
	awayWake                 = 30 * time.Second
	idleWait                 = 500 * time.Millisecond
	reportTypeFeature        = 0x03
	reportTypeOutput         = 0x02
	maxSendAttempts          = 5
)

var wheelKeys = map[string]bool{"station_volume": true, "chat_mix": true, "media_mix": true}

var burnInPositions = [][2]int{{0, 0}, {1, 0}, {1, 1}, {0, 1}, {-1, 1}, {-1, 0}, {-1, -1}, {0, -1}, {1, -1}}

// eqChannelPriority: which channel's EQ the "eq" line shows when several play.
var eqChannelPriority = []string{"game", "media", "aux", "output", "chat"}

// speedToInterval: scroll speed (1-5) -> time per 1 px step.
var speedToInterval = map[int]time.Duration{1: 800 * time.Millisecond, 2: 400 * time.Millisecond,
	3: 200 * time.Millisecond, 4: 100 * time.Millisecond, 5: 50 * time.Millisecond}

func interval(speed int) time.Duration {
	if d, ok := speedToInterval[speed]; ok {
		return d
	}
	return 200 * time.Millisecond
}

// event is threading.Event.
type event struct {
	mu sync.Mutex
	ch chan struct{}
}

func newEvent() *event { return &event{ch: make(chan struct{})} }

func (e *event) Set() {
	e.mu.Lock()
	defer e.mu.Unlock()
	select {
	case <-e.ch:
	default:
		close(e.ch)
	}
}

func (e *event) Clear() {
	e.mu.Lock()
	defer e.mu.Unlock()
	select {
	case <-e.ch:
		e.ch = make(chan struct{})
	default:
	}
}

func (e *event) IsSet() bool {
	select {
	case <-e.C():
		return true
	default:
		return false
	}
}

func (e *event) C() <-chan struct{} {
	e.mu.Lock()
	defer e.mu.Unlock()
	return e.ch
}

// Manager is oled_manager.OledManager: it draws the status screen, keeps the
// panel awake or dark, and runs the vertical and horizontal marquees.
type Manager struct {
	host     Host
	settings Settings
	session  Session
	log      *slog.Logger
	// Now is the wall clock (datetime.now()); Mono the monotonic one used
	// for the preamble. Tests replace them.
	Now   func() time.Time
	Sleep func(time.Duration)

	iface           int
	reportID        int
	frameReportType int
	reloadOnExit    bool
	keepalive       bool
	protocol        Protocol
	renderer        *Renderer
	weather         *WeatherService

	stop       *event
	resetV     *event
	resetEq    *event
	resetProf  *event
	resetChat  *event
	resetMedia *event
	wakePend   *event
	wg         sync.WaitGroup
	running    bool

	mu                  sync.Mutex // the state below
	frameMu             sync.Mutex // one frame / control sequence at a time
	preambleMu          sync.Mutex
	handedBack          bool
	brightnessSent      *int
	currentImage        *Canvas
	headerH             int
	blink               bool
	lastUpdate          time.Time
	screenOff           bool
	offForAway          bool
	scrollOffset        int
	eqScrollOffset      int
	profileScrollOffset int
	eqChatScrollOffset  int
	mediaScrollOffset   int
	eqChannel           string
	lastParams          *RenderParams
	burnInStep          int
	burnInX, burnInY    int
	burnInLast          time.Time
	splashUntil         time.Time
	nowPlaying          string
	wheelSeen           map[string]any
	preambleAt          time.Time
	sendTimeout         time.Duration
	unacked             int
	frameFailStreak     int
	suspendUntil        time.Time
	lastSendErrno       syscall.Errno // 0 = None
	lastDeviceID        uint64
}

// NewManager is OledManager(core). cfg is the profile's oled block (nil
// for none: Nova Pro Wireless defaults). weather may be nil for a default
// service (real HTTP).
func NewManager(host Host, settings Settings, session Session, cfg *Config, weather *WeatherService, log *slog.Logger) (*Manager, error) {
	if log == nil {
		log = slog.New(slog.NewTextHandler(io.Discard, nil))
	}
	proto, err := NewProtocol(cfg)
	if err != nil {
		return nil, err
	}
	c := DefaultConfig()
	if cfg != nil {
		c = *cfg
	} else {
		c.Keepalive, c.ReloadOnExit = true, false
	}
	if weather == nil {
		weather = NewWeatherService(log)
	}
	m := &Manager{
		host: host, settings: settings, session: session, log: log,
		Now: time.Now, Sleep: time.Sleep,
		iface: c.Interface, reportID: c.ReportID, frameReportType: (c.WValue >> 8) & 0xFF,
		reloadOnExit: c.ReloadOnExit, keepalive: c.Keepalive,
		protocol: proto, renderer: NewRenderer(c.Width, c.Height), weather: weather,
		stop: newEvent(), resetV: newEvent(), resetEq: newEvent(), resetProf: newEvent(),
		resetChat: newEvent(), resetMedia: newEvent(), wakePend: newEvent(),
		eqChannel: "game", wheelSeen: map[string]any{}, sendTimeout: SendTimeout,
		lastDeviceID: host.DeviceID(),
	}
	return m, nil
}

// Protocol is the manager's report builder.
func (m *Manager) Protocol() Protocol { return m.protocol }

// Renderer is the manager's renderer.
func (m *Manager) Renderer() *Renderer { return m.renderer }

// ── settings ────────────────────────────────────────────────────────────

func (m *Manager) gsBool(name string) bool { return truthy(m.settings.Get(name)) }

func (m *Manager) gsInt(name string) int {
	n, _ := anyInt(m.settings.Get(name))
	return n
}

func (m *Manager) gsStr(name string) string {
	s, _ := m.settings.Get(name).(string)
	return s
}

func anyInt(v any) (int, bool) {
	switch x := v.(type) {
	case int:
		return x, true
	case int64:
		return int(x), true
	case float64:
		return int(x), true
	case bool:
		if x {
			return 1, true
		}
		return 0, true
	case string:
		return pyfmt.Int(x)
	}
	return 0, false
}

// pyStrValue is str(v) for a parsed status value.
func pyStrValue(v any) string {
	switch x := v.(type) {
	case string:
		return x
	case nil:
		return "None"
	case float64:
		return pyfmt.Float(x)
	case bool:
		if x {
			return "True"
		}
		return "False"
	}
	return fmt.Sprint(v)
}

// ── lifecycle ───────────────────────────────────────────────────────────

// Start is OledManager.start: the refresh and marquee goroutines, the
// brightness, and the splash.
func (m *Manager) Start() {
	m.mu.Lock()
	if m.running {
		m.mu.Unlock()
		return
	}
	m.running = true
	m.stop.Clear()
	m.resetV.Clear()
	m.lastUpdate = m.Now()
	m.screenOff = false
	m.scrollOffset = 0
	m.mu.Unlock()
	for _, f := range []func(){m.refreshLoop, m.scrollLoop, m.eqScrollLoop, m.profileScrollLoop, m.eqChatScrollLoop, m.mediaScrollLoop} {
		m.wg.Add(1)
		go func() {
			defer m.wg.Done()
			// The screen is decoration: never let it take the daemon down.
			defer func() {
				if r := recover(); r != nil {
					m.log.Error(fmt.Sprintf("OLED loop ended: %v", r))
				}
			}()
			f()
		}()
	}
	m.SetBrightness(m.gsInt("oled_brightness"))
	m.showSplash()
	m.log.Info(fmt.Sprintf("OledManager started (interval=%.1fs)", RefreshInterval.Seconds()))
}

// Stop is OledManager.stop: goroutines joined (2 s at most), the screen
// handed back when the profile asks for it, the session closed.
func (m *Manager) Stop() {
	m.mu.Lock()
	wasRunning := m.running
	m.running = false
	m.mu.Unlock()
	m.stop.Set()
	done := make(chan struct{})
	go func() { m.wg.Wait(); close(done) }()
	select {
	case <-done:
	case <-time.After(2 * time.Second):
	}
	if wasRunning && m.reloadOnExit {
		m.handBackScreen()
	}
	if m.session != nil {
		m.session.Close()
	}
	m.log.Info("OledManager stopped")
}

// ShowSplash draws the splash again (D-Bus ShowSplash).
func (m *Manager) ShowSplash() { m.showSplash() }

func (m *Manager) showSplash() {
	if !m.gsBool("oled_custom_display") {
		return
	}
	m.mu.Lock()
	m.splashUntil = m.Now().Add(SplashDuration)
	m.mu.Unlock()
	frame := m.renderer.RenderSplashImage()
	packets := m.protocol.BuildFramePackets(frame, m.protocol.DisplayWidth(), m.protocol.DisplayHeight())
	m.frameMu.Lock()
	defer m.frameMu.Unlock()
	m.takeScreen()
	for _, p := range packets {
		m.sendPacket(p, false)
	}
}

// SetBrightness is set_brightness.
func (m *Manager) SetBrightness(level int) {
	m.sendPacket(m.protocol.BuildBrightnessPacket(level), true)
	m.mu.Lock()
	l := level
	m.brightnessSent = &l
	m.mu.Unlock()
}

func (m *Manager) keepBrightness(level int) {
	m.mu.Lock()
	need := m.keepalive || m.brightnessSent == nil || *m.brightnessSent != level
	m.mu.Unlock()
	if need {
		m.SetBrightness(level)
	}
}

func (m *Manager) goDark() {
	if m.protocol.CanGoDark() {
		m.sendPacket(m.protocol.BuildBrightnessPacket(0), true)
		return
	}
	m.frameMu.Lock()
	defer m.frameMu.Unlock()
	m.takeScreen()
	for _, p := range m.protocol.BuildBlankFramePackets() {
		m.sendPacket(p, false)
	}
}

func (m *Manager) takeScreen() {
	m.mu.Lock()
	m.handedBack = false
	m.mu.Unlock()
	preamble := m.protocol.BuildPreamblePackets()
	if len(preamble) == 0 {
		return
	}
	refresh, gap := m.protocol.PreambleTiming()
	m.preambleMu.Lock()
	defer m.preambleMu.Unlock()
	now := time.Now()
	if !m.preambleAt.IsZero() && now.Sub(m.preambleAt) < refresh {
		return
	}
	for _, p := range preamble {
		m.sendPacket(p, true)
		m.Sleep(gap)
	}
	m.preambleAt = time.Now()
}

func (m *Manager) handBackScreen() {
	m.sendPacket(m.protocol.BuildReturnToUIPacket(), true)
	m.mu.Lock()
	m.handedBack = true
	m.mu.Unlock()
	m.preambleMu.Lock()
	m.preambleAt = time.Time{}
	m.preambleMu.Unlock()
}

// SetCustomDisplay is set_custom_display.
func (m *Manager) SetCustomDisplay(enabled bool) error {
	if !enabled {
		m.handBackScreen()
		return nil
	}
	m.resetScroll()
	return m.UpdateDisplay(true)
}

// Refresh is refresh(): redraw now from the current settings; a no-op
// while Custom Display is off.
func (m *Manager) Refresh() error {
	if !m.gsBool("oled_custom_display") {
		return nil
	}
	m.resetScroll()
	return m.UpdateDisplay(true)
}

// InvalidateWeatherCache is invalidate_weather_cache.
func (m *Manager) InvalidateWeatherCache() { m.weather.Invalidate() }

func (m *Manager) resetScroll() {
	m.mu.Lock()
	m.scrollOffset, m.eqScrollOffset, m.profileScrollOffset = 0, 0, 0
	m.eqChatScrollOffset, m.mediaScrollOffset = 0, 0
	m.mu.Unlock()
	for _, e := range []*event{m.resetV, m.resetEq, m.resetProf, m.resetChat, m.resetMedia} {
		e.Set()
	}
}

// ── drawing ─────────────────────────────────────────────────────────────

// normalizePower is power_status.normalize_power_value: "on", "off" or
// "unknown".
func normalizePower(v any) string {
	s, ok := v.(string)
	if !ok {
		return "unknown"
	}
	switch strings.ToLower(pyfmt.Strip(s)) {
	case "off", "offline":
		return "off"
	case "on", "online", "cable_charging":
		return "on"
	}
	return "unknown"
}

func get(m map[string]any, k string, def any) any {
	if v, ok := m[k]; ok {
		return v
	}
	return def
}

// RenderParams builds update_display's render arguments from the device,
// the settings and the session (without the scroll offsets). It also
// advances the blink and follows the listened channel, like Python.
func (m *Manager) buildParams(parsed map[string]any) (RenderParams, error) {
	powerRaw := get(parsed, "headset_power_status", nil)
	battery, ok := anyInt(get(parsed, "headset_battery_charge", -1))
	if !ok {
		return RenderParams{}, fmt.Errorf("invalid literal for int(): %s", pyfmt.Repr(parsed["headset_battery_charge"]))
	}
	power := normalizePower(powerRaw)
	ps, _ := powerRaw.(string)
	charging := strings.ToLower(pyfmt.Strip(ps)) == "cable_charging"
	connected := power != "off"
	hasBattery := battery >= 0
	spare, ok := anyInt(get(parsed, "charge_slot_battery_charge", -1))
	if !ok {
		spare = -1
	}
	ancMode := ""
	if connected {
		ancMode, _ = parsed["noise_cancelling"].(string)
	}
	activeProfile := m.host.ActiveProfileName()

	m.mu.Lock()
	m.blink = !m.blink
	blink := m.blink
	m.mu.Unlock()
	ch := m.listenedEqChannel()
	m.mu.Lock()
	if ch != m.eqChannel {
		m.eqChannel = ch
		m.eqScrollOffset = 0
		m.mu.Unlock()
		m.resetEq.Set()
	} else {
		m.mu.Unlock()
	}
	eqLabel, eqPreset := m.displayedEq(ch)

	now := m.Now()
	var timeStr string
	if m.gsBool("oled_time_24h") {
		timeStr = now.Format("15:04")
	} else {
		timeStr = strings.TrimLeft(now.Format("03:04 PM"), "0")
	}
	micStatus := pyStrValue(get(parsed, "mic_status", ""))
	hw := m.host.HardwareEqActive()
	eqChat, eqMode := "", "custom"
	if !hw {
		eqChat, eqMode = m.host.SonarPreset("chat"), "sonar"
	}
	showMedia := m.gsBool("oled_show_media")
	nowPlaying := ""
	if showMedia && m.session != nil {
		nowPlaying = m.session.NowPlaying()
	}
	m.mu.Lock()
	if nowPlaying != m.nowPlaying {
		m.nowPlaying = nowPlaying
		m.mediaScrollOffset = 0
		m.mu.Unlock()
		m.resetMedia.Set()
	} else {
		m.mu.Unlock()
	}
	var weather *WeatherData
	lat, lon := m.settings.Get("weather_lat"), m.settings.Get("weather_lon")
	if m.gsBool("weather_enabled") && truthy(lat) && truthy(lon) {
		city := m.gsStr("weather_city_display")
		if city == "" {
			city = m.gsStr("weather_location")
		}
		weather = m.weather.Get(lat, lon, m.gsStr("weather_units"), city)
	}
	var order []string
	if l, ok := m.settings.Get("oled_display_order").([]any); ok {
		order = make([]string, 0, len(l))
		for _, x := range l {
			if s, ok := x.(string); ok {
				order = append(order, s)
			}
		}
	} else if l, ok := m.settings.Get("oled_display_order").([]string); ok {
		order = append([]string{}, l...)
	}
	if order == nil {
		order = []string{}
	}
	p := RenderParams{
		BatteryPercent: battery, Charging: charging, Connected: connected,
		TimeStr: timeStr, ActiveProfile: activeProfile, BlinkState: blink,
		EqPreset: eqPreset, EqLabel: eqLabel, Weather: weather,
		ShowTime:        m.gsBool("oled_show_time"),
		ShowBattery:     m.gsBool("oled_show_battery") && (hasBattery || power == "off"),
		ShowProfile:     m.gsBool("oled_show_profile"),
		ShowEq:          m.gsBool("oled_show_eq"),
		ShowMicStatus:   m.gsBool("oled_show_mic_status"),
		ShowSonarMode:   m.gsBool("oled_show_sonar_mode"),
		ShowEqChat:      m.gsBool("oled_show_eq_chat"),
		ShowWeatherCity: m.gsBool("oled_show_weather_city"),
		MicStatus:       micStatus, EqMode: eqMode, EqChatPreset: eqChat,
		ShowMedia: showMedia, NowPlaying: nowPlaying,
		ShowSpareBattery: m.gsBool("oled_show_spare_battery"), SpareBatteryPercent: spare,
		ShowAnc: m.gsBool("oled_show_anc"), AncMode: ancMode,
		DisplayOrder: order,
		FontSizes: map[string]int{
			"time": m.gsInt("oled_font_time"), "battery": m.gsInt("oled_font_battery"),
			"mic": m.gsInt("oled_font_mic"), "profile": m.gsInt("oled_font_profile"),
			"eq": m.gsInt("oled_font_eq"), "eq_chat": m.gsInt("oled_font_eq_chat"),
			"media": m.gsInt("oled_font_media"), "spare_battery": m.gsInt("oled_font_spare_battery"),
			"anc": m.gsInt("oled_font_anc"), "sonar_mode": m.gsInt("oled_font_sonar_mode"),
			"weather_temp": m.gsInt("oled_font_weather_temp"),
		},
	}
	return p, nil
}

// UpdateDisplay is update_display: render the status screen and send it.
// activity = a user action (wakes the panel, restarts the marquees).
func (m *Manager) UpdateDisplay(activity bool) error {
	m.mu.Lock()
	splash := m.Now().Before(m.splashUntil)
	m.mu.Unlock()
	if splash {
		return nil
	}
	parsed, ok := m.host.ParsedStatus()
	if !ok {
		return nil
	}
	if activity {
		m.mu.Lock()
		wake := m.screenOff
		if wake {
			m.screenOff, m.offForAway = false, false
		}
		m.mu.Unlock()
		if wake {
			m.SetBrightness(m.gsInt("oled_brightness"))
		}
		m.mu.Lock()
		m.lastUpdate = m.Now()
		m.mu.Unlock()
	}
	p, err := m.buildParams(parsed)
	if err != nil {
		return err
	}
	m.mu.Lock()
	m.lastParams = &p
	m.mu.Unlock()
	m.rerender()
	if activity {
		m.resetScroll()
	}
	m.sendCurrentFrame()
	return nil
}

// rerender draws lastParams with the current marquee offsets.
func (m *Manager) rerender() bool {
	m.mu.Lock()
	if m.lastParams == nil {
		m.mu.Unlock()
		return false
	}
	p := *m.lastParams
	p.EqScrollOffset, p.ProfileScrollOffset = m.eqScrollOffset, m.profileScrollOffset
	p.EqChatScrollOffset, p.MediaScrollOffset = m.eqChatScrollOffset, m.mediaScrollOffset
	m.mu.Unlock()
	img, h := m.renderer.RenderStatusImage(p)
	m.mu.Lock()
	m.currentImage, m.headerH = img, h
	m.mu.Unlock()
	return true
}

func (m *Manager) updateScrollFrame() {
	if m.rerender() {
		m.sendCurrentFrame()
	}
}

func (m *Manager) checkDeviceReattached() {
	id := m.host.DeviceID()
	m.mu.Lock()
	defer m.mu.Unlock()
	if id != m.lastDeviceID {
		m.lastDeviceID = id
		m.frameFailStreak = 0
		m.suspendUntil = time.Time{}
	}
}

// CurrentFrame is the frame _send_current_frame would send now (nil before
// the first render).
func (m *Manager) CurrentFrame() []byte {
	m.mu.Lock()
	defer m.mu.Unlock()
	if m.currentImage == nil {
		return nil
	}
	return m.renderer.CropFrame(m.currentImage, m.scrollOffset+m.burnInY, m.headerH, m.burnInX)
}

func (m *Manager) sendCurrentFrame() {
	m.mu.Lock()
	away := m.offForAway
	m.mu.Unlock()
	if away {
		return
	}
	m.checkDeviceReattached()
	now := m.Now()
	m.mu.Lock()
	suspended := now.Before(m.suspendUntil)
	m.mu.Unlock()
	if suspended {
		m.log.Debug("OLED frame skipped: suspended (interface busy)")
		return
	}
	frame := m.CurrentFrame()
	if frame == nil {
		return
	}
	packets := m.protocol.BuildFramePackets(frame, m.protocol.DisplayWidth(), m.protocol.DisplayHeight())
	m.frameMu.Lock()
	m.takeScreen()
	ok := true
	for _, p := range packets {
		if !m.sendPacket(p, false) {
			ok = false
		}
	}
	m.frameMu.Unlock()
	m.mu.Lock()
	defer m.mu.Unlock()
	if ok {
		m.frameFailStreak = 0
		return
	}
	if m.lastSendErrno == syscall.EBUSY {
		m.frameFailStreak++
	} else {
		m.frameFailStreak = 0
	}
	if m.frameFailStreak >= busyFailThreshold {
		m.suspendUntil = now.Add(busySuspend)
		m.frameFailStreak = 0
		m.log.Warn("OLED suspended for 60s: interface busy — likely another process or container USB passthrough")
	}
}

func (m *Manager) onAcknowledged() {
	m.mu.Lock()
	defer m.mu.Unlock()
	m.unacked = 0
	if m.sendTimeout != SendTimeout {
		m.log.Info(fmt.Sprintf("OLED: the panel acknowledged a write — waiting %d ms again", SendTimeout.Milliseconds()))
		m.sendTimeout = SendTimeout
	}
}

func (m *Manager) onUnacknowledged() {
	m.mu.Lock()
	defer m.mu.Unlock()
	m.unacked++
	if m.unacked < unackedStreak || m.sendTimeout == SendTimeoutUnacked {
		return
	}
	m.log.Info(fmt.Sprintf("OLED: %d writes in a row drew without acknowledging — dropping the send timeout to %d ms so both halves of the panel land together",
		m.unacked, SendTimeoutUnacked.Milliseconds()))
	m.sendTimeout = SendTimeoutUnacked
}

// sendPacket is _send_oled_packet: control packets go as Output reports,
// frames as the profile's wvalue type; five attempts with a growing pause;
// an unacknowledged (ETIMEDOUT) write counts as delivered.
func (m *Manager) sendPacket(packet []byte, control bool) bool {
	rt := m.frameReportType
	if control {
		rt = reportTypeOutput
	}
	var lastErr error
	for attempt := 0; attempt < maxSendAttempts; attempt++ {
		m.mu.Lock()
		timeout := m.sendTimeout
		m.mu.Unlock()
		err := m.host.SendReport(m.iface, rt, packet, timeout)
		if err == nil {
			m.onAcknowledged()
			return true
		}
		if errors.Is(err, ErrNoDevice) {
			m.mu.Lock()
			m.lastSendErrno = 0
			m.mu.Unlock()
			return false
		}
		lastErr = err
		if errors.Is(err, syscall.ETIMEDOUT) {
			m.log.Debug("OLED write not acknowledged (errno 110) — treating as sent, the panel draws it anyway")
			m.onUnacknowledged()
			return true
		}
		if attempt+1 < maxSendAttempts {
			m.Sleep(time.Duration(min((attempt+1)*(attempt+1), 50)) * time.Millisecond)
		}
	}
	var errno syscall.Errno
	errors.As(lastErr, &errno)
	m.mu.Lock()
	m.lastSendErrno = errno
	m.mu.Unlock()
	m.log.Debug(fmt.Sprintf("OLED USB error after %d attempts: %v", maxSendAttempts, lastErr))
	return false
}

// ── refresh loop ────────────────────────────────────────────────────────

func (m *Manager) advanceBurnIn() {
	now := m.Now()
	m.mu.Lock()
	defer m.mu.Unlock()
	if now.Sub(m.burnInLast) >= burnInInterval {
		m.burnInStep = (m.burnInStep + 1) % len(burnInPositions)
		m.burnInX, m.burnInY = burnInPositions[m.burnInStep][0], burnInPositions[m.burnInStep][1]
		m.burnInLast = now
	}
}

func (m *Manager) refreshLoop() {
	for !m.stop.IsSet() {
		m.mu.Lock()
		remaining := m.splashUntil.Sub(m.Now())
		m.mu.Unlock()
		if remaining > 0 {
			m.wait(remaining+50*time.Millisecond, nil)
			continue
		}
		if m.wait(RefreshInterval, nil) && m.stop.IsSet() {
			break
		}
		if err := m.Tick(); err != nil {
			m.log.Warn(fmt.Sprintf("OLED refresh error: %v", err))
		}
	}
}

// Tick is one pass of _refresh_loop after its 5 s wait: burn-in shift,
// away / timeout handling, then keep the panel ours (or the firmware's).
func (m *Manager) Tick() error {
	m.advanceBurnIn()
	if m.applyAway() {
		return nil
	}
	timeout := m.gsInt("oled_screen_timeout")
	custom := m.gsBool("oled_custom_display")
	m.mu.Lock()
	off := m.screenOff
	elapsed := m.Now().Sub(m.lastUpdate)
	m.mu.Unlock()
	if timeout > 0 && !off && !custom && elapsed.Seconds() >= float64(timeout) {
		m.mu.Lock()
		m.screenOff = true
		m.mu.Unlock()
		m.goDark()
		return nil
	}
	if off {
		return nil
	}
	if !custom {
		m.mu.Lock()
		hb := m.keepalive || !m.handedBack
		m.mu.Unlock()
		if hb {
			m.handBackScreen()
		}
		if timeout == 0 {
			m.keepBrightness(m.gsInt("oled_brightness"))
		}
		return nil
	}
	if err := m.UpdateDisplay(false); err != nil {
		return err
	}
	m.keepBrightness(m.gsInt("oled_brightness"))
	return nil
}

func (m *Manager) applyAway() bool {
	away := m.gsBool("oled_off_when_away") && m.session != nil && m.session.UserAway()
	if !away {
		m.mu.Lock()
		back := m.offForAway
		if back {
			m.offForAway, m.screenOff = false, false
			m.lastUpdate = m.Now()
		}
		m.mu.Unlock()
		if back {
			m.log.Info("OLED: user is back — screen on")
			m.SetBrightness(m.gsInt("oled_brightness"))
			m.resetScroll()
		}
		return false
	}
	m.mu.Lock()
	if m.screenOff {
		m.mu.Unlock()
		return true
	}
	if m.Now().Sub(m.lastUpdate) < awayWake {
		m.mu.Unlock()
		return false
	}
	m.screenOff, m.offForAway = true, true
	m.mu.Unlock()
	m.log.Info("OLED: session locked or idle — screen off")
	m.goDark()
	return true
}

// OnStatusChanged is on_status_changed: a turned wheel lights a dark panel.
func (m *Manager) OnStatusChanged(key string, value any) {
	if !wheelKeys[key] {
		return
	}
	m.mu.Lock()
	_, seen := m.wheelSeen[key]
	m.wheelSeen[key] = value
	if !seen {
		m.mu.Unlock()
		return
	}
	m.lastUpdate = m.Now()
	off := m.screenOff
	m.mu.Unlock()
	if !off || m.wakePend.IsSet() {
		return
	}
	m.wakePend.Set()
	go m.wake()
}

func (m *Manager) wake() {
	defer m.wakePend.Clear()
	m.mu.Lock()
	if !m.screenOff {
		m.mu.Unlock()
		return
	}
	m.screenOff, m.offForAway = false, false
	m.lastUpdate = m.Now()
	m.mu.Unlock()
	m.log.Info("OLED: wheel turned — screen on")
	m.SetBrightness(m.gsInt("oled_brightness"))
	if m.gsBool("oled_custom_display") {
		m.resetScroll()
		if err := m.UpdateDisplay(false); err != nil {
			m.log.Warn(fmt.Sprintf("OLED wake error: %v", err))
		}
	} else {
		m.handBackScreen()
	}
}

func (m *Manager) listenedEqChannel() string {
	playing := map[string]bool{}
	for _, c := range m.host.PlayingChannels() {
		playing[c] = true
	}
	if len(playing) > 0 && !(len(playing) == 1 && playing["chat"]) {
		delete(playing, "chat")
	}
	m.mu.Lock()
	cur := m.eqChannel
	m.mu.Unlock()
	if len(playing) == 0 || playing[cur] {
		return cur
	}
	for _, c := range eqChannelPriority {
		if playing[c] {
			return c
		}
	}
	return cur // a channel outside the priority list (Python: StopIteration)
}

func (m *Manager) displayedEq(channel string) (label, preset string) {
	if m.host.HardwareEqActive() {
		return "EQ", "Custom"
	}
	label = channel
	if channel != "" {
		label = strings.ToUpper(channel[:1]) + strings.ToLower(channel[1:])
	}
	return label, m.host.SonarPreset(channel)
}

// ── marquees ────────────────────────────────────────────────────────────

// wait sleeps d unless stop (or reset, when given) is set first; true =
// interrupted (the _*_scroll_wait helpers).
func (m *Manager) wait(d time.Duration, reset *event) bool {
	if m.stop.IsSet() || (reset != nil && reset.IsSet()) {
		return true
	}
	var rc <-chan struct{}
	if reset != nil {
		rc = reset.C()
	}
	t := time.NewTimer(d)
	defer t.Stop()
	select {
	case <-m.stop.C():
		return true
	case <-rc:
		return true
	case <-t.C:
		return false
	}
}

func (m *Manager) scrollLoop() {
	for !m.stop.IsSet() {
		m.resetV.Clear()
		m.mu.Lock()
		m.scrollOffset = 0
		off := m.screenOff
		img := m.currentImage
		m.mu.Unlock()
		speed := m.gsInt("oled_scroll_speed")
		if speed == 0 || off || !m.gsBool("oled_custom_display") {
			m.wait(idleWait, m.resetV)
			continue
		}
		overflow := 0
		if img != nil {
			overflow = img.H - m.renderer.Height
		}
		if overflow <= scrollVerticalDeadzonePx {
			m.wait(idleWait, m.resetV)
			continue
		}
		if m.wait(scrollPauseTop, m.resetV) {
			continue
		}
		iv := interval(m.gsInt("oled_scroll_speed"))
		reached := true
		for {
			m.mu.Lock()
			at := m.scrollOffset
			m.mu.Unlock()
			if at >= overflow {
				break
			}
			if m.stop.IsSet() || m.resetV.IsSet() {
				reached = false
				break
			}
			m.mu.Lock()
			m.scrollOffset++
			m.mu.Unlock()
			m.sendCurrentFrame()
			if m.wait(iv, m.resetV) {
				reached = false
				break
			}
			iv = interval(m.gsInt("oled_scroll_speed"))
		}
		if !reached {
			continue
		}
		if m.wait(scrollPauseBottom, m.resetV) {
			continue
		}
		iv = interval(m.gsInt("oled_scroll_speed"))
		for {
			m.mu.Lock()
			at := m.scrollOffset
			m.mu.Unlock()
			if at <= 0 || m.stop.IsSet() || m.resetV.IsSet() {
				break
			}
			m.mu.Lock()
			m.scrollOffset--
			m.mu.Unlock()
			m.sendCurrentFrame()
			if m.wait(iv, m.resetV) {
				break
			}
			iv = interval(m.gsInt("oled_scroll_speed"))
		}
	}
}

// marquee is the shared shape of the four horizontal marquee loops.
// measure returns the line's maximum offset, or ok=false when the line is
// not to scroll at all.
func (m *Manager) marquee(reset *event, offset *int, measure func() (maxOffset int, ok bool)) {
	for !m.stop.IsSet() {
		reset.Clear()
		m.mu.Lock()
		*offset = 0
		m.mu.Unlock()
		maxOffset, ok := measure()
		if !ok || maxOffset <= 0 {
			m.wait(idleWait, reset)
			continue
		}
		if m.wait(eqScrollPauseStart, reset) {
			continue
		}
		iv := interval(m.gsInt("oled_eq_scroll_speed"))
		reached := true
		for {
			m.mu.Lock()
			at := *offset
			m.mu.Unlock()
			if at >= maxOffset {
				break
			}
			if m.stop.IsSet() || reset.IsSet() {
				reached = false
				break
			}
			m.mu.Lock()
			*offset++
			m.mu.Unlock()
			m.updateScrollFrame()
			if m.wait(iv, reset) {
				reached = false
				break
			}
			iv = interval(m.gsInt("oled_eq_scroll_speed"))
		}
		if !reached {
			continue
		}
		if m.wait(eqScrollPauseEnd, reset) {
			continue
		}
		m.mu.Lock()
		*offset = 0
		m.mu.Unlock()
		m.updateScrollFrame()
	}
}

func (m *Manager) marqueeOn(show string) bool {
	return m.gsBool(show) && m.gsBool("oled_custom_display") && m.gsInt("oled_eq_scroll_speed") != 0
}

func (m *Manager) eqScrollLoop() {
	m.marquee(m.resetEq, &m.eqScrollOffset, func() (int, bool) {
		if !m.marqueeOn("oled_show_eq") {
			return 0, false
		}
		m.mu.Lock()
		ch := m.eqChannel
		m.mu.Unlock()
		label, preset := m.displayedEq(ch)
		w := m.renderer.MeasureEqText(preset, m.gsInt("oled_font_eq"), label)
		return w - (m.renderer.Width - 1), true
	})
}

func (m *Manager) profileScrollLoop() {
	m.marquee(m.resetProf, &m.profileScrollOffset, func() (int, bool) {
		if !m.marqueeOn("oled_show_profile") {
			return 0, false
		}
		w := m.renderer.MeasureProfileText(m.host.ActiveProfileName(), m.gsInt("oled_font_profile"))
		return w - (m.renderer.Width - 1), true
	})
}

func (m *Manager) eqChatScrollLoop() {
	m.marquee(m.resetChat, &m.eqChatScrollOffset, func() (int, bool) {
		if !m.marqueeOn("oled_show_eq_chat") {
			return 0, false
		}
		preset := ""
		if !m.host.HardwareEqActive() {
			preset = m.host.SonarPreset("chat")
		}
		w := m.renderer.MeasureEqChatText(preset, m.gsInt("oled_font_eq_chat"))
		return w - (m.renderer.Width - 1), true
	})
}

func (m *Manager) mediaScrollLoop() {
	m.marquee(m.resetMedia, &m.mediaScrollOffset, func() (int, bool) {
		m.mu.Lock()
		np, off := m.nowPlaying, m.screenOff
		m.mu.Unlock()
		if !m.marqueeOn("oled_show_media") || np == "" || off {
			return 0, false
		}
		w := m.renderer.MeasureMediaText(np, m.gsInt("oled_font_media"))
		return w - (m.renderer.Width - 1), true
	})
}
