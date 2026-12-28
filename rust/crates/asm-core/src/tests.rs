//! The core on a simulated sound server, with the loopbacks, the Sonar
//! runtime and the redirects faked.

use super::*;
use asm_base::{Clock, Cmd, Dict, Output, RunError, Runner, Value, dict};
use asm_hidraw::Hid;
use asm_loopback::{Host, Process, StaleConfigs};
use asm_pw::Dump;
use asm_svc::{Init, Which};
use asm_watchdog::{Cancel, Engine as _, Timers};
use std::io;
use std::path::Path;
use tempfile::TempDir;

/// The cases `key` of the Go package's recording.
pub(crate) fn recorded(key: &str) -> Vec<Value> {
    let path = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../../go/internal/core/testdata/parity.json");
    let all = Value::loads(&std::fs::read_to_string(path).unwrap()).unwrap();
    let cases = all.get(key).as_list().unwrap().to_vec();
    assert!(!cases.is_empty());
    cases
}

pub(crate) fn profile(name: &str) -> Arc<Profile> {
    let dir = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../../src/arctis_sound_manager/devices");
    Arc::new(asm_profile::load_file(&dir.join(format!("{name}.yaml"))).unwrap())
}

pub(crate) fn engine(rig: &Rig, p: Arc<Profile>, device: Option<Arc<dyn Hid>>) -> Arc<Engine> {
    let pid = p.product_ids[0];
    let dir = rig.dir.path();
    let parts = asm_device::Parts::new(p, pid, &dir.join("settings"), dir.to_path_buf(), Arc::new(rig.world.clone()));
    Engine::new(asm_device::Parts { device, ..parts })
}

#[derive(Default)]
struct Server {
    now: f64,
    /// (index, name, properties)
    sinks: Vec<(i64, String, Dict)>,
    sources: Vec<(i64, String, Dict)>,
    /// (index, sink)
    inputs: Vec<(i64, i64)>,
    down: bool,
    log: Vec<String>,
    /// Sonar's configuration is out of date.
    stale: bool,
    /// Channel -> the output chosen for it.
    chosen: BTreeMap<String, String>,
    output_made_for: (String, String),
}

#[derive(Clone, Default)]
pub(crate) struct World(Arc<Mutex<Server>>);

impl World {
    fn log(&self, line: impl Into<String>) {
        lock(&self.0).log.push(line.into());
    }
    fn take_log(&self) -> Vec<String> {
        std::mem::take(&mut lock(&self.0).log)
    }
    fn count(&self, what: &str) -> usize {
        lock(&self.0).log.iter().filter(|l| l.contains(what)).count()
    }
    fn plug_headset(&self, p: &Profile) {
        let props = dict! {
            "device.vendor.id" => format!("0x{:04x}", p.vendor_id),
            "device.product.id" => format!("0x{:04x}", p.product_ids[0]),
        };
        self.add_sink(10, "alsa_output.usb-SteelSeries.pro-output-1", props.clone());
        self.add_sink(11, "alsa_output.usb-SteelSeries.pro-output-0", props);
    }
    fn add_sink(&self, index: i64, name: &str, mut props: Dict) {
        props.insert("node.name".into(), name.into());
        lock(&self.0).sinks.push((index, name.into(), props));
    }
    fn unplug(&self) {
        lock(&self.0).sinks.retain(|s| !s.1.starts_with("alsa_output"));
    }
    fn channels(&self) -> Vec<String> {
        let names = lock(&self.0).sinks.iter().map(|s| s.1.clone()).collect::<Vec<_>>();
        names.into_iter().filter(|n| n.starts_with("Arctis_")).collect()
    }
}

fn nodes(list: &[(i64, String, Dict)]) -> Value {
    let one = |(index, name, props): &(i64, String, Dict)| {
        let volume = dict! {"value" => 65536, "value_percent" => "100%"};
        dict! {
            "index" => *index, "name" => name, "description" => format!("The {name}"),
            "channel_map" => "front-left,front-right",
            "volume" => dict! {"front-left" => volume.clone(), "front-right" => volume},
            "properties" => props.clone(),
        }
    };
    list.iter().map(one).collect::<Vec<_>>().into()
}

