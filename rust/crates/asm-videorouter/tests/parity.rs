//! Replays the scenarios recorded from the Python router: the same world
//! must lead to the same commands, waits and messages in the same order.

use asm_base::{Clock, Cmd, Dict, Output, RunError, Runner, Value, dict};
use asm_pw::Tools;
use asm_videorouter::*;
use std::cell::RefCell;
use std::io::Read;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex, MutexGuard, Once};

fn parity() -> Value {
    let p = Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../../../go/internal/videorouter/testdata/parity.json.gz");
    let mut s = String::new();
    flate2::read::GzDecoder::new(std::fs::File::open(p).unwrap()).read_to_string(&mut s).unwrap();
    Value::loads(&s).unwrap()
}
fn list<'a>(v: &'a Value, k: &str) -> &'a [Value] {
    v.get(k).as_list().unwrap_or(&[])
}
fn text<'a>(v: &'a Value, k: &str) -> &'a str {
    v.get(k).as_str().unwrap_or("")
}

// ── the trace: what this test's thread ran, waited for and logged ───────────

thread_local!(static TRACE: RefCell<Vec<Value>> = const { RefCell::new(Vec::new()) });

fn rec(event: Dict) {
    TRACE.with_borrow_mut(|t| t.push(event.into()));
}

struct Log;
impl log::Log for Log {
    fn enabled(&self, _: &log::Metadata) -> bool {
        true
    }
    fn log(&self, r: &log::Record) {
        let msg = r.args().to_string();
        let stream_move =
            ["Sink ", "pw-metadata failed", "Moved native stream"].iter().any(|p| msg.starts_with(p));
        if r.target().starts_with("asm_videorouter") || stream_move {
            let level = match r.level() {
                log::Level::Error => 40,
                log::Level::Warn => 30,
                log::Level::Info => 20,
                _ => 10,
            };
            rec(dict! {"ev" => "log", "level" => level, "msg" => msg});
        }
    }
    fn flush(&self) {}
}

/// An event as it is compared: errors are worded differently now.
fn normal(e: &Value) -> Value {
    let mut e = e.clone();
    if let Some(s) = e.get("s").as_f64() {
        e.as_dict_mut().unwrap().insert("s".into(), s.into());
    }
    let Some(msg) = e.get("msg").as_str().map(|m| m.replace("déplacement", "moving")) else { return e };
    let cut = |after: &str| msg.find(after).map(|i| format!("{}…", &msg[..i + after.len()]));
    let short = [
        "Error: ", "Could not query headset power status: ", "Capture pass skipped: ", "pw-metadata failed: ",
    ];
    let msg = if short.iter().any(|p| msg.starts_with(p)) {
        cut(": ")
    } else if msg.starts_with("Steam launch detection: ") {
        cut("/environ: ")
    } else if msg.starts_with("Could not move capture stream '") {
        cut("': ")
    } else {
        None
    }
    .unwrap_or(msg);
    e.as_dict_mut().unwrap().insert("msg".into(), msg.into());
    e
}

fn compare(name: &str, want: &[Value]) {
    let got: Vec<Value> = TRACE.take().iter().map(normal).collect();
    // There is nothing to close now, and no empty wait.
    let idle = |e: &Value| text(e, "ev") == "close" || e.get("s").as_f64() == Some(0.0);
    let want: Vec<Value> = want.iter().filter(|e| !idle(e)).map(normal).collect();
    let at = (0..got.len().max(want.len())).find(|i| got.get(*i) != want.get(*i));
    if let Some(at) = at {
        let show = |l: &[Value]| {
            let part = l.iter().take(at + 3).skip(at.saturating_sub(6));
            part.map(Value::dumps).collect::<Vec<_>>().join("\n")
        };
        panic!("{name}, event {at}:\n--- got\n{}\n--- want\n{}", show(&got), show(&want));
    }
}

// ── the world ───────────────────────────────────────────────────────────────

struct World {
    home: tempfile::TempDir,
    s: Mutex<(Value, f64)>,
}

const WALL: f64 = 1.8e9 - 1000.0;

