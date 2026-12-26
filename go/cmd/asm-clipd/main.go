// asm-clipd keeps a rolling capture running so the last N seconds can be
// saved (scripts/clipd.py).
//
// Run it in the background and send it SIGUSR1 — from a desktop keybinding,
// or by hand — and the preceding seconds land in the clips folder as an .mkv
// with one audio track per Sonar channel.
//
//	asm-clipd                 # capture, save on SIGUSR1
//	asm-clipd --save-after 15 # capture, save once after 15 s, exit (a self-test)
//	asm-clipd --forget        # drop the saved screen choice and pick again
package main

import (
	"context"
	"flag"
	"fmt"
	"log/slog"
	"os"
	"os/signal"
	"strings"
	"syscall"
	"time"

	"github.com/loteran/arctis-sound-manager/go/internal/clips"
	"github.com/loteran/arctis-sound-manager/go/internal/gamepresets"
	"github.com/loteran/arctis-sound-manager/go/internal/pyfmt"
)

// levelHandler writes "[LEVEL] message" like the Python's logging format.
type levelHandler struct {
	level slog.Level
	attrs []slog.Attr
}

func (h *levelHandler) Enabled(_ context.Context, l slog.Level) bool { return l >= h.level }
func (h *levelHandler) Handle(_ context.Context, r slog.Record) error {
	name := map[slog.Level]string{slog.LevelDebug: "DEBUG", slog.LevelInfo: "INFO", slog.LevelWarn: "WARNING", slog.LevelError: "ERROR"}[r.Level]
	if name == "" {
		name = r.Level.String()
	}
	var b strings.Builder
	b.WriteString("[" + name + "] " + r.Message)
	add := func(a slog.Attr) bool {
		b.WriteString(fmt.Sprintf(" %s=%v", a.Key, a.Value))
		return true
	}
	for _, a := range h.attrs {
		add(a)
	}
	r.Attrs(add)
	fmt.Fprintln(os.Stderr, b.String())
	return nil
}
func (h *levelHandler) WithAttrs(a []slog.Attr) slog.Handler {
	return &levelHandler{h.level, append(append([]slog.Attr(nil), h.attrs...), a...)}
}
func (h *levelHandler) WithGroup(string) slog.Handler { return h }

const usage = `usage: asm-clipd [-h] [--seconds SECONDS] [--history HISTORY] [--fps FPS]
                 [--bitrate BITRATE] [--window] [--save-after S] [--forget] [-v]

asm-clipd — keeps a rolling capture running so the last N seconds can be saved.

Run it in the background and send it SIGUSR1 — from a desktop keybinding, or
by hand — and the preceding seconds land in ~/Videos/ASM Clips as an .mkv with
one audio track per Sonar channel. (The GUI's Clips page does not need this
daemon: it runs a capture of its own and binds the portal shortcut itself.)

    asm-clipd                 # capture, save on SIGUSR1
    asm-clipd --save-after 15 # capture, save once after 15 s, exit (a self-test)
    asm-clipd --forget        # drop the saved screen choice and pick again

The screen picker appears the first time only: Wayland requires that consent
once and offers no way around it, so the choice is persisted and restored
silently on every later run.
`

func main() { os.Exit(run()) }

func run() int {
	clips.GameName = gamepresets.GameName
	fs := flag.NewFlagSet("asm-clipd", flag.ContinueOnError)
	fs.Usage = func() { fmt.Fprint(os.Stderr, usage) }
	seconds := fs.Float64("seconds", 30.0, "clip length to save (default: 30)")
	history := fs.Float64("history", 90.0, "seconds of history to keep buffered (default: 90)")
	fps := fs.Int("fps", 0, fmt.Sprintf("capture rate ceiling (default: %d on a GPU encoder, %d on the CPU)", clips.DefaultFPS, clips.CPUDefaultFPS))
	bitrate := fs.Int("bitrate", 20000, "kbit/s")
	window := fs.Bool("window", false, "capture a single window instead of a screen")
	saveAfter := fs.Float64("save-after", 0, "save one clip after S seconds, then exit")
	forget := fs.Bool("forget", false, "forget the saved screen choice and exit")
	verbose := fs.Bool("verbose", false, "")
	fs.BoolVar(verbose, "v", false, "")
	if err := fs.Parse(os.Args[1:]); err != nil {
		if err == flag.ErrHelp {
			return 0
		}
		return 2
	}
	windowSet := false
	fs.Visit(func(f *flag.Flag) {
		if f.Name == "window" {
			windowSet = true
		}
	})

	level := slog.LevelInfo
	if *verbose {
		level = slog.LevelDebug
	}
	slog.SetDefault(slog.New(&levelHandler{level: level}))

	if *forget {
		clips.Forget()
		slog.Info("Saved screen choice forgotten — the picker will appear next run.")
		return 0
	}

	win := *window
	if !windowSet {
		win = pyfmt.Truthy(clips.GeneralGet("clips_capture_window"))
	}

	capture, err := clips.NewCapture(*history, *fps, *bitrate, win, "")
	if err == nil {
		err = capture.Start()
	}
	if err != nil {
		if _, ok := err.(*clips.Unavailable); ok {
			slog.Error("Clip capture unavailable: " + err.Error())
		} else {
			slog.Error(err.Error())
		}
		return 1
	}
	defer capture.Stop()

	game := clips.GameName(false)
	label := ""
	if game != "" {
		label = " (" + game + ")"
	}
	slog.Info(fmt.Sprintf("Capturing%s — keeping %.0fs of history.", label, *history))

	save := func() {
		if p := capture.SaveClip(*seconds, ""); p == "" {
			slog.Warn(fmt.Sprintf("Buffer still filling — %.1fs available.", capture.ReadyS()))
		} else {
			clips.ClipSaved(p, true, true)
		}
	}

	quit := make(chan os.Signal, 2)
	signal.Notify(quit, syscall.SIGINT, syscall.SIGTERM)
	usr1 := make(chan os.Signal, 4)
	var once <-chan time.Time
	if *saveAfter != 0 {
		slog.Info(fmt.Sprintf("Saving one clip in %.0fs…", *saveAfter))
		once = time.After(time.Duration(int(*saveAfter)) * time.Second)
	} else {
		signal.Notify(usr1, syscall.SIGUSR1)
		slog.Info(fmt.Sprintf("Send SIGUSR1 to save the last %.0fs:  kill -USR1 %d", *seconds, os.Getpid()))
	}
	for {
		select {
		case <-quit:
			return 0
		case <-usr1:
			save()
		case <-once:
			save()
			return 0
		}
	}
}