impl Runner for World {
    fn run(&self, cmd: &Cmd) -> Result<Output, RunError> {
        let mut s = lock(&self.0);
        let argv: Vec<&str> = cmd.argv.iter().map(String::as_str).collect();
        if s.down {
            return Ok(Output { code: 1, ..Output::default() });
        }
        let reply = match argv[..] {
            ["pactl", "--format=json", "list", "sinks"] => nodes(&s.sinks),
            ["pactl", "--format=json", "list", "sources"] => nodes(&s.sources),
            ["pactl", "--format=json", "list", "sink-inputs"] => {
                let one = |(i, sink): &(i64, i64)| dict! {"index" => *i, "sink" => *sink, "properties" => dict! {}};
                s.inputs.iter().map(one).collect::<Vec<_>>().into()
            }
            ["pw-dump", ..] => {
                let object = |id: i64, kind: &str, props: Dict| {
                    let info = dict! {"props" => props};
                    Value::from(dict! {"id" => id, "type" => format!("PipeWire:Interface:{kind}"), "info" => info})
                };
                let mut all = Vec::new();
                for (i, name, _) in &s.sinks {
                    all.push(object(*i, "Node", dict! {"node.name" => name}));
                    if name.starts_with("Arctis_") {
                        let node = i * 10 + 100_000;
                        all.push(object(node, "Node", dict! {"node.name" => format!("{name}_sink_out")}));
                        for (n, channel) in [(1, "FL"), (2, "FR")] {
                            let props = dict! {
                                "node.id" => node, "port.direction" => "out", "audio.channel" => channel,
                            };
                            all.push(object(node + n, "Port", props));
                        }
                    }
                }
                all.into()
            }
            ["/bin/pactl", "get-sink-mute", _] => return Ok(Output { stdout: "Mute: no".into(), ..Output::default() }),
            ["pactl", "move-sink-input", i, to] => {
                let (i, to) = (i.parse::<i64>().unwrap(), to.parse::<i64>().unwrap());
                s.inputs.iter_mut().filter(|x| x.0 == i).for_each(|x| x.1 = to);
                Value::Null
            }
            _ => Value::Null,
        };
        if !argv.contains(&"--format=json") && argv[0] != "pw-dump" {
            s.log.push(argv.join(" "));
        }
        Ok(Output { stdout: reply.dumps().into(), ..Output::default() })
    }
    fn look_path(&self, _: &str) -> bool {
        true
    }
}

impl Clock for World {
    fn monotonic(&self) -> f64 {
        lock(&self.0).now + 1e6
    }
    fn sleep(&self, seconds: f64) {
        lock(&self.0).now += seconds;
    }
    fn wall(&self) -> f64 {
        0.0
    }
}

/// Timers that never run out.
impl Timers for World {
    fn after(&self, _: f64, _: Box<dyn FnOnce() + Send>) -> Cancel {
        Box::new(|| {})
    }
}

/// A loopback: its sink exists while it runs.
struct Loopback(World, String);

impl Process for Loopback {
    fn pid(&self) -> i32 {
        1
    }
    fn exit_code(&mut self) -> Option<i32> {
        (!self.0.channels().contains(&self.1)).then_some(0)
    }
    fn terminate(&mut self) -> io::Result<()> {
        self.0.log(format!("stop {}", self.1));
        lock(&self.0.0).sinks.retain(|s| s.1 != self.1);
        Ok(())
    }
    fn kill(&mut self) -> io::Result<()> {
        Ok(())
    }
    fn wait(&mut self, _: f64) -> bool {
        true
    }
}

