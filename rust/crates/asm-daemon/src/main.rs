//! asm-daemon: drives the headset, carries its channels, and answers the GUI
//! on the session bus.

mod verify;

use asm_autostart::Autostart;
use asm_base::activity::{self, Kind};
use asm_base::{Clock, ExecRunner, RealClock, Runner, VERSION, assets, logging, run};
use asm_core::task::{spawn, supervise};
use asm_core::{Ducking, Core, Hush, Parts, SonarRuntime, hush_state_file};
use asm_daemon::{Daemon, Headphones, Interface, Pace, Sound};
use asm_devstate::State as DeviceState;
use asm_general::Settings;
use asm_health::{AudioHealth, XrunSample};
use asm_loopback::Manager;
use asm_oled::WeatherService;
use asm_profile::Profile;
use asm_pulselive::PulseRunner;
use asm_pw::{DEFAULT_RECONFIG_WINDOW_S, Tools, host_roots};
use asm_pwlive::Live;
use asm_session::{DBusCaller, DesktopSession};
use asm_sonarrt::{GraphHost, Plugins, Runtime};
use asm_svc::{Controller, Init, Opts, system_which};
use asm_udevcheck::Status;
use asm_watchdog::{ThreadTimers, Watchdog};
use std::fs::{File, TryLockError};
use std::path::PathBuf;
use std::process::ExitCode;
use std::sync::{Arc, LazyLock};
use std::time::Duration;

/// Which nodes the headset plays through, for the whole process.
static DEVICE: LazyLock<DeviceState> = LazyLock::new(DeviceState::default);

const USAGE: &str = "\
Usage: asm-daemon [options]
  --verify-setup      run preflight checks and exit
  --version           print the version and exit
  --bus-name <name>   D-Bus name to claim";

struct Options {
    verify: bool,
    bus_name: String,
}

fn options(args: impl Iterator<Item = String>) -> Result<Options, ExitCode> {
    let mut out = Options { verify: false, bus_name: asm_dbussvc::BUS_NAME.into() };
    let mut args = args.skip(1);
    while let Some(arg) = args.next() {
        let name = arg.strip_prefix("--").or(arg.strip_prefix('-')).unwrap_or_default();
        let (name, value) = name.split_once('=').map_or((name, None), |(n, v)| (n, Some(v.to_string())));
        match name {
            "verify-setup" => out.verify = true,
            "version" => {
                println!("{VERSION}");
                return Err(ExitCode::SUCCESS);
            }
            "h" | "help" => {
                println!("{USAGE}");
                return Err(ExitCode::SUCCESS);
            }
            "bus-name" => match value.or_else(|| args.next()) {
                Some(v) => out.bus_name = v,
                None => {
                    eprintln!("--bus-name needs a name\n{USAGE}");
                    return Err(ExitCode::from(2));
                }
            },
            _ => {
                eprintln!("unknown argument: {arg}\n{USAGE}");
                return Err(ExitCode::from(2));
            }
        }
    }
    Ok(out)
}

/// Err when another daemon runs; None when that cannot be found out.
fn lock_instance(services: &Controller) -> Result<Option<File>, ()> {
    let dir = std::env::var_os("XDG_RUNTIME_DIR").filter(|d| !d.is_empty()).map_or_else(
        // SAFETY: getuid only returns a number.
        || PathBuf::from(format!("/tmp/arctis-{}", unsafe { libc::getuid() })),
        PathBuf::from,
    );
    let opened = std::fs::create_dir_all(&dir).and_then(|()| File::create(dir.join("arctis-manager.lock")));
    let lock = opened.and_then(|f| match f.try_lock() {
        Ok(()) => Ok(Some(f)),
        Err(TryLockError::WouldBlock) => Ok(None),
        Err(TryLockError::Error(e)) => Err(e),
    });
    match lock {
        Ok(Some(f)) => Ok(Some(f)),
        Ok(None) => {
            let stop = match services.init() {
                Init::Dinit => "dinitctl stop arctis-manager",
                _ => "systemctl --user stop arctis-manager.service",
            };
            log::error!(
                "Another asm-daemon already holds the runtime lock in {} — refusing to start, so this process does \
                 not tear down the running daemon's audio channels. Stop it with `{stop}` or `pkill -f asm-daemon` \
                 and retry.",
                dir.display()
            );
            Err(())
        }
        Err(e) => {
            log::warn!("could not open the single-instance lock: {e}");
            Ok(None)
        }
    }
}

