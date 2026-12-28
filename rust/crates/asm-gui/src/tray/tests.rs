//! The tray on a private bus, with a panel and a daemon of its own.

use super::*;
use asm_svc::Init;
use asm_base::{Clock, Cmd, Output, RunError, Runner};
use std::cell::RefCell;
use std::io::{BufRead, BufReader};
use std::process::{Child, Command, Stdio};
use std::sync::mpsc::{Receiver, Sender, channel};
use std::time::{Duration, Instant};
use zbus::blocking::{Proxy, connection};
use zbus::interface;
use zbus::zvariant::{OwnedValue, Structure, Value as Variant};

struct Bus {
    daemon: Child,
    address: String,
    dir: tempfile::TempDir,
}

impl Bus {
    fn start() -> Option<Bus> {
        let dir = tempfile::tempdir().unwrap();
        let conf = dir.path().join("bus.conf");
        let text = format!(
            r#"<busconfig><type>session</type><listen>unix:dir={}</listen>
            <policy context="default"><allow send_destination="*" eavesdrop="true"/>
            <allow eavesdrop="true"/><allow own="*"/></policy>
            </busconfig>"#,
            dir.path().display()
        );
        std::fs::write(&conf, text).unwrap();
        let spawned = Command::new("dbus-daemon")
            .arg(format!("--config-file={}", conf.display()))
            .args(["--nofork", "--print-address"])
            .stdout(Stdio::piped())
            .spawn();
        let Ok(mut daemon) = spawned else {
            eprintln!("skipped: no dbus-daemon");
            return None;
        };
        let mut address = String::new();
        BufReader::new(daemon.stdout.take().unwrap()).read_line(&mut address).unwrap();
        Some(Bus { daemon, address: address.trim().into(), dir })
    }

    fn builder(&self) -> connection::Builder<'_> {
        connection::Builder::address(self.address.as_str())
            .unwrap()
            .method_timeout(Duration::from_secs(5))
    }
}

impl Drop for Bus {
    fn drop(&mut self) {
        let _ = self.daemon.kill();
        let _ = self.daemon.wait();
    }
}

struct Record(Mutex<Sender<String>>);

impl Record {
    fn say(&self, s: impl Into<String>) {
        let _ = lock(&self.0).send(s.into());
    }
}

struct Panel(Arc<Record>);
#[interface(name = "org.kde.StatusNotifierWatcher")]
impl Panel {
    fn register_status_notifier_item(&self, name: String) {
        self.0.say(format!("registered {name}"));
    }
}

struct Notifications(Arc<Record>);
#[interface(name = "org.freedesktop.Notifications")]
impl Notifications {
    #[allow(clippy::too_many_arguments)]
    fn notify(
        &self, _app: String, _replaces: u32, _icon: String, _summary: String, body: String,
        _actions: Vec<String>, _hints: HashMap<String, OwnedValue>, _timeout: i32,
    ) -> u32 {
        self.0.say(format!("notified {body}"));
        1
    }
}

const STATUS: &str = r#"{"headset": {"headset_battery_charge": {"value": 64, "type": "percentage"}, "headset_power_status": {"value": "on"}}}"#;

struct DaemonStatus;
#[interface(name = "name.giacomofurlan.ArctisManager.Next.Status")]
impl DaemonStatus {
    fn get_status(&self) -> &str {
        STATUS
    }
}

struct DaemonSettings(Arc<Record>);
#[interface(name = "name.giacomofurlan.ArctisManager.Next.Settings")]
impl DaemonSettings {
    fn show_splash(&self) {}
    fn send_eq_command(&self, bands: String) {
        self.0.say(format!("bands {bands}"));
    }
}

struct FakeHost(Arc<Record>);
impl Host for FakeHost {
    fn open_window(&self, token: Option<String>) {
        self.0.say(format!("opened {token:?}"));
    }
    fn edit_shortcuts(&self) {
        self.0.say("shortcuts");
    }
    fn exit(&self) {
        self.0.say("exit");
    }
    fn apply_profile(&self, name: &str) -> Result<(), String> {
        self.0.say(format!("profile {name}"));
        Ok(())
    }
    fn apply_sonar_preset(&self, channel: &str, name: &str) -> Result<(), String> {
        self.0.say(format!("preset {channel}/{name}"));
        if name == "bad" { Err("no".into()) } else { Ok(()) }
    }
}