impl Host for World {
    fn env(&self, _: &str) -> Option<String> {
        None
    }
    fn uid(&self) -> u32 {
        0
    }
    fn pid(&self) -> i32 {
        1
    }
    fn exists(&self, _: &str) -> bool {
        false
    }
    fn pids(&self) -> io::Result<Vec<i32>> {
        Ok(Vec::new())
    }
    fn cmdline(&self, _: i32) -> io::Result<Vec<u8>> {
        Ok(Vec::new())
    }
    fn exe(&self, _: i32) -> io::Result<PathBuf> {
        Ok(PathBuf::new())
    }
    fn owner(&self, _: i32) -> io::Result<u32> {
        Ok(0)
    }
    fn signal(&self, _: i32, _: i32) -> io::Result<()> {
        Ok(())
    }
    fn spawn(&self, argv: &[String], _: &[(&str, String)]) -> io::Result<Box<dyn Process>> {
        let line = argv.join(" ");
        let name = ["Arctis_Game", "Arctis_Chat", "Arctis_Media", "Arctis_Aux"].into_iter().find(|n| line.contains(n));
        let name = name.unwrap().to_string();
        self.log(format!("start {name}"));
        let index = {
            let mut s = lock(&self.0);
            s.now += 0.001;
            100 + (s.now * 1000.0) as i64
        };
        self.add_sink(index, &name, dict! {});
        Ok(Box::new(Loopback(self.clone(), name)))
    }
}

impl asm_watchdog::Sonar for World {
    fn spatial_channels(&self) -> Vec<String> {
        vec!["game".into(), "media".into()]
    }
    fn ensure_spatial_eq_links(&self, _: &[String], _: Option<&Dump>, _: &[String]) -> anyhow::Result<bool> {
        Ok(true)
    }
    fn ensure_physical_output_links(&self, _: Option<&Dump>, _: &[String]) -> anyhow::Result<bool> {
        Ok(true)
    }
    fn ensure_micro_capture_link(&self, _: &Dump) -> anyhow::Result<bool> {
        self.log("link microphone");
        Ok(true)
    }
    fn ensure_stream_mix_links(&self, _: &Dump) -> anyhow::Result<bool> {
        Ok(true)
    }
    fn release_physical_output_links(&self, _: &Dump) -> anyhow::Result<usize> {
        Ok(0)
    }
    fn ensure_filter_chain_healthy(&self, _: Option<&Dump>) -> anyhow::Result<()> {
        Ok(())
    }
    fn ensure_sonar_eq_configs(&self) -> anyhow::Result<bool> {
        Ok(false)
    }
    fn restart_filter_chain(&self) -> anyhow::Result<()> {
        Ok(())
    }
    fn mark_link_permission_fallback(&self, _: &str) -> anyhow::Result<bool> {
        Ok(false)
    }
}

impl Sonar for World {
    fn restore_automatic_output(&self, _: &str) {}
    fn safe_mode_armed(&self) -> bool {
        false
    }
    fn maybe_recover_from_safe_mode(&self) {}
    fn reset_filter_chain_safe_mode(&self) {}
    fn resolve_micro_input_source(&self) -> Option<String> {
        None
    }
    fn channel_destination(&self, channel: &str, _: Option<&Dump>) -> String {
        lock(&self.0).chosen.get(channel).cloned().unwrap_or_default()
    }
    fn remembered_output(&self) -> (String, String) {
        lock(&self.0).output_made_for.clone()
    }
    fn output_renamed(&self) {
        self.log("output renamed");
    }
    fn ensure_max_channels_pass(&self, _: &Dump) {}
    fn check_and_fix_stale_configs(&self) -> StaleConfigs {
        let stale = std::mem::take(&mut lock(&self.0).stale);
        StaleConfigs { fixed: stale, needs_pipewire_restart: stale }
    }
    fn apply_spatial_audio_change(&self) -> bool {
        false
    }
    fn sync_stream_mix_conf(&self, _: bool) -> bool {
        false
    }
    fn apply_stream_mix(&self) -> bool {
        true
    }
    fn regenerate_hesuvi_if_changed(&self) -> bool {
        false
    }
}

impl Redirect for World {
    fn redirect_to_media_sink(&self) {
        self.log("redirect to channel");
    }
    fn redirect_audio_on_disconnect(&self) {
        self.log("redirect away");
    }
    fn remember_disconnect_node(&self) {
        self.log("note the node");
    }
    fn schedule_offline_redirect(&self) {
        self.log("redirect away soon");
    }
    fn cancel_offline_redirect(&self) {
        self.log("stay");
    }
    fn wake_from_idle_cut(&self) {}
}