/// Starts the services that belong to the daemon and are enabled.
fn ensure_companions(services: &Controller) {
    const COMPANIONS: [(&str, &str, &str); 2] = [
        ("arctis-video-router", "media router", "manual routing choices are remembered again"),
        ("arctis-stream-guard", "stream guard", "muted channels stay out of screen shares again"),
    ];
    if !services.manager_available() {
        return;
    }
    for (unit, label, consequence) in COMPANIONS {
        if services.is_active(unit) {
            continue;
        }
        if !services.is_enabled(unit) {
            log::debug!("{label} is disabled — leaving it stopped");
            continue;
        }
        log::warn!(
            "{label} is enabled but not running (stopped with a previous ASM session?) — starting it so {consequence}"
        );
        services.start(Opts::timeout(10.0), &[unit]);
    }
}

fn load_profiles() -> Vec<Arc<Profile>> {
    let (profiles, errors) = asm_profile::load_all(&asm_profile::default_dirs(assets::devices()));
    for e in errors {
        log::error!("skipping invalid device YAML: {e}");
    }
    profiles
}

/// Has to run before any thread or PipeWire connection exists.
fn set_environment() -> Option<PathBuf> {
    let name = std::env::var("PIPEWIRE_CONFIG_NAME").unwrap_or_default();
    let config = asm_pw::exempt_from_software_dsp_hiding(&host_roots(), &assets::home(), &name);
    // SAFETY: the only thread so far is this one.
    unsafe {
        // pactl translates what is parsed here.
        std::env::set_var("LC_ALL", "C.UTF-8");
        if let Some(path) = &config {
            std::env::set_var("PIPEWIRE_CONFIG_NAME", path);
        }
    }
    config
}

fn main() -> ExitCode {
    let options = match options(std::env::args()) {
        Ok(o) => o,
        Err(code) => return code,
    };
    logging::init(logging::Style::Text, logging::env_level(20));
    if options.verify {
        return verify::run();
    }
    // Before any thread exists, so all of them inherit the mask.
    let signals = run::block_signals(&[libc::SIGINT, libc::SIGTERM]);
    let config_name = set_environment();
    std::panic::set_hook(Box::new(|p| {
        let report = format!("{p}\n\n{}", std::backtrace::Backtrace::force_capture());
        log::error!("{report}");
        // The daemon outlives any other thread.
        if std::thread::current().name() == Some("main") {
            asm_bugreport::Machine::new().write_crash_report(&report, "daemon");
        }
    }));
    serve(options, signals, config_name)
}

