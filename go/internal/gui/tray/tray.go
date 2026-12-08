// Package tray is the Go port of gui/systray_app.py (QSystrayApp) and
// gui/tray_eq_presets.py: the ASM tray item over StatusNotifierItem +
// com.canonical.dbusmenu — the same item, icon, tooltip, menu, actions and
// D-Bus calls as Qt's QSystemTrayIcon on KDE and most desktops.
package tray

import (
	"fmt"
	"log/slog"
	"os"
	"os/exec"
	"strings"
	"sync"
	"time"

	"github.com/godbus/dbus/v5"

	"github.com/loteran/arctis-sound-manager/go/internal/gui/app/shared"
	"github.com/loteran/arctis-sound-manager/go/internal/pw"
	"github.com/loteran/arctis-sound-manager/go/internal/svc"
)

// Daemon D-Bus coordinates (constants.py).
const (
	DaemonBus       = "name.giacomofurlan.ArctisManager.Next"
	DaemonBase      = "/name/giacomofurlan/ArctisManager/Next"
	StatusIface     = DaemonBus + ".Status"
	StatusPath      = dbus.ObjectPath(DaemonBase + "/Status")
	SettingsIface   = DaemonBus + ".Settings"
	SettingsPath    = dbus.ObjectPath(DaemonBase + "/Settings")
	bgPollInterval  = 30 * time.Second // _BG_POLL_INTERVAL
	menuPollPeriod  = 2 * time.Second
	pollTick        = 500 * time.Millisecond
	daemonCallLimit = 25 * time.Second
)

// Hooks are what the tray asks of the rest of the process.
type Hooks struct {
	// OpenWindow is open_main_window (token: an xdg activation token or "").
	OpenWindow func(token string)
	// Quit is app.quit(), after sig_stop's own work.
	Quit func()
	// BeforeStop is the main window's sig_stop (optional).
	BeforeStop func()
	// FirstStatus fires once, on the first non-empty status
	// (_prebuild_scheduled).
	FirstStatus func()
	// ApplyProfile is profile_manager.apply_profile (nil: not available).
	ApplyProfile func(name string) error
	// ApplySonarPreset is SonarPresetApplier.apply, run to completion
	// (nil: not available).
	ApplySonarPreset func(channel, name string) error
	// ListGamePresets is _list_presets("game"): every Game preset's name
	// (nil: no automatic preset per game).
	ListGamePresets func() []string
	// ReportProblem / Probe open the "Report a problem now" and probe
	// dialogs (nil: the main window is opened instead).
	ReportProblem func()
	Probe         func()
	// SettingsChanged fires after the settings file changed (the OSD
	// re-reads its settings then).
	SettingsChanged func()
}

// Config builds a Tray.
type Config struct {
	Log *slog.Logger
	// Conn is the session bus (the item, the menu, the daemon calls).
	Conn  *dbus.Conn
	I18n  *shared.I18n
	Svc   *svc.Controller
	Tools *pw.Tools
	Hooks Hooks
	// NoServices skips start()'s `sc.start("filter-chain")` and the
	// default-sink save (tests).
	NoServices bool
}

// Tray is QSystrayApp.
type Tray struct {
	cfg  Config
	log  *slog.Logger
	conn *dbus.Conn
	sni  *SNI
	menu *dbusMenu

	mu             sync.Mutex
	last           Status
	polling        bool
	stopping       bool
	firstStatus    bool
	sonarRunning   bool
	nextID         int32
	prevDefault    string
	settingsMtime  time.Time
	lastIconKey    string
	stop           chan struct{}
	menuBuildCount int
	games          *gameWatcher
}

func (t *Tray) tr(section, key string) string { return t.cfg.I18n.T(section, key) }

// New is QSystrayApp.__init__: the item with the plain logo, the tooltip,
// the menu, registered with the tray host.
func New(cfg Config) (*Tray, error) {
	if cfg.Log == nil {
		cfg.Log = slog.Default()
	}
	t := &Tray{cfg: cfg, log: cfg.Log.With("logger", "SystrayApp"), conn: cfg.Conn,
		last: Status{M: map[string]any{}}, stop: make(chan struct{})}
	t.games = newGameWatcher(t)
	img, err := RenderIcon(nil, t.iconColor())
	if err != nil {
		return nil, err
	}
	t.menu = &dbusMenu{aboutToShow: t.startPolling, closed: t.stopPolling}
	if err := t.menu.export(t.conn); err != nil {
		return nil, err
	}
	t.menuSetup()
	t.sni, err = exportSNI(t.conn, SNIPixmap(img), AppName)
	if err != nil {
		return nil, err
	}
	t.sni.OnActivate = func(token string) {
		if t.cfg.Hooks.OpenWindow != nil {
			t.cfg.Hooks.OpenWindow(token)
		}
	}
	if st, err := os.Stat(shared.GeneralSettingsFile()); err == nil {
		t.settingsMtime = st.ModTime()
	}
	return t, nil
}