impl Desktop for World {
    fn now_playing(&self) -> String {
        String::new()
    }
    fn user_away(&self) -> bool {
        false
    }
}

pub(crate) struct Rig {
    pub world: World,
    pub core: Arc<Core>,
    pub dir: TempDir,
}

impl Rig {
    pub fn new() -> Rig {
        let dir = tempfile::tempdir().unwrap();
        let at = |p: &str| dir.path().join(p);
        let world = World::default();
        let w = Arc::new(world.clone());
        let which: Which = Arc::new(|n| Some(format!("/bin/{n}")));
        let services = Controller::with(w.clone(), w.clone(), which.clone())
            .with_init(Init::Systemd)
            .with_runtime_dir(dir.path());
        let parts = Parts {
            tools: Arc::new(Tools::with(w.clone(), w.clone(), dir.path())),
            services: Arc::new(services),
            general: Arc::new(Settings::load_from(at("general.yaml"), None)),
            loopbacks: Arc::new(Manager::new(w.clone(), w.clone(), "pw-loopback")),
            hush: Hush::new(w.clone(), which, w.clone(), at("hush.json")),
            sonar: w.clone(),
            health: Arc::new(AudioHealth::new(w.clone(), Box::new(|_| true))),
            weather: Arc::new(WeatherService::new()),
            desktop: w.clone(),
            device: Box::leak(Box::default()),
            connected: |_| Vec::new(),
            wireplumber_dir: at("wireplumber"),
            config_dir: dir.path().to_path_buf(),
            reconfig_marker: at("reconfig"),
        };
        let core = Core::new(parts, vec![profile("generic")]);
        core.set_redirect(world.clone());
        Rig { world, core, dir }
    }
    fn set(&self, name: &str, v: impl Into<Value>) {
        self.core.parts.general.set(name, v).unwrap();
    }
}

const CHANNELS: [&str; 3] = ["Arctis_Game", "Arctis_Chat", "Arctis_Media"];

#[test]
fn a_headset_comes_and_goes() {
    let rig = Rig::new();
    let p = profile("nova_7_perc_battery");
    let e = engine(&rig, p.clone(), None);
    assert!(!rig.core.configure(&e), "its sound card is not there yet");
    assert!(!rig.core.configure(&e));
    assert!(rig.world.channels().is_empty());

    rig.world.plug_headset(&p);
    assert!(rig.core.configure(&e));
    rig.core.finish(&e);
    assert_eq!(rig.world.channels(), CHANNELS);
    assert!(rig.core.parts.device.is_device_set());
    let log = rig.world.take_log();
    let at = |what: &str| log.iter().position(|l| l.contains(what)).unwrap_or_else(|| panic!("no {what}: {log:?}"));
    assert!(at("set-sink-mute alsa_output.usb-SteelSeries.pro-output-1 1") < at("start Arctis_Game"));
    assert!(at("start Arctis_Media") < at("redirect to channel"));

    rig.world.unplug();
    rig.core.teardown();
    assert!(rig.world.channels().is_empty());
    assert!(!rig.core.parts.device.is_device_set() && !rig.core.have_device());
    assert!(rig.world.count("redirect away") == 1);
}

#[test]
fn stale_pipewire_configs_restart_it_once() {
    let rig = Rig::new();
    let p = profile("nova_7_perc_battery");
    rig.world.plug_headset(&p);
    lock(&rig.world.0).stale = true;
    let e = engine(&rig, p, None);
    assert!(rig.core.configure(&e) && rig.core.configure(&e));
    let restarts = |what: &str| {
        lock(&rig.world.0).log.iter().filter(|l| l.contains("restart") && l.contains(what)).count()
    };
    assert_eq!((restarts("pipewire-pulse"), restarts("filter-chain")), (1, 1));
}

