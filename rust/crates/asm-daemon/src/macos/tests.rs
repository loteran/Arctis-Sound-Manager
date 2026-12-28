use super::*;
use asm_base::{Cmd, Output, RealClock, RunError, Runner, assets};
use asm_core::{Hush, Parts, SonarRuntime};
use asm_health::AudioHealth;
use asm_macos::coreaudio::Listening;
use asm_macos::fake::Mac;
use asm_macos::routing::LOOPBACK_2CH;
use asm_macos::softeq::Config;
use asm_oled::WeatherService;
use asm_pw::Tools;
use asm_svc::Controller;
use std::path::Path;
use std::time::Instant;
use tempfile::TempDir;

struct NoTools;
impl Runner for NoTools {
    fn run(&self, cmd: &Cmd) -> Result<Output, RunError> {
        Err(RunError::NotFound(format!("{:?}", cmd.argv)))
    }
}

struct Rig {
    mac: Mac,
    general: Arc<Settings>,
    sound: Arc<MacSound>,
    engine: Arc<Engine>,
    device: &'static DeviceState,
    dir: TempDir,
}

impl Rig {
    fn new(devices: &[&str]) -> Rig {
        let dir = tempfile::tempdir().unwrap();
        let home = dir.path();
        let config = home.join(".config/arctis_manager");
        std::fs::create_dir_all(&config).unwrap();
        let general = Arc::new(Settings::load_from(config.join("general.yaml"), None));
        let device: &'static DeviceState = Box::leak(Box::default());
        let (runner, clock) = (Arc::new(NoTools), Arc::new(RealClock));
        let tools = Arc::new(Tools::with(runner.clone(), clock.clone(), config.clone()));
        let services = Arc::new(Controller::new());
        let env = asm_pwconf::Env::new(home);
        let runtime = asm_sonarrt::Runtime::new(env.clone(), tools.clone(), services.clone());
        let parts = Parts {
            tools,
            services,
            general: general.clone(),
            loopbacks: Arc::default(),
            hush: Hush::new(runner, Arc::new(|_| None), Arc::new(asm_watchdog::ThreadTimers), home.join("hush")),
            sonar: Arc::new(SonarRuntime::new(runtime, general.clone(), device)),
            health: Arc::new(AudioHealth::new(clock, Box::new(|_| false))),
            weather: Arc::new(WeatherService::new()),
            desktop: Arc::new(MacDesktop),
            device,
            connected: |_| Vec::new(),
            wireplumber_dir: home.into(),
            config_dir: config.clone(),
            reconfig_marker: home.join("marker"),
        };
        let core = Core::new(parts, Vec::new());
        let mac = Mac::new(devices);
        let eq = Arc::new(SoftEq::new(Arc::new(mac.clone()), env, Around { general: general.clone(), device }));
        let sound = MacSound::new(core, Arc::new(mac.clone()), eq);

        let profile = asm_profile::load_file(&assets::devices().join("nova_7_perc_battery.yaml")).unwrap();
        let pid = profile.product_ids[0];
        let parts = asm_device::Parts::new(Arc::new(profile), pid, &home.join("set"), home.into(), Arc::new(RealClock));
        let engine = Engine::new(parts);
        let (s, e) = (sound.clone(), Arc::downgrade(&engine));
        engine.on_status_key(move |key, value| s.on_status_key(&e.upgrade().unwrap(), key, value));
        Rig { mac, general, sound, engine, device, dir }
    }
    fn config(&self) -> std::path::PathBuf {
        self.dir.path().join(".config/arctis_manager")
    }
    /// The headset's report with its power and microphone state.
    fn report(&self, on: bool, muted: bool) {
        let mut frame = [0u8; 64];
        (frame[0], frame[1], frame[9]) = (0xb0, if on { 3 } else { 2 }, u8::from(muted));
        assert!(self.engine.handle(&frame));
    }
    fn output(&self) -> String {
        self.mac.default_name(Side::Output)
    }
    fn until(&self, what: &str, done: impl Fn(&Rig) -> bool) {
        let end = Instant::now() + Duration::from_secs(5);
        while !done(self) {
            assert!(Instant::now() < end, "never: {what}");
            std::thread::sleep(Duration::from_millis(2));
        }
    }
}

fn soft_eq(dir: &Path, enabled: bool, mic_enabled: bool) {
    Config { enabled, mic_enabled, ..Config::default() }.save(dir).unwrap();
    std::fs::write(dir.join(".eq_mode"), "sonar").unwrap();
}

