// asm-daemon is scripts/daemon.py: the headset daemon — device lifecycle,
// the Sonar audio chain, the loopback watchdog, sleep/resume and the
// D-Bus Status / Settings / Config interfaces.
package main

import (
	"context"
	"errors"
	"flag"
	"fmt"
	"log/slog"
	"os"
	"os/signal"
	"path/filepath"
	"runtime/debug"
	"strings"
	"syscall"
	"time"

	"github.com/loteran/arctis-sound-manager/go/internal/assets"
	"github.com/loteran/arctis-sound-manager/go/internal/autostart"
	"github.com/loteran/arctis-sound-manager/go/internal/bugreport"
	"github.com/loteran/arctis-sound-manager/go/internal/core"
	"github.com/loteran/arctis-sound-manager/go/internal/daemon"
	"github.com/loteran/arctis-sound-manager/go/internal/dbussvc"
	"github.com/loteran/arctis-sound-manager/go/internal/device"
	"github.com/loteran/arctis-sound-manager/go/internal/devoverride"
	"github.com/loteran/arctis-sound-manager/go/internal/devstate"
	"github.com/loteran/arctis-sound-manager/go/internal/general"
	"github.com/loteran/arctis-sound-manager/go/internal/health"
	"github.com/loteran/arctis-sound-manager/go/internal/hrir"
	"github.com/loteran/arctis-sound-manager/go/internal/i18n"
	"github.com/loteran/arctis-sound-manager/go/internal/loopback"
	"github.com/loteran/arctis-sound-manager/go/internal/oled"
	"github.com/loteran/arctis-sound-manager/go/internal/profile"
	"github.com/loteran/arctis-sound-manager/go/internal/pw"
	"github.com/loteran/arctis-sound-manager/go/internal/pwconf"
	"github.com/loteran/arctis-sound-manager/go/internal/sonarrt"
	"github.com/loteran/arctis-sound-manager/go/internal/svc"
	"github.com/loteran/arctis-sound-manager/go/internal/version"
	"github.com/loteran/arctis-sound-manager/go/internal/watchdog"
)

func logLevel() slog.Level {
	switch strings.ToUpper(os.Getenv("ARCTIS_LOG_LEVEL")) {
	case "DEBUG":
		return slog.LevelDebug
	case "WARNING", "WARN":
		return slog.LevelWarn
	case "ERROR", "CRITICAL":
		return slog.LevelError
	}
	return slog.LevelInfo
}

// singleInstanceLock is _single_instance_lock: flock on
// $XDG_RUNTIME_DIR/arctis-manager.lock, held for the process's lifetime.
func singleInstanceLock(log *slog.Logger, s *svc.Controller) *os.File {
	dir := os.Getenv("XDG_RUNTIME_DIR")
	if dir == "" {
		dir = fmt.Sprintf("/tmp/arctis-%d", os.Getuid())
	}
	if err := os.MkdirAll(dir, 0o755); err != nil {
		log.Warn(fmt.Sprintf("could not open the single-instance lock: %v", err))
		return nil
	}
	f, err := os.OpenFile(filepath.Join(dir, "arctis-manager.lock"), os.O_WRONLY|os.O_CREATE|os.O_TRUNC, 0o644)
	if err != nil {
		log.Warn(fmt.Sprintf("could not open the single-instance lock: %v", err))
		return nil
	}
	if err := syscall.Flock(int(f.Fd()), syscall.LOCK_EX|syscall.LOCK_NB); err != nil {
		f.Close()
		stop := "systemctl --user stop arctis-manager.service"
		if s.DetectInit() == "dinit" {
			stop = "dinitctl stop arctis-manager"
		}
		log.Error(fmt.Sprintf("Another asm-daemon already holds the runtime lock in %s — refusing "+
			"to start, so this process does not tear down the running daemon's "+
			"audio channels. Stop it with `%s` or `pkill -f asm-daemon` and retry.", dir, stop))
		os.Exit(1)
	}
	return f
}

var companionServices = [][3]string{
	{"arctis-video-router", "media router", "manual routing choices are remembered again"},
	{"arctis-stream-guard", "stream guard", "muted channels stay out of screen shares again"},
}

// ensureCompanions is _ensure_media_router_running.
func ensureCompanions(log *slog.Logger, s *svc.Controller) {
	if !s.ManagerAvailable() {
		return
	}
	for _, c := range companionServices {
		unit, label, consequence := c[0], c[1], c[2]
		if s.IsActive(unit) {
			continue
		}
		if !s.IsEnabled(unit) {
			log.Debug(label + " is disabled — leaving it stopped")
			continue
		}
		log.Warn(fmt.Sprintf("%s is enabled but not running (stopped with a previous ASM "+
			"session?) — starting it so %s", label, consequence))
		s.Start(svc.Opts{Timeout: 10 * time.Second}, unit)
	}
}