#[test]
fn generic_mode_waits_for_its_output() {
    let rig = Rig::new();
    rig.core.no_device();
    assert!(!rig.core.awaits_output());
    rig.set("generic_device_mode", true);
    rig.set("generic_output_device", "Speakers");
    rig.core.no_device();
    assert!(rig.core.awaits_output() && rig.world.channels().is_empty());

    rig.world.add_sink(5, "alsa_output.pci", dict! {"node.nick" => "Speakers"});
    rig.core.no_device();
    assert_eq!(rig.world.channels(), CHANNELS);
    assert!(!rig.core.awaits_output());
    assert!(rig.core.is_device_online() && rig.core.device_generic() && !rig.core.have_device());
    assert_eq!(rig.core.generic_microphone().as_deref(), Some(""));

    let started = || rig.world.count("start Arctis_Game");
    rig.core.no_device();
    assert_eq!(started(), 1, "built once");
    rig.world.add_sink(6, "alsa_output.hdmi", dict! {});
    rig.set("generic_output_device", "alsa_output.hdmi");
    rig.core.no_device();
    assert_eq!((started(), rig.core.parts.device.physical_out_game().as_str()), (2, "alsa_output.hdmi"));

    rig.set("generic_device_mode", false);
    rig.core.no_device();
    assert!(rig.world.channels().is_empty());
    rig.set("generic_device_mode", true);
    rig.core.no_device();
    assert_eq!(started(), 3, "switched on again");
}

/// A headset plugged in while generic mode runs takes the channels over.
#[test]
fn a_headset_replaces_generic_mode() {
    let rig = Rig::new();
    rig.world.add_sink(5, "speakers", dict! {});
    rig.set("generic_device_mode", true);
    rig.set("generic_output_device", "speakers");
    rig.core.no_device();
    let p = profile("nova_7_perc_battery");
    rig.world.plug_headset(&p);
    assert!(rig.core.configure(&engine(&rig, p, None)));
    assert_eq!(rig.world.channels(), CHANNELS);
    assert!(rig.core.parts.device.physical_out_game().contains("SteelSeries"));
    assert!(!rig.core.device_generic());
    rig.world.unplug();
    rig.core.teardown();
    rig.core.no_device();
    assert_eq!(rig.core.parts.device.physical_out_game(), "speakers");
}

#[test]
fn stop_mutes_then_redirects_then_ends_the_channels() {
    let rig = Rig::new();
    let p = profile("nova_7_perc_battery");
    rig.world.plug_headset(&p);
    let e = engine(&rig, p, None);
    rig.core.configure(&e);
    rig.world.take_log();
    rig.core.stop();
    let log = rig.world.take_log();
    let at = |what: &str| log.iter().position(|l| l.contains(what)).unwrap_or_else(|| panic!("no {what}: {log:?}"));
    assert!(at("systemd-run") < at("redirect away") && at("redirect away") < at("stop Arctis_Game"));

    // What is still under way, and the end of the daemon.
    rig.core.configure(&e);
    rig.core.recreate_loopbacks();
    rig.core.recreate_game_media();
    rig.core.teardown();
    assert!(rig.world.channels().is_empty());
    assert_eq!((rig.world.count("start"), rig.world.count("redirect away")), (0, 0));
}

#[test]
fn recreating_keeps_chat_and_brings_the_streams_back() {
    let rig = Rig::new();
    let p = profile("nova_7_perc_battery");
    rig.world.plug_headset(&p);
    rig.core.configure(&engine(&rig, p, None));
    let index = |name: &str| lock(&rig.world.0).sinks.iter().find(|s| s.1 == name).unwrap().0;
    let (game, chat) = (index("Arctis_Game"), index("Arctis_Chat"));
    lock(&rig.world.0).inputs = vec![(1, game), (2, chat), (3, 10)];
    rig.world.take_log();
    rig.core.recreate_game_media();
    assert_ne!(index("Arctis_Game"), game);
    assert_eq!(index("Arctis_Chat"), chat);
    let inputs = lock(&rig.world.0).inputs.clone();
    assert_eq!(inputs, [(1, index("Arctis_Game")), (2, chat), (3, 10)]);

    rig.core.recreate_single("game");
    assert_eq!(rig.world.count("start Arctis_Game"), 1, "not twice within seconds");
    rig.world.sleep(6.0);
    rig.core.recreate_single("chat");
    rig.core.recreate_single("game");
    assert_eq!((rig.world.count("start Arctis_Game"), rig.world.count("start Arctis_Chat")), (2, 0));
}