impl World {
    fn new() -> Arc<World> {
        static LOG: Once = Once::new();
        LOG.call_once(|| {
            log::set_logger(&Log).unwrap();
            log::set_max_level(log::LevelFilter::Debug);
        });
        TRACE.take();
        let home = tempfile::tempdir().unwrap();
        std::fs::create_dir_all(home.path().join("config")).unwrap();
        Arc::new(World { home, s: Mutex::new((Value::Null, 1000.0)) })
    }
    fn s(&self) -> MutexGuard<'_, (Value, f64)> {
        self.s.lock().unwrap()
    }
    fn router(self: &Arc<Self>) -> Router {
        let tools = Tools::with(self.clone(), self.clone(), self.home.path().join("config"));
        let w = self.clone();
        let power = move || {
            rec(dict! {"ev" => "power"});
            match w.s().0.get("power").as_str().unwrap_or("on") {
                "raise" => Err("no daemon".to_string()),
                "on" => Ok(HeadsetPower::On),
                "off" => Ok(HeadsetPower::Off),
                _ => Ok(HeadsetPower::Unknown),
            }
        };
        let mut r = Router::new(tools, power, self.home.path().join("proc"), self.path("reconfig"));
        // Python took each move for done; `lost_moves` tests the repeating.
        r.move_tries = 0;
        r
    }
    fn path(&self, key: &str) -> PathBuf {
        self.home.path().join(match key {
            "overrides" => "config/routing_overrides.json",
            "channels" => "config/channel_output_devices.json",
            "passthrough" => "config/sonar_output_passthrough.json",
            "settings" => "config/settings/general_settings.yaml",
            "reconfig" => "run/audio_reconfig",
            k => panic!("{k}"),
        })
    }
    fn step(&self, step: &Value) {
        let mut s = self.s();
        s.1 += step.get("dt").as_f64().unwrap_or(0.0);
        if !step.get("state").is_null() {
            s.0 = step.get("state").clone();
        }
        for (k, v) in step.get("files").as_dict().into_iter().flatten() {
            let p = self.path(k);
            let _ = std::fs::remove_file(&p);
            let _ = std::fs::remove_dir_all(&p);
            std::fs::create_dir_all(p.parent().unwrap()).unwrap();
            match v.as_str() {
                None => {}
                Some("DIR") => std::fs::create_dir(p).unwrap(),
                Some(t) => {
                    let until = t.strip_prefix('+').filter(|_| k == "reconfig");
                    let until = until.map(|n| format!("{:.3}\n", WALL + s.1 + n.parse::<f64>().unwrap()));
                    std::fs::write(p, until.as_deref().unwrap_or(t)).unwrap();
                }
            }
        }
        for (pid, env) in step.get("environ").as_dict().into_iter().flatten() {
            let d = self.home.path().join("proc").join(pid);
            std::fs::create_dir_all(&d).unwrap();
            std::fs::write(d.join("environ"), env.as_str().unwrap()).unwrap();
        }
    }
    fn overrides(&self) -> Value {
        let p = self.path("overrides");
        if p.is_dir() { "DIR".into() } else { std::fs::read_to_string(p).ok().into() }
    }
}

impl Clock for World {
    fn monotonic(&self) -> f64 {
        self.s().1
    }
    fn wall(&self) -> f64 {
        WALL + self.s().1
    }
    fn sleep(&self, seconds: f64) {
        rec(dict! {"ev" => "sleep", "s" => seconds});
        self.s().1 += seconds;
    }
}

/// `pactl --format=json list <what>`.
fn pactl_list(state: &Value, what: &str) -> Value {
    let (from, end) = match what {
        "sink-inputs" => ("inputs", "sink"),
        "source-outputs" => ("outputs", "source"),
        w => (w, ""),
    };
    let props = |o: &Value| o.get("props").as_dict().cloned().unwrap_or_default();
    let item = |o: &Value| {
        let mut d = dict! {"index" => o.get("index").clone(), "properties" => props(o)};
        if !end.is_empty() {
            d.insert(end.into(), o.get(end).clone());
            return Value::Dict(d);
        }
        d.insert("name".into(), o.get("name").clone());
        if what == "cards" {
            let profile = |p: &Value| (p.as_str().unwrap().into(), dict! {"available" => true}.into());
            d.insert("profiles".into(), Value::Dict(list(o, "profiles").iter().map(profile).collect()));
            d.insert("active_profile".into(), o.get("active").clone());
        } else {
            d.insert("channel_map".into(), "front-left,front-right".into());
        }
        Value::Dict(d)
    };
    Value::List(list(state, from).iter().map(item).collect())
}

