// Command asm-video-router is the Go port of scripts/video_router.py (the
// asm-router console script): enforce routing_overrides.json, learn manual
// moves, auto-route new apps, steer recorders, repair the headset card
// profile. Like the Python entry point it takes no arguments (any given are
// ignored) and works from ~/.config/arctis_manager.
package main

import (
	"context"
	"os"
	"os/signal"
	"path/filepath"
	"syscall"

	"github.com/loteran/arctis-sound-manager/go/internal/streamguard"
	"github.com/loteran/arctis-sound-manager/go/internal/videorouter"
)

func main() {
	log := streamguard.NewLogger(streamguard.INFO)
	home, err := os.UserHomeDir()
	if err != nil {
		log.Errorf("Error: %s", err)
		os.Exit(1)
	}
	pidFile := videorouter.PidFile(home)
	// "asm-router" is what the Python looks for; an instance of this binary
	// installed under another name must be recognised as well.
	names := []string{videorouter.ExeName}
	if self := filepath.Base(os.Args[0]); self != videorouter.ExeName && self != "" {
		names = append(names, self)
	}
	ok, err := streamguard.AcquireSingleton(pidFile, names, streamguard.ProcRoot, os.Getpid(), log)
	if err != nil {
		log.Errorf("%s", err)
		os.Exit(1)
	}
	if !ok {
		os.Exit(0)
	}

	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	r := videorouter.NewRouter(home, log)
	r.Tools.Log = log.Slog()
	err = r.Run(ctx, videorouter.ConnectPactl)
	stop()
	streamguard.ReleaseSingleton(pidFile)
	if err != nil {
		log.Errorf("%s", err)
		os.Exit(1)
	}
}