#[test]
fn volumes_come_back_with_their_channel() {
    let rig = Rig::new();
    let p = profile("nova_7_perc_battery");
    rig.world.plug_headset(&p);
    std::fs::write(
        rig.dir.path().join("channel_volumes.json"),
        r#"{"Arctis_Game": 40, "Arctis_Chat": 250, "Arctis_Media": "x"}"#,
    )
    .unwrap();
    rig.core.configure(&engine(&rig, p, None));
    rig.world.take_log();
    rig.core.process_volume_restore();
    assert_eq!(rig.world.count("set-sink-volume"), 2);
    rig.core.process_volume_restore();
    assert_eq!(rig.world.count("set-sink-volume"), 2, "once is enough");

    // One whose sink never shows up is given up.
    rig.core.mark_volume_restore("game");
    lock(&rig.world.0).sinks.clear();
    for _ in 0..6 {
        assert!(!lock(&rig.core.state).volumes.is_empty());
        rig.core.process_volume_restore();
    }
    assert!(lock(&rig.core.state).volumes.is_empty());
}

/// A sound server that is away hides the headset, and no more than that.
#[test]
fn a_dead_sound_server_is_survived() {
    let rig = Rig::new();
    let p = profile("nova_7_perc_battery");
    rig.world.plug_headset(&p);
    let e = engine(&rig, p, None);
    lock(&rig.world.0).down = true;
    assert!(!rig.core.configure(&e));
    lock(&rig.world.0).down = false;
    assert!(rig.core.configure(&e));
    assert_eq!(rig.world.channels(), CHANNELS);
}

#[test]
fn an_action_that_hangs_or_panics_does_not_stop_the_others() {
    let rig = Rig::new();
    assert_eq!(rig.core.run_audio_action(Box::new(|| panic!("on purpose")), 5.0), Ok(()));
    let slow = Box::new(|| std::thread::sleep(std::time::Duration::from_millis(100)));
    assert_eq!(rig.core.run_audio_action(slow, 0.01), Err(asm_watchdog::ActionTimeout));
    let world = rig.world.clone();
    let late = Box::new(move || world.log("ran late"));
    assert_eq!(rig.core.run_audio_action(late, 0.01), Err(asm_watchdog::ActionTimeout));
    let world = rig.world.clone();
    assert_eq!(rig.core.run_audio_action(Box::new(move || world.log("ran")), 5.0), Ok(()));
    assert_eq!(rig.core.queue.timeouts(), 2);
    assert_eq!((rig.world.count("ran late"), rig.world.count("ran")), (0, 1));
}

fn findings(rig: &Rig) -> Vec<String> {
    let v = Value::loads(&rig.core.health_json(None)).unwrap();
    v.get("settings_findings").as_list().unwrap().iter().map(|f| f.as_str().unwrap().to_string()).collect()
}

/// A correction is shown for a while, a missing device while it is missing.
#[test]
fn notes_on_the_settings_go_away() {
    let rig = Rig::new();
    let p = profile("nova_7_perc_battery");
    rig.world.plug_headset(&p);
    rig.set("redirect_audio_on_disconnect", true);
    rig.set("redirect_audio_on_disconnect_device", "Q95A");
    rig.set("external_output_device", "Arctis_Game");
    rig.core.configure(&engine(&rig, p, None));
    let notes = findings(&rig);
    assert_eq!(notes.len(), 2, "{notes:?}");
    assert!(notes[0].starts_with("external_output_device='Arctis_Game'") && notes[1].contains("matches no output"));

    // Nobody has looked yet.
    rig.world.sleep(1000.0);
    rig.core.audio_health_tick(true);
    rig.core.health_seen();
    assert_eq!(findings(&rig).len(), 2);
    rig.world.add_sink(5, "alsa_output.hdmi", dict! {"node.nick" => "Q95A"});
    rig.core.audio_health_tick(true);
    assert_eq!(findings(&rig).len(), 2, "looked for moments ago");
    rig.world.sleep(11.0);
    rig.core.audio_health_tick(true);
    assert_eq!(findings(&rig), notes[..1]);
    rig.world.sleep(300.0);
    rig.core.health_seen();
    assert!(findings(&rig).is_empty());
}