impl Runner for World {
    fn run(&self, cmd: &Cmd) -> Result<Output, RunError> {
        rec(dict! {"argv" => cmd.argv.clone(), "ev" => "run"});
        let state = &mut self.s().0;
        let line = cmd.argv.join(" ");
        if list(state, "fail").iter().any(|f| line.starts_with(f.as_str().unwrap())) {
            return Ok(Output { code: 1, stdout: vec![], stderr: b"failed".to_vec() });
        }
        let mut set = |kind: &str, index: &str, field: &str, to: Value| {
            let items = state.as_dict_mut().unwrap().get_mut(kind);
            let Some(Value::List(items)) = items else { return Value::Null };
            let index = index.parse::<i64>().unwrap();
            for o in items.iter_mut().filter(|o| o.get("index").as_i64() == Some(index)) {
                o.as_dict_mut().unwrap().insert(field.into(), to.clone());
            }
            Value::Null
        };
        let number = |s: &str| Value::Int(s.parse().unwrap());
        let argv: Vec<&str> = cmd.argv.iter().map(String::as_str).collect();
        let out = match argv[..] {
            ["pw-dump"] => match state.get("dump") {
                Value::Null => Value::List(vec![]),
                d => d.clone(),
            },
            ["pactl", "--format=json", "list", what] => pactl_list(state, what),
            ["pactl", "--format=json", "info"] => {
                dict! {"default_sink_name" => state.get("default").clone()}.into()
            }
            ["pactl", "move-sink-input", i, to] => set("inputs", i, "sink", number(to)),
            ["pactl", "move-source-output", i, to] => set("outputs", i, "source", number(to)),
            ["pactl", "set-card-profile", i, to] => set("cards", i, "active", to.into()),
            ["pw-metadata", ..] => Value::Null,
            _ => panic!("{line}"),
        };
        Ok(Output { code: 0, stdout: out.dumps().into_bytes(), stderr: vec![] })
    }
    fn look_path(&self, _: &str) -> bool {
        true
    }
}

/// Python stopped the pass at a file of another shape than expected; what is
/// wrong in it is ignored now, so the traces part here.
fn malformed(step: &Value) -> bool {
    let file = |k: &str| step.get("files").get(k).as_str().and_then(|t| Value::loads(t).ok());
    let bad = |v: Value| match v.as_dict() {
        Some(d) => d.values().any(|v| !matches!(v, Value::Null | Value::Str(_))),
        None => true,
    };
    file("overrides").is_some_and(bad) || file("channels").is_some_and(bad)
}

/// The recording is older than these decisions, so it says nothing about
/// what follows one: a new stream is not a move (#458), and a stream moved
/// back to the headset loses its pin elsewhere (#444).
fn decided_anew() -> bool {
    TRACE.with_borrow(|t| {
        t.iter().map(|e| text(e, "msg")).any(|m| {
            m.ends_with("opened a new stream, that is no move")
                || m.starts_with("Manual move candidate") && m.contains("-> alsa_output.usb-SteelSeries_Arctis")
        })
    })
}

#[test]
fn ticks() {
    let fx = parity();
    let (mut compared, mut all, mut anew) = (0, 0, 0);
    for sc in list(&fx, "ticks") {
        let world = World::new();
        let mut router = world.router();
        let steps = list(sc, "steps");
        let mut good = steps.iter().take_while(|s| !malformed(s)).count();
        for (i, step) in steps[..good].iter().enumerate() {
            world.step(step);
            let before = TRACE.with_borrow(Vec::len);
            let failed = router.process_tick().is_err();
            if decided_anew() {
                TRACE.with_borrow_mut(|t| t.truncate(before));
                (good, anew) = (i, anew + 1);
                break;
            }
            rec(dict! {"error" => failed, "ev" => "tick_end", "overrides" => world.overrides()});
        }
        let trace = list(sc, "trace");
        let ends = trace.iter().enumerate().filter(|(_, e)| text(e, "ev") == "tick_end").map(|(i, _)| i + 1);
        let until = if good == 0 { 0 } else { ends.clone().nth(good - 1).unwrap() };
        compare(text(sc, "name"), &trace[..until]);
        compared += good;
        all += steps.len();
    }
    println!("{compared} of {all} passes compared, {anew} scenarios end early");
    assert!(compared > 1000);
}