/// Every command succeeds; `pactl info` knows a default output.
struct Commands(Arc<Record>);
impl Runner for Commands {
    fn run(&self, cmd: &Cmd) -> Result<Output, RunError> {
        let line = cmd.argv.join(" ");
        let out = match line.as_str() {
            "pactl --format=json info" => r#"{"default_sink_name": "speakers"}"#,
            "pactl --format=json list sinks" => r#"[{"index": 7, "name": "Arctis_Game"},
                {"index": 8, "name": "alsa_output.tv", "properties": {"node.nick": "Q95A"}}]"#,
            "pactl --format=json list sink-inputs" => {
                r#"[{"index": 1, "sink": 7, "properties": {"application.name": "Doom"}}]"#
            }
            l if l.contains(" list ") => "[]",
            _ => {
                self.0.say(format!("ran {line}"));
                ""
            }
        };
        Ok(Output { stdout: out.into(), ..Output::default() })
    }
}

struct NoTime;
impl Clock for NoTime {
    fn wall(&self) -> f64 {
        0.0
    }
    fn monotonic(&self) -> f64 {
        0.0
    }
    fn sleep(&self, _: f64) {}
}

struct Rig {
    tray: Arc<Tray>,
    said: Receiver<String>,
    heard: RefCell<Vec<String>>,
    panel: Connection,
    bus: Bus,
}

impl Rig {
    fn new(service_manager: bool) -> Option<Rig> {
        let bus = Bus::start()?;
        let (tx, said) = channel();
        let record = Arc::new(Record(Mutex::new(tx)));
        let r = || record.clone();
        let panel = bus.builder();
        let panel = panel
            .serve_at("/StatusNotifierWatcher", Panel(r()))
            .and_then(|b| b.serve_at("/org/freedesktop/Notifications", Notifications(r())))
            .and_then(|b| b.serve_at(STATUS_PATH, DaemonStatus))
            .and_then(|b| b.serve_at(SETTINGS_PATH, DaemonSettings(r())))
            .and_then(|b| b.name(WATCHER)?.name(DAEMON)?.name("org.freedesktop.Notifications"))
            .and_then(|b| b.build())
            .unwrap();

        let cfg = bus.dir.path().join("arctis_manager");
        std::fs::create_dir(&cfg).unwrap();
        let which: asm_svc::Which =
            Arc::new(move |n: &str| (service_manager && n == "systemctl").then(|| n.to_string()));
        let services = asm_svc::Controller::with(Arc::new(Commands(r())), Arc::new(NoTime), which)
            .with_init(Init::Systemd)
            .with_runtime_dir(bus.dir.path());
        let tray = Tray::new(Config {
            conn: bus.builder().build().unwrap(),
            i18n: Arc::new(I18n::english()),
            services: Arc::new(services),
            tools: Arc::new(asm_pw::Tools::with(Arc::new(Commands(r())), Arc::new(NoTime), &cfg)),
            host: Arc::new(FakeHost(r())),
            settings: cfg.join("general_settings.yaml"),
            games: cfg.join("game_presets.json"),
            game_state: cfg.join("game_state.json"),
        })
        .unwrap();
        Some(Rig { tray, said, heard: RefCell::default(), panel, bus })
    }

    /// Waits until `what` is recorded, before or after what else is.
    fn expect(&self, what: &str) {
        let end = Instant::now() + Duration::from_secs(5);
        let mut heard = self.heard.borrow_mut();
        loop {
            if let Some(i) = heard.iter().position(|s| s == what) {
                heard.remove(i);
                return;
            }
            match self.said.recv_timeout(end.saturating_duration_since(Instant::now())) {
                Ok(s) => heard.push(s),
                Err(_) => panic!("no {what:?}, only {heard:?}"),
            }
        }
    }