fn serve(options: Options, signals: run::Signals, config_name: Option<PathBuf>) -> ExitCode {
    log::info!("-------------------------------");
    log::info!("- Arctis Sound Manager is starting. -");
    log::info!("-{:>27}  -", VERSION);
    log::info!("-------------------------------");

    let (home, config_dir) = (assets::home(), assets::config_dir());
    let clock: Arc<dyn Clock> = Arc::new(RealClock);
    let runner: Arc<dyn Runner> = Arc::new(PulseRunner::new(Arc::new(ExecRunner)));

    let mut services = Controller::new();
    let Ok(_lock) = lock_instance(&services) else { return ExitCode::FAILURE };

    let overrides = config_dir.join("devices");
    asm_devoverride::log_report(&asm_devoverride::reconcile(&overrides, &assets::devices()), &overrides);
    Autostart::new().migrate_legacy_gui_autostart();
    if asm_udevcheck::status() != Status::Ok {
        log::warn!(
            "udev rules are missing or invalid — USB access may fail (errno 13). Run: sudo asm-cli udev write-rules \
             --force --reload"
        );
    }

    let live = Arc::new(Live::start());
    let plugins = Plugins::new(home.clone(), runner.clone());
    let mut tools = Tools::with(runner.clone(), clock.clone(), config_dir.clone()).with_live(live.clone());
    tools.host_exec = plugins.host_exec().unwrap_or_default();
    if let Some(path) = config_name {
        tools.pipewire_config_name = path.to_string_lossy().into_owned();
        log::info!(
            "WirePlumber hide-parent rule found — ASM's tools run with PIPEWIRE_CONFIG_NAME={}",
            tools.pipewire_config_name
        );
    }
    let tools = Arc::new(tools);
    let marker = asm_pw::reconfig_marker_path();
    services.begin_reconfig = Some(Box::new({
        let (tools, marker) = (tools.clone(), marker.clone());
        move || tools.reconfig_begin(&marker, DEFAULT_RECONFIG_WINDOW_S).map_err(|e| e.to_string())
    }));
    services.quiesce_filter_chain = Some(Box::new({
        let tools = tools.clone();
        move || {
            tools.quiesce_filter_chain();
            Ok(())
        }
    }));
    let services = Arc::new(services);
    ensure_companions(&services);

    let general = Arc::new(Settings::load(Some(asm_hrir::valid)));
    let mut env = asm_pwconf::Env::new(home.clone());
    env.host = Arc::new(GraphHost::new(tools.clone(), plugins));
    let runtime = Runtime::new(env, tools.clone(), services.clone());
    let sonar = Arc::new(SonarRuntime::new(runtime, general.clone(), &DEVICE));

    let timers = Arc::new(ThreadTimers);
    let loopbacks = Arc::new(Manager::default());
    let parts = Parts {
        tools: tools.clone(),
        services: services.clone(),
        general: general.clone(),
        loopbacks: loopbacks.clone(),
        hush: Hush::new(runner.clone(), system_which(), timers.clone(), hush_state_file(&home)),
        sonar: sonar.clone(),
        health: Arc::new(AudioHealth::new(clock.clone(), asm_health::restart_service(services))),
        weather: Arc::new(WeatherService::new()),
        desktop: Arc::new(DesktopSession::new(DBusCaller::default())),
        device: &DEVICE,
        connected: asm_device::connected,
        wireplumber_dir: asm_pw::wireplumber_conf_dir(&home),
        config_dir: config_dir.clone(),
        reconfig_marker: marker,
    };
    let core = Core::new(parts, load_profiles());
    let watchdog =
        Arc::new(Watchdog::new(core.clone(), loopbacks, sonar, tools.clone(), clock, timers));
    core.set_redirect(watchdog.clone());

    let sound = Arc::new(Sound { core: core.clone(), watchdog: watchdog.clone() });
    let headsets = Arc::new(Headphones(core.clone()));
    let daemon = Daemon::new(sound, headsets, general.clone(), Pace::default(), config_dir);

    asm_watch::start("daemon");
    let ducking = Ducking::start(tools.clone(), general.clone());
    std::thread::spawn({
        let (core, daemon) = (core.clone(), daemon.clone());
        move || {
            let name = if signals.wait() == libc::SIGINT { "SIGINT" } else { "SIGTERM" };
            log::info!("Received {name} — shutting down.");
            // Even when this fails the daemon has to end.
            asm_core::task::guarded("stopping the audio", || {
                ducking.stop();
                core.stop();
            });
            daemon.stop();
        }
    });

    core.start();
    supervise("sleep watch", {
        let daemon = daemon.clone();
        move || daemon.watch_sleep()
    });
    supervise("watchdog", {
        let watchdog = watchdog.clone();
        move || watchdog.run()
    });
    supervise("graph watch", {
        let daemon = daemon.clone();
        move || {
            // Not every change: ASM's own links would explain themselves.
            let devices = |graph: &asm_pw::Dump| -> Vec<i64> {
                let of_a_device = |o: &&Arc<asm_base::Value>| {
                    o.get("type").as_str().is_some_and(|t| t.ends_with(":Node"))
                        && !o.get("info").get("props").get("device.id").is_null()
                };
                graph.iter().filter(of_a_device).filter_map(|o| o.get("id").as_i64()).collect()
            };
            let (mut seen, graph) = live.snapshot();
            let mut nodes = devices(&graph);
            loop {
                let now = live.wait_change(seen, Duration::from_secs(3600));
                if now != seen {
                    seen = now;
                    let now = devices(&live.snapshot().1);
                    if now != nodes {
                        activity::note(Kind::Event, "graph:device-node");
                        nodes = now;
                    }
                    daemon.graph_changed();
                }
            }
        }
    });
    spawn("xrun watch", move || {
        asm_health::watch_xruns(
            |seconds| {
                RealClock.sleep(seconds);
                true
            },
            || {
                let graph = || tools.live.as_ref().map(|l| l.snapshot().1);
                if general.get_int("pipewire_quantum") != 0 {
                    XrunSample::Settled
                } else if !graph().is_some_and(|g| asm_pw::application_plays(&g)) {
                    XrunSample::Idle
                } else {
                    activity::note(Kind::Event, "app-stream-running");
                    XrunSample::Counts(tools.get_xrun_counts(&asm_health::XRUN_NODE_FRAGMENTS))
                }
            },
            || asm_health::notify_xruns(runner.as_ref()),
        );
    });

    let interface = Interface { core: core.clone(), watchdog, daemon: daemon.clone(), load_profiles };
    match asm_dbussvc::serve(Arc::new(interface), &options.bus_name) {
        Ok(service) => daemon.on_status(move |status| service.status_changed(status)),
        Err(e) => {
            log::error!("{e}");
            core.stop();
            return ExitCode::FAILURE;
        }
    }
    daemon.run();
    log::info!("daemon stopped");
    ExitCode::SUCCESS
}
