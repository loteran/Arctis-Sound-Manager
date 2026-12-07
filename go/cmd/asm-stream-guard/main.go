// Command asm-stream-guard is the Go port of scripts/stream_guard.py: keep
// audio that is not on an allowed Arctis channel out of Discord's screen
// share. Like the Python entry point it takes no arguments (any given are
// ignored) and reads ~/.config/arctis_manager/stream_guard.json.
package main

import (
	"context"
	"os"
	"os/signal"
	"path/filepath"
	"syscall"

	"github.com/loteran/arctis-sound-manager/go/internal/pw"
	"github.com/loteran/arctis-sound-manager/go/internal/streamguard"
)

func main() {
	log := streamguard.NewLogger(streamguard.INFO)
	home, err := os.UserHomeDir()
	if err != nil {
		log.Errorf("Error: %s", err)
		os.Exit(1)
	}
	pidFile := streamguard.PidFile(home)
	names := []string{streamguard.ExeName}
	if self := filepath.Base(os.Args[0]); self != streamguard.ExeName && self != "" {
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
	defer streamguard.ReleaseSingleton(pidFile)

	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	g := &streamguard.Guard{
		Tools:      pw.NewTools(filepath.Join(home, ".config", "arctis_manager")),
		Log:        log,
		ConfigPath: streamguard.ConfigFile(home),
		Spawn:      streamguard.SpawnPwMon,
	}
	g.Run(ctx)
}