    fn proxy(&self, path: &'static str, interface: &'static str) -> Proxy<'_> {
        Proxy::new(&self.panel, self.tray.name.as_str(), path, interface).unwrap()
    }

    fn click(&self, label: &str) {
        let id = find(self.tray.menu(), label).unwrap_or_else(|| panic!("no {label}"));
        let args = (id, "clicked", Variant::from(0i32), 0u32);
        self.proxy(MENU_PATH, "com.canonical.dbusmenu").call::<_, _, ()>("Event", &args).unwrap();
    }
}

fn wait(what: &str, done: impl Fn() -> bool) {
    let end = Instant::now() + Duration::from_secs(5);
    while !done() {
        assert!(Instant::now() < end, "waiting for {what}");
        std::thread::sleep(Duration::from_millis(5));
    }
}

fn find(model: MutexGuard<'_, Model>, label: &str) -> Option<i32> {
    (1..10_000).find(|id| model.label(*id) == Some(label))
}

#[test]
fn the_panel_sees_the_item() {
    let Some(rig) = Rig::new(false) else { return };
    let tray = &rig.tray;
    tray.start();
    rig.expect(&format!("registered {}", tray.name));
    assert!(tray.name.starts_with("org.kde.StatusNotifierItem-"));

    let item = rig.proxy(ITEM_PATH, "org.kde.StatusNotifierItem");
    let text = |name: &str| item.get_property::<String>(name).unwrap();
    assert_eq!(text("Category"), "ApplicationStatus");
    assert_eq!(text("Status"), "Active");
    assert_eq!((text("Id"), text("Title")), (APP_NAME.into(), APP_NAME.into()));
    assert!(!item.get_property::<bool>("ItemIsMenu").unwrap());
    let menu = item.get_property::<zvariant::OwnedObjectPath>("Menu").unwrap();
    assert_eq!(menu.as_str(), MENU_PATH);
    let tip = |text: &str| {
        // A new proxy: this one remembers the first answer.
        let item = rig.proxy(ITEM_PATH, "org.kde.StatusNotifierItem");
        let tip: OwnedValue = item.get_property("ToolTip").unwrap();
        assert_eq!(tip.downcast_ref::<Structure>().unwrap().fields()[2], Variant::from(text));
    };
    tip("Arctis — 64%");
    tray.on_mix(Some(Mix { channels: vec!["game".into()], level: 100, chat: 60 }));
    tip("Arctis — 64%\nChatMix: Game 100% · Chat 60%");
    // An update of the status keeps it.
    tray.on_status(Value::Null);
    tip("Arctis Sound Manager\nChatMix: Game 100% · Chat 60%");
    let icon: Vec<icon::Pixmap> = item.get_property("IconPixmap").unwrap();
    assert_eq!((icon.len(), icon[0].0, icon[0].1, icon[0].2.len()), (1, 64, 64, 64 * 64 * 4));

    item.call::<_, _, ()>("ProvideXdgActivationToken", &"tok-1").unwrap();
    item.call::<_, _, ()>("Activate", &(0i32, 0i32)).unwrap();
    rig.expect(r#"opened Some("tok-1")"#);
    item.call::<_, _, ()>("Activate", &(0i32, 0i32)).unwrap();
    rig.expect("opened None");
}

#[test]
fn the_panel_reads_the_menu() {
    let Some(rig) = Rig::new(false) else { return };
    rig.tray.on_status(Value::loads(STATUS).unwrap());
    let menu = rig.proxy(MENU_PATH, "com.canonical.dbusmenu");
    let updated = menu.receive_signal("LayoutUpdated").unwrap();
    assert!(menu.call::<_, _, bool>("AboutToShow", &0i32).unwrap());
    let signal = updated.into_iter().next().unwrap();
    let signalled: (u32, i32) = signal.body().deserialize().unwrap();

    type Layout = (i32, HashMap<String, OwnedValue>, Vec<OwnedValue>);
    let names: [&str; 0] = [];
    let (revision, (id, _, children)): (u32, Layout) =
        menu.call("GetLayout", &(0i32, -1i32, &names[..])).unwrap();
    assert_eq!((signalled, id), ((revision, 0), 0));
    let children: Vec<Layout> = children.into_iter().map(|c| c.try_into().unwrap()).collect();
    let text = |p: &HashMap<String, OwnedValue>, k: &str| {
        p.get(k).and_then(|v| v.downcast_ref::<String>().ok()).unwrap_or_default()
    };
    let labels: Vec<String> = children
        .iter()
        .map(|(_, p, _)| if text(p, "type") == "separator" { "--".into() } else { text(p, "label") })
        .collect();
    assert_eq!(
        labels.join("|"),
        "Open Arctis Sound Manager|--|— No profiles saved —|--|EQ Presets (Custom EQ)|--|\
         Bring audio to headset|--|Output Routing|Device shortcuts…|--|Maintenance|--|Headset Status: On|--|Exit"
    );
    let (maintenance, p, entries) =
        children.iter().find(|c| text(&c.1, "label") == "Maintenance").unwrap();
    assert_eq!(text(p, "children-display"), "submenu");
    for e in entries {
        let (_, p, _) = Layout::try_from(e.try_clone().unwrap()).unwrap();
        let off = p["enabled"].downcast_ref::<bool>().is_ok_and(|on| !on);
        assert_eq!(off, text(&p, "label").starts_with("Re") && !text(&p, "label").contains("eport"));
    }

    let props: Vec<(i32, HashMap<String, OwnedValue>)> =
        menu.call("GetGroupProperties", &(vec![*maintenance], vec!["label"])).unwrap();
    assert_eq!((props.len(), props[0].1.len()), (1, 1));
    assert_eq!(text(&props[0].1, "label"), "Maintenance");
    rig.click("Open Arctis Sound Manager");
    rig.expect("opened None");
}

#[test]
fn clicks_act() {
    let Some(rig) = Rig::new(true) else { return };
    let cfg = rig.bus.dir.path().join("arctis_manager");
    std::fs::write(cfg.join("eq_presets.json"), r#"{"Flat": [0, 1.5]}"#).unwrap();
    rig.tray.rebuild_menu();
    rig.click("    Flat");
    rig.expect("bands [0, 1.5]");

    std::fs::write(cfg.join(".eq_mode"), "sonar").unwrap();
    std::fs::write(cfg.join(".sonar_favorites_chat.json"), r#"["ok", "bad"]"#).unwrap();
    rig.tray.rebuild_menu();
    let revision = rig.tray.menu().revision;
    rig.click("    ok");
    rig.expect("preset chat/ok");
    wait("a new menu", || rig.tray.menu().revision > revision);
    assert_eq!(rig.tray.shown().tooltip, APP_NAME);
    rig.click("    bad");
    rig.expect("preset chat/bad");
    wait("the failure", || rig.tray.shown().tooltip == "Failed to apply preset: bad");

    rig.click("Device shortcuts…");
    rig.expect("shortcuts");
    rig.click("Restart ASM");
    rig.expect("notified Restarting ASM…");
    rig.expect("ran systemctl --user restart arctis-manager filter-chain");
    rig.expect("notified ASM restarted");
    rig.click("Exit");
    rig.expect("exit");
}

#[test]
fn exit_stops_the_services() {
    let Some(rig) = Rig::new(true) else { return };
    rig.tray.prepare_audio();
    rig.expect("ran systemctl --user start filter-chain");
    rig.tray.stop_services(true);
    rig.expect("ran pactl set-default-sink speakers");
    rig.expect("ran systemctl --user stop arctis-manager arctis-video-router filter-chain");
}

#[test]
fn a_profile_of_a_new_output_is_told_once() {
    let Some(rig) = Rig::new(false) else { return };
    let write = |seq: i64| {
        let text = format!(r#"{{"event": {{"seq": {seq}, "profile": "Speakers", "output": "TV"}}}}"#);
        std::fs::write(rig.tray.cfg.join(STATE_FILE), text).unwrap();
    };
    assert_eq!(rig.tray.on_output_profile(), None);
    write(3);
    assert_eq!(rig.tray.on_output_profile().as_deref(), Some("Speakers"));
    let text = rig.tray.i18n.ui("output_profile_applied");
    rig.expect(&format!("notified {}", text.replace("{profile}", "Speakers").replace("{output}", "TV")));
    assert_eq!(rig.tray.on_output_profile(), None);
    // The file was reset.
    write(1);
    assert_eq!(rig.tray.on_output_profile(), None);
    write(2);
    assert!(rig.tray.on_output_profile().is_some());
}

/// #478: systemd may hold these stops back until the tray is gone.
#[test]
fn a_signal_only_queues_the_stop() {
    let Some(rig) = Rig::new(true) else { return };
    rig.tray.stop_services(false);
    rig.expect("ran systemctl --user stop --no-block arctis-manager arctis-video-router filter-chain");
    assert!(rig.said.try_recv().is_err());
}

/// With the redirect on, the default of when the tray started is not put
/// back, even while the chosen device goes by another nick.
#[test]
fn exit_redirects_to_another_output() {
    let Some(rig) = Rig::new(true) else { return };
    rig.tray.prepare_audio();
    let settings = "redirect_audio_on_disconnect: true\nredirect_audio_on_disconnect_device: HDMI 0\n";
    std::fs::write(&rig.tray.settings, settings).unwrap();
    rig.tray.stop_services(true);
    rig.expect("ran pactl set-default-sink alsa_output.tv");
    assert!(!rig.heard.borrow().iter().any(|s| s.ends_with("speakers")));
}

/// The menu offers the choice for the game, and what the runner did is told
/// once.
#[test]
fn presets_follow_games() {
    let Some(rig) = Rig::new(false) else { return };
    let cfg = rig.bus.dir.path().join("arctis_manager");
    let write = |name: &str, text: &str| std::fs::write(cfg.join(name), text).unwrap();
    let state = |seq: i64, kind: &str| {
        let text = r#"{"game": {"key": "exe:doom", "title": "Doom"},
            "event": {"seq": SEQ, "kind": "KIND", "preset": "Doom Eternal", "game": "Doom"}}"#;
        write("game_state.json", &text.replace("SEQ", &seq.to_string()).replace("KIND", kind));
    };
    let has_menu = || find(rig.tray.menu(), "Preset for Doom").is_some();
    write("game_presets.json", r#"{"enabled": false}"#);
    state(3, "applied");
    // Done before the tray started.
    let old = Games::new(cfg.join("game_presets.json"), cfg.join("game_state.json"));
    assert_eq!(old.news(), None);

    assert_eq!(rig.tray.on_games().as_deref(), Some("Doom Eternal"));
    rig.expect("notified Sonar preset: Doom Eternal");
    assert!(!has_menu(), "the feature is off");
    write("game_presets.json", r#"{"enabled": true}"#);
    assert_eq!(rig.tray.on_games(), None);
    assert!(has_menu());

    state(4, "remembered");
    assert_eq!(rig.tray.on_games(), None);
    let text = rig.tray.i18n.ui("auto_preset_remembered");
    rig.expect(&format!("notified {}", text.replace("{preset}", "Doom Eternal").replace("{game}", "Doom")));
    // The file was reset.
    state(1, "applied");
    assert_eq!(rig.tray.on_games(), None);
    state(2, "applied");
    assert!(rig.tray.on_games().is_some());
    rig.expect("notified Sonar preset: Doom Eternal");
    let more = rig.said.recv_timeout(Duration::from_millis(100));
    assert!(more.is_err() && rig.heard.borrow().is_empty(), "{more:?}");

    write(".sonar_favorites_game.json", r#"["Halo"]"#);
    rig.tray.rebuild_menu();
    rig.click("    Halo");
    let saved = || Value::loads(&std::fs::read_to_string(cfg.join("game_presets.json")).unwrap()).unwrap();
    wait("the choice", || saved().get("games").get("exe:doom").get("preset").as_str() == Some("Halo"));
    // Applying it is the runner's.
    assert!(rig.said.recv_timeout(Duration::from_millis(100)).is_err());
}