// Service is the item's bus name.
func (t *Tray) Service() string { return t.sni.Service }

// ToolTip is the current tooltip.
func (t *Tray) ToolTip() string { return t.sni.ToolTip() }

// Start is QSystrayApp.start(): show the item (register with the watcher,
// again whenever the watcher restarts), ShowSplash, filter-chain up, the
// default sink saved, the first status fetched, then the poll loops.
func (t *Tray) Start() {
	t.log.Info("Starting Systray app.")
	t.watchWatcher()
	if err := t.sni.Register(); err != nil {
		t.log.Warn("no StatusNotifierWatcher yet", "err", err)
	}
	go t.showSplash()
	if !t.cfg.NoServices {
		// start (not restart): just ensure filter-chain is up without cutting audio.
		t.cfg.Svc.Start(svc.Opts{}, "filter-chain")
		out, err := exec.Command("pactl", "get-default-sink").Output()
		if err != nil {
			if _, nf := err.(*exec.Error); nf {
				t.log.Warn("pactl not found (install pulseaudio-utils) — skipping default-sink save/restore")
			}
		}
		t.prevDefault = strings.TrimSpace(string(out))
	}
	t.mu.Lock()
	t.polling = true
	t.mu.Unlock()
	t.poll()
	t.watchStatusChanged()
	go t.pollLoop()
	go t.watchSettings()
	go t.games.run(t.stop)
}

// showSplash is DbusWrapper.show_splash().
func (t *Tray) showSplash() {
	call := t.conn.Object(DaemonBus, SettingsPath).Go(SettingsIface+".ShowSplash", 0, nil)
	select {
	case <-call.Done:
		if call.Err != nil {
			t.log.Debug("ShowSplash: " + call.Err.Error())
		}
	case <-time.After(daemonCallLimit):
	}
}

func (t *Tray) watchWatcher() {
	_ = t.conn.AddMatchSignal(dbus.WithMatchInterface("org.freedesktop.DBus"),
		dbus.WithMatchMember("NameOwnerChanged"), dbus.WithMatchArg(0, watcherName))
	ch := make(chan *dbus.Signal, 8)
	t.conn.Signal(ch)
	go func() {
		for sig := range ch {
			if sig.Name != "org.freedesktop.DBus.NameOwnerChanged" || len(sig.Body) != 3 {
				continue
			}
			if n, _ := sig.Body[0].(string); n != watcherName {
				continue
			}
			if owner, _ := sig.Body[2].(string); owner != "" {
				if err := t.sni.Register(); err != nil {
					t.log.Debug("re-register with the watcher failed", "err", err)
				}
			}
		}
	}()
}

// watchStatusChanged applies the daemon's StatusChanged payload right away
// (the same payload GetStatus returns), between polls.
func (t *Tray) watchStatusChanged() {
	_ = t.conn.AddMatchSignal(dbus.WithMatchInterface(StatusIface), dbus.WithMatchMember("StatusChanged"))
	ch := make(chan *dbus.Signal, 16)
	t.conn.Signal(ch)
	go func() {
		for sig := range ch {
			if sig.Name != StatusIface+".StatusChanged" || len(sig.Body) != 1 {
				continue
			}
			if s, ok := sig.Body[0].(string); ok {
				t.onNewStatus(ParseStatus(s))
			}
		}
	}()
}

func (t *Tray) startPolling() {
	// Rebuild the menu NOW, before the host shows it.
	t.menuSetup()
	t.mu.Lock()
	t.polling = true
	t.mu.Unlock()
}

func (t *Tray) stopPolling() {
	t.mu.Lock()
	t.polling = false
	t.mu.Unlock()
}

func (t *Tray) isStopping() bool {
	t.mu.Lock()
	defer t.mu.Unlock()
	return t.stopping
}

// pollLoop is poll_dbus_thread.
func (t *Tray) pollLoop() {
	var lastBG time.Time
	for !t.isStopping() {
		t.mu.Lock()
		polling := t.polling
		t.mu.Unlock()
		if polling {
			t.poll()
			sleepOr(t.stop, menuPollPeriod)
		} else {
			if time.Since(lastBG) >= bgPollInterval {
				lastBG = time.Now()
				t.poll()
			}
			sleepOr(t.stop, pollTick)
		}
	}
}

func sleepOr(stop chan struct{}, d time.Duration) {
	select {
	case <-stop:
	case <-time.After(d):
	}
}

