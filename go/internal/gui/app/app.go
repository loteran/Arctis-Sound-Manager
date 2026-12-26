// Package app is the asm-gui process model of scripts/gui.py and the parts
// of QSystrayApp that are about the process rather than the tray: one
// instance per session (the IPC socket), the tray, the ChatMix OSD, the
// main window built on demand and hidden on close, the upgrade poll and
// the signals.
package app

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"log/slog"
	"net/http"
	"os"
	"os/signal"
	"strings"
	"sync"
	"syscall"
	"time"

	"github.com/godbus/dbus/v5"

	"github.com/loteran/arctis-sound-manager/go/internal/clips"
	"github.com/loteran/arctis-sound-manager/go/internal/gamepresets"
	"github.com/loteran/arctis-sound-manager/go/internal/gui/app/shared"
	"github.com/loteran/arctis-sound-manager/go/internal/gui/osd"
	"github.com/loteran/arctis-sound-manager/go/internal/gui/server"
	"github.com/loteran/arctis-sound-manager/go/internal/gui/tray"
	"github.com/loteran/arctis-sound-manager/go/internal/pw"
	"github.com/loteran/arctis-sound-manager/go/internal/svc"
)

// Timings of gui.py / systray_app.py.
const (
	prebuildAfterReady = 1000 * time.Millisecond // _PREBUILD_AFTER_READY_MS
	prebuildFallback   = 20000 * time.Millisecond
	stalenessInterval  = 60 * time.Second
	armDelay           = 1000 * time.Millisecond
	urlDelay           = 500 * time.Millisecond
)

// Options are asm-gui's command line.
type Options struct {
	Systray          bool
	URL              string
	NoEnforceSystemd bool
	Log              *slog.Logger
	Server           *server.Server
	Window           WindowOptions
	// Listener is the claimed single-instance socket.
	Listener *Listener
}

// App is the running GUI process.
type App struct {
	o     Options
	log   *slog.Logger
	win   *window
	tray  *tray.Tray
	osd   *osd.Watcher
	svc   *svc.Controller
	tools *pw.Tools
	stale *Staleness

	mu       sync.Mutex
	stopping bool
}

// InitGTK is gtk_init on the main goroutine (QApplication()). false: no display.
func InitGTK() bool { return gtkInit() }

// CheckDisplay is _check_display_or_exit's test.
func CheckDisplay() bool { return os.Getenv("DISPLAY") != "" || os.Getenv("WAYLAND_DISPLAY") != "" }

// NoDisplayMessage is what _check_display_or_exit prints.
const NoDisplayMessage = "asm-gui: cannot start — no graphical session is active.\n" +
	"\n" +
	"Neither $DISPLAY (X11 / XLibre / Xorg) nor $WAYLAND_DISPLAY (Wayland)\n" +
	"is set in this shell. asm-gui needs a running desktop session.\n" +
	"\n" +
	"Common causes:\n" +
	"  1. Launched from a TTY or SSH without display forwarding.\n" +
	"     Open a terminal inside your desktop session, or use ssh -X.\n" +
	"  2. Autostart fired before the compositor was ready (typical on\n" +
	"     minimal WMs like i3/openbox/XLibre on Artix + dinit).\n" +
	"     Re-login, or run `asm-gui --systray &` once the WM is up.\n" +
	"  3. asm-setup has not been run yet — run it from your desktop\n" +
	"     session to configure autostart and PipeWire configs.\n"

// NotifyDesktop is _notify_desktop: best-effort notify-send for failures
// before the GUI exists.
func NotifyDesktop(title, body string) {
	if p, err := lookPath("notify-send"); err == nil {
		cmdRun(5*time.Second, p, "--urgency=critical", "--app-name=asm-gui", title, body)
	}
}

// Message is the command a launch hands the running instance.
func Message(systray bool, url string) string {
	if url != "" {
		return URLPrefix + url
	}
	if systray {
		return CmdAlive
	}
	return CmdShow
}

// ThemeColors is theme.active_theme() for the saved theme, complete (every
// key, steelseries underneath).
func ThemeColors(log *slog.Logger) map[string]string {
	out := map[string]string{}
	for k, v := range server.Themes["steelseries"] {
		out[k] = v
	}
	id, _ := shared.ReadGeneral()["theme"].(string)
	var pal map[string]string
	switch {
	case id == server.SystemThemeID:
		pal = server.SystemColors()
	case server.Themes[id] != nil:
		pal = server.Themes[id]
	case id != "":
		for _, u := range server.LoadUserThemes(log) {
			if u.ID == id {
				pal = u.Colors
			}
		}
	}
	for k, v := range pal {
		out[k] = v
	}
	return out
}

