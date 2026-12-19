// asm-go is the Go port of ASM's headset side. Subcommands:
//
//	asm-go profiles          list the device profiles that load
//	asm-go status            read the headset status once (read-only query)
//	asm-go set NAME VALUE    change one headset setting
package main

import (
	"encoding/json"
	"flag"
	"fmt"
	"log/slog"
	"os"
	"os/signal"
	"path/filepath"
	"sort"
	"strconv"
	"syscall"
	"time"

	"github.com/loteran/arctis-sound-manager/go/internal/daemon"
	"github.com/loteran/arctis-sound-manager/go/internal/dbussvc"
	"github.com/loteran/arctis-sound-manager/go/internal/device"
	"github.com/loteran/arctis-sound-manager/go/internal/general"
	"github.com/loteran/arctis-sound-manager/go/internal/hrir"
	"github.com/loteran/arctis-sound-manager/go/internal/profile"
)

func srcDevicesDir() string {
	if d := os.Getenv("ASM_DEVICES_DIR"); d != "" {
		return d
	}
	exe, _ := os.Executable()
	// Repository layout: go/bin/asm-go -> src/arctis_sound_manager/devices
	cand := filepath.Join(filepath.Dir(exe), "..", "..", "src", "arctis_sound_manager", "devices")
	if st, err := os.Stat(cand); err == nil && st.IsDir() {
		return cand
	}
	return "/usr/share/arctis-sound-manager/devices"
}

// assetDir finds a data directory shipped next to the Python package.
func assetDir(env, name string) string {
	if d := os.Getenv(env); d != "" {
		return d
	}
	exe, _ := os.Executable()
	cand := filepath.Join(filepath.Dir(exe), "..", "..", "src", "arctis_sound_manager", name)
	if st, err := os.Stat(cand); err == nil && st.IsDir() {
		return cand
	}
	matches, _ := filepath.Glob("/usr/lib/python3*/site-packages/arctis_sound_manager/" + name)
	if len(matches) > 0 {
		return matches[len(matches)-1]
	}
	return filepath.Join("/usr/share/arctis-sound-manager", name)
}

func main() {
	hrir.Dir = assetDir("ASM_HRIR_DIR", "hrir_assets")
	log := slog.New(slog.NewTextHandler(os.Stderr, &slog.HandlerOptions{Level: slog.LevelInfo}))
	if len(os.Args) < 2 {
		fmt.Fprintln(os.Stderr, "usage: asm-go profiles | status | set NAME VALUE")
		os.Exit(2)
	}
	profiles, errs := profile.LoadAll(profile.DefaultDirs(srcDevicesDir()))
	for _, err := range errs {
		log.Error("skipping invalid device YAML", "err", err)
	}

	switch os.Args[1] {
	case "profiles":
		for _, p := range profiles {
			ids := ""
			for _, id := range p.ProductIDs {
				ids += fmt.Sprintf(" %04x", id)
			}
			fmt.Printf("%-45s %04x:%s  (%s)\n", p.Name, p.VendorID, ids, filepath.Base(p.File))
		}
		fmt.Printf("%d profiles, %d invalid\n", len(profiles), len(errs))

	case "status":
		e := mustAttach(profiles, log)
		defer e.Close()
		if err := e.RequestStatus(); err != nil {
			fail(err)
		}
		deadline := time.Now().Add(1500 * time.Millisecond)
		stop := make(chan struct{})
		go func() { time.Sleep(time.Until(deadline)); close(stop) }()
		e.ReadLoop(stop)
		printJSON(map[string]any{
			"device":   e.Profile.Name,
			"online":   e.Online(),
			"status":   e.Status(),
			"settings": e.Store.All(),
		})

	case "set":
		if len(os.Args) != 4 {
			fail(fmt.Errorf("usage: asm-go set NAME VALUE"))
		}
		v, err := strconv.Atoi(os.Args[3])
		if err != nil {
			fail(err)
		}
		e := mustAttach(profiles, log)
		defer e.Close()
		if err := e.SetSetting(os.Args[2], v); err != nil {
			fail(err)
		}

	case "daemon":
		fs := flag.NewFlagSet("daemon", flag.ExitOnError)
		busName := fs.String("bus-name", dbussvc.BusName, "D-Bus name to claim")
		readOnly := fs.Bool("read-only", false, "only query status; never send init or settings")
		fs.Parse(os.Args[2:])
		d := &daemon.Daemon{Profiles: profiles, Log: log, ReadOnly: *readOnly,
			General: general.Load(log, hrir.Valid)}
		stop := make(chan struct{})
		conn, err := dbussvc.Serve(d, nil, *busName, log, stop)
		if err != nil {
			fail(err)
		}
		defer conn.Close()
		log.Info("daemon started", "bus", *busName, "read_only", *readOnly)
		sig := make(chan os.Signal, 1)
		signal.Notify(sig, syscall.SIGINT, syscall.SIGTERM)
		go func() { <-sig; close(stop) }()
		d.Run(stop)
		log.Info("daemon stopped")

	default:
		fail(fmt.Errorf("unknown command %q", os.Args[1]))
	}
}

func mustAttach(profiles []*profile.Profile, log *slog.Logger) *device.Engine {
	e, err := device.Attach(profiles, "", log)
	if err != nil {
		fail(err)
	}
	return e
}

func printJSON(v map[string]any) {
	keys := make([]string, 0, len(v))
	for k := range v {
		keys = append(keys, k)
	}
	sort.Strings(keys)
	enc := json.NewEncoder(os.Stdout)
	enc.SetIndent("", "  ")
	enc.Encode(v)
}

func fail(err error) {
	fmt.Fprintln(os.Stderr, "asm-go:", err)
	os.Exit(1)
}