func loadProfiles(log *slog.Logger) []*profile.Profile {
	ps, errs := profile.LoadAll(profile.DefaultDirs(assets.Devices()))
	for _, err := range errs {
		log.Error("skipping invalid device YAML", "err", err)
	}
	return ps
}

func main() {
	verify := flag.Bool("verify-setup", false, "run preflight checks and exit")
	showVersion := flag.Bool("version", false, "print the version and exit")
	busName := flag.String("bus-name", dbussvc.BusName, "D-Bus name to claim")
	flag.Parse()
	if *showVersion {
		fmt.Println(version.Version)
		return
	}

	log := slog.New(slog.NewTextHandler(os.Stderr, &slog.HandlerOptions{Level: logLevel()}))
	slog.SetDefault(log)
	// sys.excepthook: write the crash report, then die as before.
	defer func() {
		if r := recover(); r != nil {
			log.Error("Unhandled exception — writing crash report", "panic", r)
			tb := fmt.Sprintf("panic: %v\n\n%s", r, debug.Stack())
			bs := bugreport.Default()
			bs.Version = version.Version
			bs.WriteCrashReport(tb, "daemon")
			panic(r)
		}
	}()
	hrir.Dir = assets.Dir("ASM_HRIR_DIR", "hrir_assets")

	if *verify {
		os.Exit(verifySetup(log))
	}

	log.Info("-------------------------------")
	log.Info("- Arctis Sound Manager is starting. -")
	log.Info(fmt.Sprintf("-%27s  -", "v "+version.Version))
	log.Info("-------------------------------")

	home, _ := os.UserHomeDir()
	cfgDir := assets.ConfigDir()
	tools := pw.NewTools(cfgDir)
	tools.Log = log
	services := svc.New(log)
	services.BeginReconfig = func() error {
		return tools.ReconfigBegin(pw.ReconfigMarkerPath(os.Getenv("XDG_RUNTIME_DIR"), home), pw.DefaultReconfigWindowS)
	}
	services.QuiesceFilterChain = func() error { tools.QuiesceFilterChain(); return nil }

	lock := singleInstanceLock(log, services)
	defer func() {
		if lock != nil {
			lock.Close()
		}
	}()

	devoverride.LogReport(log, devoverride.Reconcile(log, filepath.Join(cfgDir, "devices"), assets.Devices(), false),
		filepath.Join(cfgDir, "devices"))

	autostart.New(log).MigrateLegacyGUIAutostart()

	if !udevRulesValid(log) {
		log.Warn("udev rules are missing or invalid — USB access may fail (errno 13). Run: sudo asm-cli udev write-rules --force --reload")
	}

	if tools.ExemptFromSoftwareDSPHiding(pw.HostRoots(), home, os.Getenv, func(k, v string) { os.Setenv(k, v) }) {
		log.Info("WirePlumber hide-parent rule found — ASM's tools run with PIPEWIRE_CONFIG_NAME=" + tools.PipewireConfigName)
	}

	ensureCompanions(log, services)

	gs := general.Load(log, hrir.Valid)
	profiles := loadProfiles(log)

	// Sonar runtime.
	env := &pwconf.Env{Home: home, Log: log, Absent: &pwconf.AbsentOutputs{}}
	rt := sonarrt.New(env, tools, sonarrt.ControllerServices(services))
	rt.ASMVersion = version.Version
	rt.Log = log
	plugins := &sonarrt.Plugins{Home: home, Run: tools.Run, Log: log}
	rt.InstallEnvHooks(plugins)
	sr := &core.SonarRT{RT: rt, General: gs}

	// CoreEngine.
	c := core.New(log)
	c.Tools, c.Svc, c.General, c.Profiles = tools, services, gs, profiles
	c.Loops = loopback.NewManager(log)
	c.Hush = core.NewHush(tools.Run, log)
	c.Hush.ChannelOutputs = sr.ChannelOutputs
	c.Sonar = core.CoreSonar{SonarRT: sr}
	c.Ops = loopback.NewOps(&core.LoopbackBackend{C: c, Sonar: c.Sonar}, nil, log)
	c.ConfDir = pw.WireplumberConfDir(home)
	c.ConnectedIDs = func() []string {
		var ids []string
		for _, d := range device.Connected(c.Profiles) {
			ids = append(ids, d["id"])
		}
		return ids
	}

	queue := &core.AudioQueue{Log: log}
	ah := health.NewAudioHealth(health.Monotonic, health.WallClock, health.RestartAudioService(services), log)
	ticker := &health.Ticker{
		Health:        ah,
		PulseTimeouts: queue.Timeouts,
		AutoRepair: func() bool {
			b, ok := gs.Get("auto_repair_audio").(bool)
			return !ok || b
		},
		IsActive: services.IsActive,
		Log:      log,
	}
	wdEngine := &core.WatchdogEngine{C: c, Health: ticker, Queue: queue, BT: core.NewBTReconnector(log)}
	wd := &watchdog.Watchdog{E: wdEngine, L: c.Loops, D: devstate.Default,
		S: core.WatchdogSonar{SonarRT: sr}, P: tools, C: core.RealClock{}, Log: log}
	c.Redirect = wd

	d := &daemon.Daemon{Profiles: profiles, Log: log, General: gs, Audio: c}
	weather := oled.NewWeatherService(log)
	c.NewOLED = func(e *device.Engine) (core.OLED, error) { return c.StartOLED(e, weather) }
	d.ShowSplash = c.ShowSplash
	d.PhysicalOut = devstate.PhysicalOutGame
	d.ReconcileRouting = func() {
		if err := wd.ReconcileAudioRoutingForPowerState(); err != nil {
			log.Warn("post-wake routing check failed", "err", err)
		}
	}
	d.ListOptions = func(name string) []any {
		var opts []pw.Option
		switch name {
		case "pulse_audio_devices", "external_audio_devices":
			opts = pw.BuildSinkOptions(tools.SinkListWrapper(), name)
		case "pulse_audio_sources":
			tr := i18n.Translator()
			trv := func(k string) string { return tr("settings_values", k) }
			gen := c.GenericDevices()
			label := pw.MicroAutoLabel(trv, gen != nil, gen["input"], d.Engine() != nil)
			opts = tools.GetPulseAudioSourcesOptions(label, trv("micro_source_manual"))
		default:
			return nil
		}
		out := make([]any, len(opts))
		for i, o := range opts {
			out[i] = map[string]string{"id": o.ID, "name": o.Name}
		}
		return out
	}
	d.OnGeneralChange = func(name string, v any) {
		if strings.HasPrefix(name, "oled_") || strings.HasPrefix(name, "weather_") {
			c.OLEDSettingChanged(name)
			return
		}
		switch name {
		case "pipewire_quantum":
			q, _ := v.(int)
			tools.ApplyForceQuantum(q)
		case "redirect_audio_on_disconnect", "redirect_audio_on_disconnect_device":
			if err := wd.FollowDisconnectTarget(); err != nil {
				log.Warn("Could not follow the new disconnect device", "err", err)
			}
		case "output_balance_enabled", "output_volume_left", "output_volume_right":
			c.ApplyOutputBalance()
		case "aux_enabled":
			log.Info(fmt.Sprintf("aux_enabled set to %v — reconfiguring virtual sinks", v))
			c.ReconfigureChannels(d.Engine())
		case "streamer_mode":
			log.Info(fmt.Sprintf("streamer_mode set to %v — applying", v))
			c.ApplyStreamerMode()
		case "usb_transport":
			log.Info(fmt.Sprintf("usb_transport set to %v — re-acquiring the headset", v))
			d.Reattach()
		case "preferred_device":
			log.Info(fmt.Sprintf("preferred_device set to %v — reconfiguring virtual sinks", v))
			d.Reattach()
		}
	}

	audio := &core.DbusAudio{C: c, SR: sr, Health: ah, Ticker: ticker, Engine: d.Engine,
		LoadProfiles: func() []*profile.Profile { return loadProfiles(log) },
		SetProfiles:  func(ps []*profile.Profile) { d.Profiles = ps }}

	stop := make(chan struct{})
	ctx, cancel := context.WithCancel(context.Background())

	sig := make(chan os.Signal, 1)
	signal.Notify(sig, syscall.SIGINT, syscall.SIGTERM)
	go func() {
		s := <-sig
		name := "SIGTERM"
		if s == syscall.SIGINT {
			name = "SIGINT"
		}
		log.Info("Received " + name + " — shutting down.")
		c.Stop()
		cancel()
		close(stop)
	}()

	c.Start()
	go d.WatchSleep(stop)
	go func() {
		if err := wd.Run(ctx); err != nil && !errors.Is(err, context.Canceled) {
			log.Warn("loopback watchdog ended", "err", err)
		}
	}()
	go health.XrunLoop{
		Stopping:   wdEngine.Stopping,
		QuantumSet: func() bool { q, _ := gs.Get("pipewire_quantum").(int); return q != 0 },
		Sample: func() (map[string]int, error) {
			out := map[string]int{}
			for k, v := range tools.GetXrunCounts(health.XrunNodeFragments) {
				out[k] = int(v)
			}
			return out, nil
		},
		Notify: func() {
			health.NotifyXruns(func(argv []string, t time.Duration) error {
				_, err := tools.Run.Run(pw.Cmd{Argv: argv, Timeout: t})
				return err
			}, log)
		},
		Log: log,
	}.Run(ctx)

	conn, err := dbussvc.Serve(d, audio, *busName, log, stop)
	if err != nil {
		log.Error(err.Error())
		c.Stop()
		os.Exit(1)
	}
	defer conn.Close()

	d.Run(stop)
	log.Info("daemon stopped")
}