// Run starts everything and blocks in the GTK main loop until Exit or a
// signal. GTK must have been initialised (InitGTK) on this goroutine.
func Run(o Options) {
	clips.GameName = gamepresets.GameName
	a := &App{o: o, log: o.Log, win: &window{opts: o.Window}, stale: NewStaleness()}
	a.svc = svc.New(a.log)
	a.tools = pw.NewTools(shared.CfgDir())
	marker := pw.ReconfigMarkerPath(os.Getenv("XDG_RUNTIME_DIR"), shared.Home())
	a.svc.BeginReconfig = func() error { return a.tools.ReconfigBegin(marker, pw.DefaultReconfigWindowS) }
	a.svc.QuiesceFilterChain = func() error { a.tools.QuiesceFilterChain(); return nil }
	i18n := shared.Follow(a.log)

	conn, err := dbus.ConnectSessionBus()
	if err != nil {
		a.log.Error("no session bus: no tray, no OSD", "err", err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()

	if conn != nil {
		// ChatMix OSD: the tray is the one ASM process always running.
		a.osd = &osd.Watcher{Log: a.log.With("logger", "ChatMixOsd"), Conn: conn, Tools: a.tools, I18n: i18n,
			Theme: func() map[string]string { return ThemeColors(a.log) }, AppActive: anyActive}
		a.osd.Start(ctx)
		if a.osd.Enabled() {
			go osd.EnableGnomeExtensionOnce(a.log)
		}
		t, err := tray.New(tray.Config{
			Log: a.log, Conn: conn, I18n: i18n, Svc: a.svc, Tools: a.tools,
			Hooks: tray.Hooks{
				OpenWindow:       a.openMainWindow,
				Quit:             a.quit,
				FirstStatus:      func() { time.AfterFunc(prebuildAfterReady, a.prebuildMainWindow) },
				ApplyProfile:     a.applyProfile,
				ApplySonarPreset: a.applySonarPreset,
				ListGamePresets:  func() []string { return server.ListPresetNames("game") },
				SettingsChanged:  a.osd.RefreshSettings,
			},
		})
		if err != nil {
			a.log.Error("tray unavailable", "err", err)
		} else {
			a.tray = t
			go t.Start()
		}
	}
	time.AfterFunc(prebuildFallback, a.prebuildMainWindow)

	if o.Listener != nil {
		go o.Listener.Serve(a.onCommand)
	}

	// Watch for the package being upgraded underneath this process.
	stale := time.NewTicker(stalenessInterval)
	defer stale.Stop()
	go func() {
		for range stale.C {
			if v := a.stale.UpgradedUnderUs(); v != "" {
				stale.Stop()
				a.restartOnNewCode("upgraded to " + v)
				return
			}
		}
	}()

	switch {
	case o.URL != "":
		u := o.URL
		time.AfterFunc(urlDelay, func() { a.importPresetURL(u) })
	case !o.Systray:
		go a.openMainWindow("")
	default:
		time.AfterFunc(armDelay, a.armBackgroundPages)
	}

	if !o.NoEnforceSystemd {
		go EnsureSystemdUnit(a.svc, a.log, true)
	}

	sigs := make(chan os.Signal, 2)
	signal.Notify(sigs, syscall.SIGINT, syscall.SIGTERM)
	go func() {
		a.stopApp(<-sigs)
	}()

	if a.tray == nil {
		// No tray to come back from: closing the window ends the app.
		onMain(func() { closeQuits(true) })
	}
	gtkMain()
	o.Listener.Close()
}

// stopApp is gui.py's stop_app (SIGINT/SIGTERM): sig_stop, then the
// single-instance server closed and removed.
//
// SIGTERM is the session going away: the services are systemd's to stop.
func (a *App) stopApp(sig os.Signal) {
	if a.tray != nil && sig == syscall.SIGTERM {
		a.tray.SigTerm()
	} else if a.tray != nil {
		a.tray.SigStop() // quits the main loop when done
	} else {
		a.quit()
	}
	a.o.Listener.Close()
}

// onCommand is _on_new_connection's dispatch.
func (a *App) onCommand(cmd string) {
	switch {
	case cmd == CmdShow:
		a.openMainWindow("")
	case strings.HasPrefix(cmd, URLPrefix):
		a.importPresetURL(cmd[len(URLPrefix):])
	case cmd == CmdRestart:
		a.restartOnNewCode("asked to by the package upgrade")
	}
}

// quit is app.quit().
func (a *App) quit() {
	a.mu.Lock()
	a.stopping = true
	a.mu.Unlock()
	quitMain()
}

func (a *App) openMainWindow(token string) { a.win.open(token) }

func clipsActive() bool {
	// clips_setup.clips_active(): the clips_enabled flag (the GStreamer
	// runtime probe lives with the Clips page).
	return shared.Truthy(shared.ReadGeneral()["clips_enabled"])
}

// prebuildMainWindow is _prebuild_main_window: build it hidden, so the
// first open is instant; not while Clips is active.
func (a *App) prebuildMainWindow() {
	a.mu.Lock()
	stopping := a.stopping
	a.mu.Unlock()
	if a.win.isBuilt() || stopping || clipsActive() {
		return
	}
	started := time.Now()
	a.win.ensure()
	a.log.Info(fmt.Sprintf("Main window prebuilt in %.1f s", time.Since(started).Seconds()))
}

// armBackgroundPages builds the window hidden when Clips has work to do
// while it is closed.
func (a *App) armBackgroundPages() {
	if a.win.isBuilt() || !clipsActive() {
		return
	}
	a.win.ensure()
}

// importPresetURL is import_preset_url: open the window and hand the
// arctis-asm:// link to the page (event "import_url"; also kept in the
// server state as "pending_import_url" for a page that loads later).
func (a *App) importPresetURL(url string) {
	a.openMainWindow("")
	if s := a.o.Server; s != nil {
		s.State.Store("pending_import_url", url)
		time.AfterFunc(300*time.Millisecond, func() { s.Publish("import_url", map[string]string{"url": url}) })
	}
}

// restartOnNewCode is restart_on_new_code: exec the binary now on disk.
func (a *App) restartOnNewCode(reason string) {
	a.log.Info(reason + " — restarting on the new code")
	a.o.Listener.Close()
	if err := a.stale.RestartGUI(); err != nil {
		a.log.Error("Could not restart the GUI in place: " + err.Error())
	}
}

// callAPI runs one of the backend's API calls (the pages' own code).
func (a *App) callAPI(name string, args any, out any) error {
	s := a.o.Server
	if s == nil || s.Addr == "" {
		return fmt.Errorf("no GUI backend")
	}
	have := false
	for _, n := range server.Names() {
		if n == name {
			have = true
		}
	}
	if !have {
		return fmt.Errorf("API call %s is not available in this build", name)
	}
	b, _ := json.Marshal(args)
	req, _ := http.NewRequest(http.MethodPost, "http://"+s.Addr+"/api/"+name, bytes.NewReader(b))
	req.AddCookie(&http.Cookie{Name: "asm", Value: s.Token})
	req.Header.Set("Content-Type", "application/json")
	resp, err := (&http.Client{Timeout: 120 * time.Second}).Do(req)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	var r struct {
		OK     bool            `json:"ok"`
		Result json.RawMessage `json:"result"`
		Error  string          `json:"error"`
	}
	if err := json.NewDecoder(resp.Body).Decode(&r); err != nil {
		return err
	}
	if !r.OK {
		return fmt.Errorf("%s: %s", name, r.Error)
	}
	if out != nil && len(r.Result) > 0 {
		return json.Unmarshal(r.Result, out)
	}
	return nil
}

// applyProfile is profile_manager.apply_profile, through the Home page's
// own call.
func (a *App) applyProfile(name string) error {
	return a.callAPI("home.profile_apply", map[string]string{"name": name}, nil)
}

// applySonarPreset is SonarPresetApplier.apply: load the preset (active
// preset, spatial tuning) and run the apply worker, through the Equalizer
// page's calls.
func (a *App) applySonarPreset(channel, name string) error {
	var loaded struct {
		OK     bool            `json:"ok"`
		Bands  json.RawMessage `json:"bands"`
		Macros struct {
			Basses float64 `json:"basses"`
			Voix   float64 `json:"voix"`
			Aigus  float64 `json:"aigus"`
		} `json:"macros"`
	}
	if err := a.callAPI("equalizer.sonar.load", map[string]string{"channel": channel, "name": name}, &loaded); err != nil {
		return err
	}
	if !loaded.OK {
		return fmt.Errorf("Sonar preset '%s' not found for channel '%s'", name, channel)
	}
	var ok bool
	if err := a.callAPI("equalizer.apply", map[string]any{"channel": channel, "bands": loaded.Bands,
		"basses": loaded.Macros.Basses, "voix": loaded.Macros.Voix, "aigus": loaded.Macros.Aigus}, &ok); err != nil {
		return err
	}
	if !ok {
		return fmt.Errorf("apply failed")
	}
	if s := a.o.Server; s != nil {
		s.Publish("sonar_preset", map[string]string{"channel": channel, "name": name})
	}
	return nil
}
