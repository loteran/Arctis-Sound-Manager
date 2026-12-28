//! The daemon over CoreAudio and launchd.

use crate::{DEVICE, Options, load_profiles};
use asm_base::{Clock, Cmd, Output, RealClock, RunError, Runner, assets, run};
use asm_core::task::{guarded, supervise};
use asm_core::{Core, Hush, Parts, SonarRuntime, hush_state_file};
use asm_daemon::macos::{Around, MacDesktop, MacInterface, MacSound, Sleep};
use asm_daemon::{Daemon, Headphones, Pace};
use asm_general::Settings;
use asm_health::AudioHealth;
use asm_loopback::Manager;
use asm_macos::coreaudio::CoreAudio;
use asm_macos::softeq::SoftEq;
use asm_macos::{bus, power, service};
use asm_oled::WeatherService;
use asm_pw::Tools;
use asm_sonarrt::Runtime;
use asm_svc::Controller;
use asm_watchdog::ThreadTimers;
use std::process::ExitCode;
use std::sync::Arc;

/// The PipeWire tools the shared parts know of are not here; not even one of
/// that name (a pactl of Homebrew's) is ASM's to call.
struct NoTools;

impl Runner for NoTools {
    fn run(&self, cmd: &Cmd) -> Result<Output, RunError> {
        Err(RunError::NotFound(cmd.argv.first().cloned().unwrap_or_default()))
    }
    fn look_path(&self, _: &str) -> bool {
        false
    }
}

/// Has to run before any thread exists.
pub fn prepare() {
    // SAFETY: the only thread so far is this one.
    unsafe { bus::prepare() };
}

pub fn serve(options: Options, signals: run::Signals, (): ()) -> ExitCode {
    let _lock = match service::become_daemon() {
        Ok(Some(lock)) => Some(lock),
        Ok(None) => {
            log::error!("Another asm-daemon runs already. Stop it with `pkill -x asm-daemon` and retry.");
            // The app and launchd may both start one at login: launchd is not
            // to try again and again.
            return ExitCode::SUCCESS;
        }
        Err(e) => {
            log::warn!("could not open the single-instance lock: {e}");
            None
        }
    };
    service::runtime_info();

    let (home, config_dir) = (assets::home(), assets::config_dir());
    let clock: Arc<dyn Clock> = Arc::new(RealClock);
    let overrides = config_dir.join("devices");
    asm_devoverride::log_report(&asm_devoverride::reconcile(&overrides, &assets::devices()), &overrides);

    let runner: Arc<dyn Runner> = Arc::new(NoTools);
    let tools = Arc::new(Tools::with(runner.clone(), clock.clone(), config_dir.clone()));
    let services = Arc::new(Controller::new());
    let general = Arc::new(Settings::load(Some(asm_hrir::valid)));
    let env = asm_pwconf::Env::new(home.clone());
    let runtime = Runtime::new(env.clone(), tools.clone(), services.clone());
    let core = Core::new(
        Parts {
            tools,
            services,
            general: general.clone(),
            loopbacks: Arc::new(Manager::default()),
            hush: Hush::new(runner, Arc::new(|_| None), Arc::new(ThreadTimers), hush_state_file(&home)),
            sonar: Arc::new(SonarRuntime::new(runtime, general.clone(), &DEVICE)),
            health: Arc::new(AudioHealth::new(clock, Box::new(|_| false))),
            weather: Arc::new(WeatherService::new()),
            desktop: Arc::new(MacDesktop),
            device: &DEVICE,
            connected: asm_device::connected,
            wireplumber_dir: asm_pw::wireplumber_conf_dir(&home),
            config_dir: config_dir.clone(),
            reconfig_marker: asm_pw::reconfig_marker_path(),
        },
        load_profiles(),
    );

    let ca = Arc::new(CoreAudio);
    let around = Around { general: general.clone(), device: &DEVICE };
    let eq = Arc::new(SoftEq::new(ca.clone(), env, around));
    let sound = MacSound::new(core.clone(), ca, eq.clone());
    let daemon = Daemon::new(sound.clone(), Arc::new(Headphones(core)), general, Pace::default(), config_dir);

    asm_watch::start("daemon");
    std::thread::spawn({
        let (sound, daemon) = (sound.clone(), daemon.clone());
        move || {
            let name = if signals.wait() == libc::SIGINT { "SIGINT" } else { "SIGTERM" };
            log::info!("Received {name} — shutting down.");
            // Even when this fails the daemon has to end.
            guarded("giving the sound back", || sound.shut_down());
            daemon.stop();
        }
    });
    supervise("sleep watch", {
        let daemon = daemon.clone();
        move || power::run(Arc::new(Sleep(daemon.clone())))
    });

    let interface = MacInterface { sound: sound.clone(), daemon: daemon.clone(), load_profiles };
    match asm_dbussvc::serve(Arc::new(interface), &options.bus_name) {
        Ok(service) => daemon.on_status(move |status| service.status_changed(status)),
        Err(e) => {
            log::error!("{e}");
            return ExitCode::FAILURE;
        }
    }
    // Only now: a daemon that cannot answer leaves the sound alone.
    supervise("soft EQ", move || eq.run(|| sound.apply_balance()));
    daemon.run();
    log::info!("daemon stopped");
    ExitCode::SUCCESS
}

/// What `--verify-setup` looks at here; the number of problems.
pub fn verify() -> usize {
    use asm_macos::coreaudio::{AudioSystem, Listening, Side};
    use asm_macos::routing::{LOOPBACK_2CH, LOOPBACK_16CH};
    prepare();
    let mut issues = 0;
    let mut check = |ok: bool, what: &str, without: &str| {
        if ok {
            log::info!("{what}: OK");
        } else {
            log::warn!("{what}: MISSING — {without}");
            issues += 1;
        }
    };
    let on_bus = std::env::var("DBUS_SESSION_BUS_ADDRESS").is_ok_and(|a| !a.is_empty());
    check(on_bus, "D-Bus session bus", "the app cannot reach the daemon. Install: brew install dbus");
    let outputs = CoreAudio.devices(Side::Output).unwrap_or_default();
    let has = |name: &str| outputs.iter().any(|d| d.name == name);
    check(has(LOOPBACK_2CH), LOOPBACK_2CH, "no soft EQ on the sound. Install: brew install blackhole-2ch");
    check(has(LOOPBACK_16CH), LOOPBACK_16CH, "no soft EQ on the microphone, no 7.1. Install: brew install blackhole-16ch");
    let allowed = CoreAudio.may_listen() != Listening::Denied;
    check(allowed, "Microphone permission", "no soft EQ. Allow it in System Settings › Privacy & Security › Microphone");
    issues
}
