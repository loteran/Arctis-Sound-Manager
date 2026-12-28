// asm-gui is the Go + HTML/JS port of ASM's PySide6 GUI (scripts/gui.py):
// one instance per session, a tray item, the ChatMix OSD, and the front end
// served on 127.0.0.1 in a native WebKitGTK window.
//
//	asm-gui [--systray] [-v…] [--no-enforce-systemd] [--page NAME] [arctis-asm://URL]
//	asm-gui --restart        ask the running GUI to exec the code now on disk
//	asm-gui --serve-only     print the URL and serve, no window, no tray
//	asm-gui --version
package main

import (
	"flag"
	"fmt"
	"log/slog"
	"os"
	"strconv"
	"strings"
	"time"

	"github.com/loteran/arctis-sound-manager/go/internal/assets"
	"github.com/loteran/arctis-sound-manager/go/internal/gui"
	"github.com/loteran/arctis-sound-manager/go/internal/gui/app"
	"github.com/loteran/arctis-sound-manager/go/internal/gui/server"
	"github.com/loteran/arctis-sound-manager/go/internal/hrir"
	"github.com/loteran/arctis-sound-manager/go/internal/version"
)

// verbosity is argparse's action='count' for -v / --verbose.
type verbosity int

func (v *verbosity) String() string   { return strconv.Itoa(int(*v)) }
func (v *verbosity) IsBoolFlag() bool { return true }
func (v *verbosity) Set(s string) error {
	if s == "true" {
		*v++
		return nil
	}
	n, err := strconv.Atoi(s)
	if err == nil {
		*v += verbosity(n)
	}
	return err
}

// logLevel is gui.py's: CRITICAL, one step down per -v, DEBUG at most;
// ARCTIS_LOG_LEVEL (name or number) always wins (log_setup.resolve_level).
func logLevel(v int) slog.Level {
	py := 50 - 10*v
	if py < 10 {
		py = 10
	}
	raw := strings.ToLower(strings.TrimSpace(os.Getenv("ARCTIS_LOG_LEVEL")))
	aliases := map[string]int{"critical": 50, "crit": 50, "error": 40, "warning": 30, "warn": 30,
		"info": 20, "debug": 10, "trace": 10}
	if n, ok := aliases[raw]; ok {
		py = n
	} else if n, err := strconv.Atoi(raw); err == nil && raw != "" {
		py = n
	}
	// Python 10/20/30/40/50 → slog -4/0/4/8/12.
	return slog.Level((py - 20) * 4 / 10)
}

// expandShortVerbose turns -vv / -vvv into repeated -v (argparse counts them).
func expandShortVerbose(args []string) []string {
	out := []string{}
	for _, a := range args {
		if len(a) > 2 && a[0] == '-' && a[1] == 'v' && strings.Trim(a[1:], "v") == "" {
			for range a[1:] {
				out = append(out, "-v")
			}
			continue
		}
		out = append(out, a)
	}
	return out
}

func main() {
	var verbose verbosity
	fs := flag.NewFlagSet("asm-gui", flag.ExitOnError)
	page := fs.String("page", "", "page to open first (home, equalizer, headset, dac, clips, settings, help)")
	serveOnly := fs.Bool("serve-only", false, "print the URL and serve without opening a window")
	systray := fs.Bool("systray", false, "Start systray without opening window (for autostart at login)")
	fs.Var(&verbose, "verbose", "Increase verbosity (up to -vvvv)")
	fs.Var(&verbose, "v", "Increase verbosity (up to -vvvv)")
	noSystemd := fs.Bool("no-enforce-systemd", false, "Do not enforce systemd unit")
	restart := fs.Bool("restart", false, "Ask the running GUI to restart on the code now on disk "+
		"(used by package upgrades); starts nothing if none is running")
	showVersion := fs.Bool("version", false, "print the version and exit")
	_ = fs.Parse(expandShortVerbose(os.Args[1:]))
	url := fs.Arg(0) // arctis-asm:// URL to handle (invoked by xdg-open)

	if *showVersion {
		fmt.Println(version.Version)
		return
	}
	// Before any display is touched: this runs from a package scriptlet.
	if *restart {
		if app.RequestRestart(5 * time.Second) {
			os.Exit(0)
		}
		os.Exit(1)
	}

	log := slog.New(slog.NewTextHandler(os.Stderr, &slog.HandlerOptions{Level: logLevel(int(verbose))}))
	hrir.Dir = assets.Dir("ASM_HRIR_DIR", "hrir_assets")

	if *serveOnly {
		s := server.New(log, gui.Web)
		if *page != "" {
			s.State.Store("start_page", *page)
		}
		u, err := s.Start()
		if err != nil {
			fmt.Fprintln(os.Stderr, "asm-gui:", err)
			os.Exit(1)
		}
		s.WatchDaemon()
		fmt.Println(u)
		select {}
	}

	if !app.CheckDisplay() {
		os.Stderr.WriteString(app.NoDisplayMessage)
		os.Exit(2)
	}
	if !app.InitGTK() {
		msg := "asm-gui: GTK failed to initialize — check that GDK_BACKEND matches your session " +
			"(WAYLAND_DISPLAY → wayland, DISPLAY → x11).\n"
		os.Stderr.WriteString(msg)
		app.NotifyDesktop("Arctis Sound Manager cannot start", msg)
		os.Exit(4)
	}

	// Single instance: hand the command to the running GUI, or claim the socket.
	msg := app.Message(*systray, url)
	if app.HandOff(msg, 5*time.Second) {
		return
	}
	ln, err := app.Claim(msg)
	if err != nil {
		log.Warn("Could not listen on the single-instance socket (" + err.Error() +
			") — a later launch will not be able to reach this window.")
	} else if ln == nil {
		return
	}

	s := server.New(log, gui.Web)
	if *page != "" {
		s.State.Store("start_page", *page)
	}
	u, err := s.Start()
	if err != nil {
		fmt.Fprintln(os.Stderr, "asm-gui:", err)
		ln.Close()
		os.Exit(1)
	}
	s.WatchDaemon()
	app.Run(app.Options{
		Systray: *systray, URL: url, NoEnforceSystemd: *noSystemd, Log: log, Server: s, Listener: ln,
		Window: app.WindowOptions{
			URI: u, Origin: s.Origin(), Title: "Arctis Sound Manager",
			Icon:  assets.Dir("ASM_GUI_IMAGES", "gui/images") + "/asm_logo.png",
			Width: 1400, Height: 990, MinWidth: 900, MinHeight: 650,
		},
	})
	os.Exit(0)
}