// poll is dbus_poll: GetStatus → new_status.
func (t *Tray) poll() {
	t.log.Debug("Polling dbus...")
	call := t.conn.Object(DaemonBus, StatusPath).Go(StatusIface+".GetStatus", 0, nil)
	select {
	case <-call.Done:
	case <-time.After(daemonCallLimit):
		t.log.Error("Error polling dbus: timed out")
		return
	}
	if call.Err != nil {
		t.log.Error(fmt.Sprintf("Error getting status: %v", call.Err))
		return
	}
	if len(call.Body) == 0 {
		t.log.Error("Error getting status: no reply")
		return
	}
	s, _ := call.Body[0].(string)
	t.onNewStatus(ParseStatus(s))
}

// onNewStatus is on_new_status.
func (t *Tray) onNewStatus(st Status) {
	t.mu.Lock()
	if t.last.Equal(st) {
		t.mu.Unlock()
		return
	}
	t.last = st
	first := !st.Empty() && !t.firstStatus
	if first {
		t.firstStatus = true
	}
	t.mu.Unlock()
	t.updateTrayIcon(st)
	if first && t.cfg.Hooks.FirstStatus != nil {
		t.cfg.Hooks.FirstStatus()
	}
}

// LastStatus is last_device_status.
func (t *Tray) LastStatus() Status {
	t.mu.Lock()
	defer t.mu.Unlock()
	return t.last
}

// watchSettings is the QFileSystemWatcher on general_settings.yaml.
func (t *Tray) watchSettings() {
	for !t.isStopping() {
		sleepOr(t.stop, time.Second)
		st, err := os.Stat(shared.GeneralSettingsFile())
		if err != nil {
			continue
		}
		if st.ModTime().Equal(t.settingsMtime) {
			continue
		}
		t.settingsMtime = st.ModTime()
		t.updateTrayIcon(t.LastStatus())
		if t.cfg.Hooks.SettingsChanged != nil {
			t.cfg.Hooks.SettingsChanged()
		}
	}
}

func (t *Tray) showBattery() bool {
	return shared.Bool(shared.ReadGeneral(), "systray_show_battery", true)
}

func (t *Tray) iconColor() string {
	n, ok := shared.Int(shared.ReadGeneral(), "systray_icon_color", 0)
	if !ok {
		n = 0
	}
	return ResolveIconColor(n, t.conn)
}

// updateTrayIcon is _update_tray_icon: setIcon and setToolTip, never a
// hide/show of the item.
func (t *Tray) updateTrayIcon(st Status) {
	color := t.iconColor()
	show := t.showBattery()
	var pct *int
	if show {
		pct = ExtractBatteryPercent(st)
	}
	key := color
	if pct != nil {
		key += fmt.Sprintf("/%d", *pct)
	}
	t.mu.Lock()
	changed := key != t.lastIconKey
	t.lastIconKey = key
	t.mu.Unlock()
	if changed {
		img, err := RenderIcon(pct, color)
		if err != nil {
			t.log.Debug("Could not update the tray icon: " + err.Error())
			return
		}
		t.sni.SetIcon(SNIPixmap(img))
	}
	t.sni.SetToolTip(TooltipText(st, pct, show, t.tr))
}

// ResolveIconColor is resolve_tray_icon_color: 1 white, 2 black, else the
// desktop colour scheme (the portal's org.freedesktop.appearance
// color-scheme, which is what Qt 6 follows), white when unknown.
func ResolveIconColor(choice int, conn *dbus.Conn) string {
	switch choice {
	case 1:
		return "#ffffff"
	case 2:
		return "#000000"
	}
	if conn == nil {
		return "#ffffff"
	}
	obj := conn.Object("org.freedesktop.portal.Desktop", "/org/freedesktop/portal/desktop")
	call := obj.Go("org.freedesktop.portal.Settings.ReadOne", dbus.FlagNoAutoStart, nil, "org.freedesktop.appearance", "color-scheme")
	select {
	case <-call.Done:
	case <-time.After(time.Second):
		return "#ffffff"
	}
	if call.Err != nil || len(call.Body) == 0 {
		return "#ffffff"
	}
	v := call.Body[0]
	for {
		vv, ok := v.(dbus.Variant)
		if !ok {
			break
		}
		v = vv.Value()
	}
	if n, ok := v.(uint32); ok {
		switch n {
		case 1:
			return "#ffffff"
		case 2:
			return "#000000"
		}
	}
	return "#ffffff"
}

// Notify is tray_icon.showMessage.
func (t *Tray) Notify(msg string, icon MessageIcon, msecs int32) {
	ShowMessage(t.conn, AppName, msg, icon, msecs)
}

// Stop ends the loops (no service work: see SigStop).
func (t *Tray) Stop() {
	t.mu.Lock()
	if !t.stopping {
		t.stopping = true
		close(t.stop)
	}
	t.mu.Unlock()
}