struct Script {
    world: Arc<World>,
    steps: std::vec::IntoIter<Value>,
}

impl Events for Script {
    fn connect(&mut self) -> bool {
        rec(dict! {"ev" => "connect"});
        true
    }
    fn listen(&mut self, timeout: f64) -> Wake {
        rec(dict! {"ev" => "listen", "timeout" => timeout});
        let Some(step) = self.steps.next() else { return Wake::Stop };
        self.world.step(&step);
        if text(&step, "listen") == "disconnect" { Wake::Disconnected } else { Wake::Tick }
    }
}

#[test]
fn main_loop() {
    let fx = parity();
    let mut compared = 0;
    for sc in list(&fx, "loops") {
        let steps = list(sc, "steps").to_vec();
        if malformed(sc.get("init")) || steps.iter().any(malformed) {
            continue;
        }
        let world = World::new();
        world.step(sc.get("init"));
        world.router().run(&mut Script { world: world.clone(), steps: steps.into_iter() });
        if decided_anew() {
            continue;
        }
        rec(dict! {"ev" => "end", "overrides" => world.overrides()});
        compare(text(sc, "name"), list(sc, "trace"));
        compared += 1;
    }
    println!("{compared} of {} loops compared", list(&fx, "loops").len());
    assert!(compared > 10);
}

#[test]
fn power() {
    let fx = parity();
    assert!(!list(&fx, "power").is_empty());
    for c in list(&fx, "power") {
        let got = match Value::loads(text(c, "body")).map(|v| power_in_status(&v)) {
            Ok(HeadsetPower::On) => "on",
            Ok(HeadsetPower::Off) => "off",
            Ok(HeadsetPower::Unknown) => "unknown",
            Err(_) => "error",
        };
        assert_eq!(got, text(c, "power"), "{}", text(c, "body"));
    }
}