#[test]
fn the_disconnect_device_is_noted_with_its_node() {
    let rig = Rig::new();
    rig.set("redirect_audio_on_disconnect_device", "Q95A");
    rig.core.remember_disconnect_node("Q95A", "alsa_output.hdmi");
    let general = &rig.core.parts.general;
    let noted = || ["node", "node_for"].map(|k| general.get_str(&format!("redirect_audio_on_disconnect_{k}")));
    assert_eq!(noted(), ["alsa_output.hdmi", "Q95A"]);
    // The GUI saved another device meanwhile.
    let gui = Settings::load_from(rig.dir.path().join("general.yaml"), None);
    gui.set("redirect_audio_on_disconnect_device", "Digital").unwrap();
    rig.core.remember_disconnect_node("Q95A", "alsa_output.other");
    assert_ne!(noted()[1], "Digital");
    assert_ne!(noted()[1], "Q95A");
}

/// Aux was switched on in a way that rebuilt nothing.
#[test]
fn an_enabled_aux_channel_is_started() {
    let rig = Rig::new();
    let p = profile("nova_7_perc_battery");
    rig.world.plug_headset(&p);
    assert!(!rig.core.start_missing_channels());
    rig.core.configure(&engine(&rig, p, None));
    assert!(!rig.core.start_missing_channels(), "it is off");
    rig.set("aux_enabled", true);
    assert!(rig.core.start_missing_channels());
    assert_eq!(rig.world.channels().len(), 4);
    assert!(!rig.core.start_missing_channels());
    assert_eq!(rig.world.count("start Arctis_Game"), 1, "the others play on");
    rig.core.teardown();
    assert!(!rig.core.start_missing_channels());
}

/// The same TV is "Q95A" or "HDMI 0": the node name is kept instead.
#[test]
fn an_hdmi_output_is_saved_by_its_node() {
    let rig = Rig::new();
    let output = || rig.core.parts.general.get_str("external_output_device");
    let tv = "alsa_output.pci-0000_01_00.1.hdmi-stereo";
    rig.set("external_output_device", "Q95A");
    rig.world.add_sink(5, "alsa_output.pci-0000_00_1f.3.analog-stereo", dict! {"node.nick" => "ALC892"});
    rig.core.no_device();
    assert_eq!(output(), "Q95A", "nothing tells which one it was");

    // The TV is off; the Output chain was made for it.
    lock(&rig.world.0).output_made_for = ("Q95A".into(), tv.into());
    rig.core.no_device();
    assert_eq!(output(), tv);
    assert_eq!(rig.world.count("output renamed"), 1);

    rig.set("generic_output_device", "HDMI 0");
    rig.world.add_sink(6, tv, dict! {"node.nick" => "HDMI 0"});
    lock(&rig.core.state).sink_ids_migrated = false;
    rig.core.no_device();
    assert_eq!(rig.core.parts.general.get_str("generic_output_device"), tv);
}

/// Without the EQs the channels themselves go to the chosen outputs (#483).
#[test]
fn simple_mode_follows_the_chosen_outputs() {
    let rig = Rig::new();
    let p = profile("nova_7_perc_battery");
    rig.world.plug_headset(&p);
    let choose = |channel: &str, output: &str| {
        lock(&rig.world.0).chosen.insert(channel.into(), output.into());
    };
    let target = |channel: &str| {
        rig.core.parts.loopbacks.specs().into_iter().find(|s| s.channel == channel).unwrap().target
    };
    choose("media", "alsa_output.speakers");
    rig.core.configure(&engine(&rig, p, None));
    assert_eq!(target("media"), "alsa_output.speakers");
    assert!(target("game").contains("SteelSeries"));

    choose("game", "alsa_output.hdmi");
    choose("media", "alsa_output.usb-SteelSeries.pro-output-1");
    rig.core.apply_channel_outputs();
    assert_eq!(target("game"), "alsa_output.hdmi");
    assert!(target("media").contains("SteelSeries"));
    assert!(rig.core.retarget_simple_loopbacks(None).is_empty(), "nothing changed since");
    assert_eq!(rig.world.count("start Arctis_Game"), 1, "moved, not started again");
}