#[test]
fn the_sound_follows_the_headset() {
    let rig = Rig::new(&["MacBook Speakers", "TV", "Arctis Nova 7"]);
    for setting in ["redirect_audio_on_connect", "redirect_audio_on_disconnect"] {
        rig.general.set(setting, true).unwrap();
    }
    assert!(rig.sound.configure(&rig.engine));
    rig.report(true, false);
    rig.until("headset on", |r| r.output() == "Arctis Nova 7");
    // Losing touch for a moment changes nothing.
    rig.report(false, false);
    rig.report(true, false);
    std::thread::sleep(OFFLINE_DELAY * 3);
    assert_eq!(rig.output(), "Arctis Nova 7");
    rig.report(false, false);
    rig.until("headset off", |r| r.output() == "MacBook Speakers");
    // Another output is picked meanwhile.
    rig.general.set("redirect_audio_on_disconnect_device", "uid:TV").unwrap();
    rig.sound.follow_disconnect_target();
    assert_eq!(rig.output(), "TV");
    rig.report(true, false);
    rig.until("headset on again", |r| r.output() == "Arctis Nova 7");
    rig.sound.teardown();
    assert_eq!(rig.output(), "TV");
    assert_eq!(rig.sound.online(), None);
}

#[test]
fn nothing_moves_unasked() {
    let rig = Rig::new(&["MacBook Speakers", "Arctis Nova 7"]);
    for setting in ["redirect_audio_on_connect", "redirect_audio_on_disconnect"] {
        rig.general.set(setting, false).unwrap();
    }
    assert!(rig.sound.configure(&rig.engine));
    rig.report(true, false);
    rig.sound.finish(&rig.engine);
    rig.sound.reconcile_routing();
    assert_eq!(rig.output(), "MacBook Speakers");
    rig.sound.teardown();
    assert_eq!(rig.output(), "MacBook Speakers");
}

#[test]
fn a_late_sound_card_is_waited_for() {
    let rig = Rig::new(&["MacBook Speakers"]);
    assert!(!rig.sound.configure(&rig.engine));
    rig.mac.plug("Arctis Nova 7");
    assert!(rig.sound.configure(&rig.engine));
}

#[test]
fn the_soft_eq_stands_in_front() {
    let rig = Rig::new(&["MacBook Speakers", "Arctis Nova 7", LOOPBACK_2CH]);
    rig.general.set("redirect_audio_on_connect", true).unwrap();
    soft_eq(&rig.config(), true, false);
    rig.sound.configure(&rig.engine);
    rig.report(true, false);
    rig.until("through the loopback", |r| r.output() == LOOPBACK_2CH);
    // The levels go into it, not on the headset as well.
    for (name, value) in [("output_volume_left", 50), ("output_volume_right", 100)] {
        rig.general.set(name, value).unwrap();
    }
    rig.general.set("output_balance_enabled", true).unwrap();
    rig.sound.apply_balance();
    assert!(rig.mac.0.lock().unwrap().balance.is_empty());
    soft_eq(&rig.config(), false, false);
    rig.sound.eq.reload();
    rig.sound.apply_balance();
    assert_eq!(rig.mac.0.lock().unwrap().balance.values().copied().collect::<Vec<_>>(), [0.75]);
    rig.sound.shut_down();
    assert_ne!(rig.output(), LOOPBACK_2CH);
}

#[test]
fn a_muted_microphone_gives_way() {
    let rig = Rig::new(&["MacBook Microphone", "Arctis Nova 7", "Blue Yeti"]);
    rig.general.set("micro_autoswitch", 2).unwrap();
    rig.general.set("micro_alt_source", "uid:Blue Yeti").unwrap();
    rig.sound.configure(&rig.engine);
    rig.report(true, false);
    rig.report(true, true);
    rig.until("other microphone", |r| r.mac.default_name(Side::Input) == "Blue Yeti");
    let around = Around { general: rig.general.clone(), device: rig.device };
    assert_eq!(around.mic_override(), "uid:Blue Yeti");
    rig.report(true, false);
    rig.until("back", |r| r.mac.default_name(Side::Input) == "Arctis Nova 7");
    assert_eq!(around.mic_override(), "");
}

#[test]
fn generic_mode_uses_any_output() {
    let rig = Rig::new(&["MacBook Speakers", "HyperX", LOOPBACK_2CH]);
    soft_eq(&rig.config(), true, false);
    rig.mac.0.lock().unwrap().listening = Some(Listening::Allowed);
    rig.sound.no_device();
    assert_eq!(rig.device.physical_out(), "");
    rig.general.set("generic_output_device", "uid:HyperX").unwrap();
    rig.general.set("generic_device_mode", true).unwrap();
    rig.sound.no_device();
    assert_eq!((rig.device.physical_out().as_str(), rig.output().as_str()), ("uid:HyperX", LOOPBACK_2CH));
    assert_eq!(rig.sound.eq.status()["output"], "HyperX".into());
    rig.general.set("generic_device_mode", false).unwrap();
    rig.sound.no_device();
    rig.sound.eq.tick();
    assert_eq!((rig.device.physical_out().as_str(), rig.output().as_str()), ("", "MacBook Speakers"));
}