#[test]
fn a_broken_pin_does_not_stop_the_others() {
    let world = World::new();
    let sink = |i: i64, name: &str| Value::from(dict! {"index" => i, "name" => name});
    let app = dict! {"index" => 7, "sink" => 1, "props" => dict! {"application.name" => "mpv"}};
    let state = dict! {
        "sinks" => vec![sink(1, "tv"), sink(2, "Arctis_Chat")], "default" => "tv",
        "inputs" => vec![Value::from(dict! {
            "index" => 6, "sink" => 1, "props" => dict! {"application.name" => "bad"}
        }), app.into()],
    };
    let files = dict! {"overrides" => r#"{"bad": [1], "mpv": "Arctis_Chat"}"#, "channels" => "[1]"};
    world.step(&dict! {"state" => state, "files" => files}.into());
    world.router().process_tick().unwrap();
    let moved = Value::from(vec!["pactl", "move-sink-input", "7", "2"]);
    assert!(TRACE.take().iter().any(|e| e.get("argv") == &moved));
    // Nothing was learned, so the file is as it was.
    assert_eq!(world.overrides().as_str(), Some(r#"{"bad": [1], "mpv": "Arctis_Chat"}"#));
}

#[test]
fn lost_moves() {
    let sink = |i: i64, name: &str| Value::from(dict! {"index" => i, "name" => name});
    let state = |on: i64| {
        let app = dict! {"index" => 7, "sink" => on, "props" => dict! {"application.name" => "mpv"}};
        let sinks = vec![sink(1, "alsa_output.tv"), sink(2, "Arctis_Chat"), sink(3, "buds")];
        dict! {"sinks" => sinks, "default" => "buds", "inputs" => vec![Value::from(app)]}
    };
    let pins = r#"{"mpv": "Arctis_Chat"}"#;
    let start = || {
        let world = World::new();
        world.step(&dict! {"files" => dict! {"overrides" => pins}}.into());
        let mut router = world.router();
        router.move_tries = 3;
        (world, router)
    };
    // One pass with the stream on `on`: whether it was sent to the pin.
    let pass = |world: &World, router: &mut Router, on: i64| {
        world.step(&dict! {"dt" => 5.0, "state" => state(on)}.into());
        TRACE.take();
        router.process_tick().unwrap();
        TRACE.take().iter().any(|e| e.get("argv").as_list().is_some_and(|a| a.get(1).and_then(Value::as_str) == Some("move-sink-input")))
    };

    // Stays where it was: sent again, and nothing learned.
    let (world, mut router) = start();
    assert!(pass(&world, &mut router, 1));
    assert!(pass(&world, &mut router, 1));
    assert!(!pass(&world, &mut router, 2));
    assert_eq!(world.overrides().as_str(), Some(pins));
    // Arrived since, so moving it back is the user's doing.
    assert!(!pass(&world, &mut router, 1));
    assert!(!pass(&world, &mut router, 1));
    assert!(world.overrides().as_str().unwrap().contains("alsa_output.tv"));

    // Somewhere else than before: that was the user as well.
    let (world, mut router) = start();
    assert!(pass(&world, &mut router, 1));
    assert!(!pass(&world, &mut router, 3));
    assert!(!pass(&world, &mut router, 3));
    assert!(world.overrides().as_str().unwrap().contains("buds"));

    // It will not go: not sent for ever.
    let (world, mut router) = start();
    let sent = (0..10).filter(|_| pass(&world, &mut router, 1)).count();
    assert_eq!(sent, 3);
}

#[test]
fn only_routes_wake() {
    let node = |id: i64, class: &str, name: &str| -> Value {
        let props = dict! {"media.class" => class, "node.name" => name};
        dict! {"id" => id, "type" => "PipeWire:Interface:Node", "info" => dict! {"props" => props}}.into()
    };
    let link = |id: i64, from: i64, to: i64| -> Value {
        let info = dict! {"output-node-id" => from, "input-node-id" => to};
        dict! {"id" => id, "type" => "PipeWire:Interface:Link", "info" => info}.into()
    };
    let base = [
        node(1, "Audio/Sink", "tv"),
        node(2, "Stream/Output/Audio", "mpv"),
        node(3, "Stream/Output/Audio", "Arctis_Game_sink_out"),
    ];
    let hash = |extra: &[Value]| routes(&base.iter().chain(extra).cloned().map(Arc::new).collect());
    assert_eq!(hash(&[]), hash(&[link(9, 3, 1)]));
    assert_eq!(hash(&[]), hash(&[node(9, "Stream/Input/Audio", "rec")]));
    assert_ne!(hash(&[]), hash(&[link(9, 2, 1)]));
    assert_ne!(hash(&[]), hash(&[node(9, "Audio/Sink", "buds")]));
}

// ── later fixes ─────────────────────────────────────────────────────────────

const HEADSET: &str = "alsa_output.usb-SteelSeries_Arctis_Nova_Pro_Omni-00.analog-stereo";
const SPEAKERS: &str = "alsa_output.pci-0000_10_00.6.analog-stereo";

/// Passes over one application whose stream changes.
struct App {
    world: Arc<World>,
    router: Router,
}

impl App {
    fn new(pins: &str) -> App {
        let world = World::new();
        world.step(&dict! {"files" => dict! {"overrides" => pins}}.into());
        let mut router = world.router();
        router.move_tries = 3;
        App { world, router }
    }
    /// The sink a stream ends up on, after a pass that finds it on `on`.
    fn pass(&mut self, stream: i64, on: Option<i64>, dt: f64) -> Option<i64> {
        let names = ["Arctis_Game", "Arctis_Media", HEADSET, SPEAKERS];
        let sinks = names.iter().zip(1..).map(|(n, i)| Value::from(dict! {"index" => i, "name" => *n}));
        let props = dict! {"application.name" => "Chromium", "application.process.binary" => "game"};
        let input = dict! {"index" => stream, "sink" => on, "props" => props};
        let state = dict! {
            "sinks" => sinks.collect::<Vec<_>>(), "default" => "Arctis_Game", "inputs" => vec![Value::from(input)],
        };
        self.world.step(&dict! {"dt" => dt, "state" => state}.into());
        self.router.process_tick().unwrap();
        self.world.s().0.get("inputs").as_list().unwrap()[0].get("sink").as_i64()
    }
    fn pins(&self) -> Value {
        Value::loads(self.world.overrides().as_str().unwrap()).unwrap()
    }
}

/// Wine games open their audio again seconds after starting (#458).
#[test]
fn a_new_stream_is_not_a_move() {
    let pins = r#"{"Chromium|game": "Arctis_Game"}"#;
    let mut app = App::new(pins);
    assert_eq!(app.pass(10, Some(2), 0.0), Some(1));
    assert_eq!(app.pass(11, Some(2), 5.0), Some(1));
    assert_eq!(app.pass(11, Some(1), 5.0), Some(1));
    assert_eq!(app.pins(), Value::loads(pins).unwrap());
    // The first pass may come before the stream is linked, and the move then
    // sent may be lost.
    app.pass(12, None, 5.0);
    assert_eq!(app.pass(12, Some(2), 0.2), Some(1));
    assert_eq!(app.pass(12, Some(1), 5.0), Some(1));
    assert_eq!(app.pins(), Value::loads(pins).unwrap());

    // The same stream elsewhere is the user's doing, also when a pass falls
    // between its two links.
    app.pass(12, None, 5.0);
    app.pass(12, Some(1), 0.2);
    app.pass(12, None, 0.2);
    assert_eq!(app.pass(12, Some(2), 0.2), Some(2));
    assert_eq!(app.pass(12, Some(2), 3.0), Some(2));
    assert_eq!(app.pins(), dict! {"Chromium|game" => "Arctis_Media"}.into());
}

/// PipeWire's ALSA plugin tells the program and its process on the client
/// only, not on the stream.
#[test]
fn games_that_play_through_alsa() {
    let route = |binary: &str, steam: bool| {
        let world = World::new();
        let proc = world.home.path().join("proc/4321");
        std::fs::create_dir_all(&proc).unwrap();
        std::fs::write(proc.join("environ"), if steam { "A=b\0SteamGameId=238960\0" } else { "A=b\0" }).unwrap();
        let object = |id: i64, kind: &str, props: Dict| {
            let kind = format!("PipeWire:Interface:{kind}");
            Value::from(dict! {"id" => id, "type" => kind, "info" => dict! {"props" => props}})
        };
        let app = format!("PipeWire ALSA [{binary}]");
        let stream = dict! {
            "application.name" => app.clone(), "client.id" => 7, "media.class" => "Stream/Output/Audio",
            "node.name" => format!("alsa_playback.{binary}"),
        };
        let client = dict! {
            "application.name" => app.clone(), "application.process.binary" => binary,
            "application.process.id" => 4321, "client.api" => "alsa", "pipewire.sec.pid" => 4321,
        };
        let link = dict! {"output-node-id" => 8, "input-node-id" => 2};
        let dump = vec![
            object(2, "Node", dict! {"media.class" => "Audio/Sink", "node.name" => "Arctis_Media"}),
            object(8, "Node", stream),
            object(7, "Client", client),
            dict! {"id" => 9, "type" => "PipeWire:Interface:Link", "info" => link}.into(),
        ];
        let sinks = ["Arctis_Game", "Arctis_Media"].iter().zip(1..);
        let sinks: Vec<_> = sinks.map(|(n, i)| Value::from(dict! {"index" => i, "name" => *n})).collect();
        let state = dict! {"sinks" => sinks, "default" => "Arctis_Media", "dump" => dump};
        world.step(&dict! {"files" => dict! {"overrides" => "{}"}, "state" => state}.into());
        world.router().process_tick().unwrap();
        let pins = Value::loads(world.overrides().as_str().unwrap()).unwrap();
        pins.get(&app).as_str().map(str::to_string)
    };
    assert_eq!(route("wine64-preloader", false).as_deref(), Some("Arctis_Game"));
    assert_eq!(route("tf_linux64", true).as_deref(), Some("Arctis_Game"));
    assert_eq!(route("aplay", false), None);
}

/// Moved back from the speakers in the desktop's sound settings (#444).
#[test]
fn back_to_the_headset_undoes_a_pin_elsewhere() {
    for key in ["Chromium|game", "Chromium"] {
        let mut app = App::new(&format!(r#"{{"{key}": "{SPEAKERS}", "Spotify": "Arctis_Media"}}"#));
        assert_eq!(app.pass(10, Some(4), 0.0), Some(4));
        assert_eq!(app.pass(10, Some(3), 5.0), Some(3));
        assert_eq!(app.pins().get(key).as_str(), Some(SPEAKERS), "not before it is stable");
        // Then it is as any browser without a pin.
        assert_eq!(app.pass(10, Some(3), 2.5), Some(2));
        assert_eq!(
            app.pins(),
            dict! {"Spotify" => "Arctis_Media", "Chromium|game" => "Arctis_Media"}.into()
        );
    }
    // From a channel it is WirePlumber's doing, as before.
    let pins = r#"{"Chromium|game": "Arctis_Media"}"#;
    let mut app = App::new(pins);
    assert_eq!(app.pass(10, Some(2), 0.0), Some(2));
    assert_eq!(app.pass(10, Some(3), 5.0), Some(2));
    assert_eq!(app.pins(), Value::loads(pins).unwrap());
}

/// With the headset off, streams go where the daemon redirects to.
#[test]
fn headset_off_follows_the_redirect() {
    const TV: &str = "alsa_output.pci-0000_09_00.1.hdmi-surround71";
    const TV_BEFORE: &str = "alsa_output.pci-0000_09_00.1.hdmi-stereo";
    const SPDIF: &str = "alsa_output.pci-0000_0b_00.4.iec958-stereo";
    let sink = |i: i64, name: &str, nick: &str, priority: &str, vendor: &str| {
        let props = dict! {"node.nick" => nick, "device.priority" => priority, "device.vendor.id" => vendor};
        Value::from(dict! {"index" => i, "name" => name, "props" => props})
    };
    // Where a stream on Media goes; `live`: Chat plays on a device of its own.
    let goes = |settings: &str, default: &str, live: bool| {
        let world = World::new();
        let input = dict! {"index" => 10, "sink" => 4, "props" => dict! {"application.name" => "Edge"}};
        let state = dict! {
            "power" => "off", "default" => default, "inputs" => vec![Value::from(input)],
            "sinks" => vec![
                sink(1, TV, "Q95A", "700", ""), sink(2, SPDIF, "ALC892 Digital", "900", ""),
                sink(3, HEADSET, "Arctis", "1000", "0x1038"), sink(4, "Arctis_Media", "", "", ""),
            ],
        };
        let channels = if live { dict! {"chat" => SPDIF} } else { Dict::new() };
        let files = dict! {"settings" => settings, "channels" => Value::Dict(channels).dumps()};
        world.step(&dict! {"state" => state, "files" => files}.into());
        world.router().process_tick().unwrap();
        world.s().0.get("inputs").as_list().unwrap()[0].get("sink").as_i64()
    };
    let on = |rest: &str| format!("redirect_audio_on_disconnect: true\n{rest}");
    let device = "redirect_audio_on_disconnect_device: HDMI 0\n";
    let remembered = |of: &str| {
        on(&format!(
            "{device}redirect_audio_on_disconnect_node: {TV_BEFORE}\nredirect_audio_on_disconnect_node_for: {of}\n"
        ))
    };
    for live in [false, true] {
        let to = |settings: &str| goes(settings, SPDIF, live);
        assert_eq!(to(&on("redirect_audio_on_disconnect_device: Q95A\n")), Some(1));
        // Its nick changed: the node it was, the Output channel's device, or
        // the best that is not the headset.
        assert_eq!(to(&remembered("HDMI 0")), Some(1));
        assert_eq!(to(&remembered("Speakers")), Some(2));
        assert_eq!(to(&on(&format!("{device}external_output_device: Q95A\n"))), Some(1));
        assert_eq!(to(&on(&format!("{device}external_output_device: Arctis\n"))), Some(2));
        // Also from a default that is the headset itself.
        let q95a = on("redirect_audio_on_disconnect_device: Q95A\n");
        assert_eq!(goes(&q95a, "Arctis_Media", live), Some(1));
        // Off, or unreadable: the default as ever.
        assert_eq!(to("redirect_audio_on_disconnect: false\nredirect_audio_on_disconnect_device: Q95A\n"), Some(2));
        assert_eq!(to("{broken"), Some(2));
    }
}
