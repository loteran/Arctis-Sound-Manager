use crate::daemon::FakeDaemon;
use crate::testing::{self, Test};
use crate::{Ctx, lock};
use asm_base::{Output, Value, dict};
use std::collections::BTreeSet;
use std::sync::{Arc, Mutex};

const HEADSET: &str = "alsa_output.usb-SteelSeries_Arctis.game";
const NODES: [&str; 12] = [
    "effect_output.sonar-game-eq", "effect_input.sonar-game-eq", "effect_output.sonar-chat-eq",
    "effect_input.sonar-chat-eq", "effect_output.sonar-output-eq", "effect_input.sonar-output-eq",
    "effect_input.sonar-micro-eq", HEADSET, "alsa_output.dac", "alsa_output.tv", "alsa_input.desk",
    "alsa_input.headset",
];
const SINKS: &str = r#"[
 {"index":1,"name":"Arctis_Game"},
 {"index":2,"name":"alsa_output.usb-SteelSeries_Arctis.game","properties":{"node.nick":"Arctis","device.vendor.id":"0x1038"}},
 {"index":3,"name":"alsa_output.dac","properties":{"node.nick":"DAC"}},
 {"index":4,"name":"alsa_output.tv","properties":{"node.nick":"TV"}},
 {"index":5,"name":"alsa_output.unplugged","properties":{"node.nick":"Unplugged"}}]"#;
const SOURCES: &str = r#"[
 {"index":8,"name":"alsa_input.desk","properties":{"node.name":"alsa_input.desk","node.description":"Desk"}},
 {"index":9,"name":"alsa_input.headset","properties":{"node.name":"alsa_input.headset","node.description":"Headset"}},
 {"index":10,"name":"alsa_output.dac.monitor","properties":{"node.name":"alsa_output.dac","media.class":"Audio/Sink"}}]"#;

/// PipeWire and the daemon, which links the channels as the files say.
#[derive(Default)]
struct World {
    /// The daemon links nothing any more.
    stuck: bool,
    /// Where it was then.
    was: Vec<(String, String)>,
    /// (output port, input port)
    mic: BTreeSet<(i64, i64)>,
    /// pw-link fails.
    no_links: bool,
}

fn id(name: &str) -> i64 {
    NODES.iter().position(|n| *n == name).unwrap() as i64 * 100 + 100
}

fn ports(from: &str, to: &str) -> [(i64, i64); 2] {
    [1, 2].map(|ch| (id(from) + ch, id(to) + 10 + ch))
}

fn routes(t: &Ctx, calls: &[(String, Vec<Value>)]) -> Vec<(String, String)> {
    let outputs = t.channel_outputs();
    let of = |ch: &str| outputs.get(ch).and_then(Value::as_str).unwrap_or(HEADSET).to_string();
    let output = calls.iter().rev().find_map(|(name, args)| {
        (name == "Settings.SetSetting" && args[0].as_str() == Some("external_output_device")).then(|| args[1].clone())
    });
    let output = match output.as_ref().and_then(Value::as_str) {
        Some("\"TV\"") => "alsa_output.tv",
        Some("\"Arctis\"") => HEADSET,
        _ => "alsa_output.dac",
    };
    vec![("game".into(), of("game")), ("chat".into(), of("chat")), ("output".into(), output.into())]
}

fn graph(w: &World, routes: &[(String, String)]) -> String {
    let mut all = Vec::new();
    let object = |id: i64, kind: &str, props: asm_base::Dict| {
        let info = dict! {"state" => "active", "props" => props};
        Value::from(dict! {"id" => id, "type" => format!("PipeWire:Interface:{kind}"), "info" => info})
    };
    for n in NODES {
        all.push(object(id(n), "Node", dict! {"node.name" => n}));
        for (i, ch) in ["FL", "FR"].into_iter().enumerate() {
            for (direction, base) in [("out", 1), ("in", 11)] {
                let props = dict! {"node.id" => id(n), "port.direction" => direction, "audio.channel" => ch, "port.name" => ch};
                let mut port = object(id(n) + base + i as i64, "Port", props);
                let full = if direction == "out" { "output" } else { "input" };
                port.as_dict_mut().unwrap()["info"].as_dict_mut().unwrap().insert("direction".into(), full.into());
                all.push(port);
            }
        }
    }
    let out = routes.iter().flat_map(|(ch, to)| ports(&format!("effect_output.sonar-{ch}-eq"), to));
    for (i, (a, b)) in out.chain(w.mic.iter().copied()).enumerate() {
        let props = dict! {
            "link.output.node" => a / 100 * 100, "link.output.port" => a,
            "link.input.node" => b / 100 * 100, "link.input.port" => b,
        };
        all.push(object(5000 + i as i64, "Link", props));
    }
    Value::List(all).dumps()
}

fn desk() -> (Test, Arc<Mutex<World>>) {
    let t = testing::ctx();
    let w = Arc::new(Mutex::new(World::default()));
    lock(&w).mic.extend(ports("alsa_input.headset", "effect_input.sonar-micro-eq"));
    t.write_config(".eq_mode", "sonar");
    t.runner.on("pactl --format=json list sinks", 0, SINKS);
    t.runner.on("pactl --format=json list sources", 0, SOURCES);
    let said = |text: String| Ok(Output { code: 0, stdout: text.into(), stderr: vec![] });
    t.runner.answer("pw-dump", {
        let (ctx, daemon, w) = (Arc::downgrade(&t.ctx), t.daemon.clone(), w.clone());
        move |_| {
            let mut w = lock(&w);
            if !w.stuck {
                w.was = routes(&ctx.upgrade().unwrap(), &lock(&daemon.calls));
            }
            said(graph(&w, &w.was))
        }
    });
    t.runner.answer("pw-link", {
        let w = w.clone();
        move |cmd| {
            let mut w = lock(&w);
            let ports: Vec<i64> = cmd.argv.iter().filter_map(|a| a.parse().ok()).collect();
            let link = (ports[0], ports[1]);
            if cmd.argv.iter().any(|a| a == "-d") {
                w.mic.remove(&link);
            } else if !w.no_links {
                w.mic.insert(link);
            }
            said(String::new())
        }
    });
    settings(&t.daemon, dict! {"external_output_device" => "DAC"});
    answer(&t.daemon, "Settings.SetSetting", true.into());
    answer(&t.daemon, "Settings.RestoreDeviceSetting", true.into());
    answer(&t.daemon, "Config.ApplyChannelOutputs", true.into());
    (t, w)
}

fn answer(daemon: &FakeDaemon, call: &str, v: Value) {
    lock(&daemon.answers).insert(call.into(), Ok(v));
}

fn settings(daemon: &FakeDaemon, general: asm_base::Dict) {
    let all = dict! {
        "general" => general, "physical_out" => HEADSET, "physical_out_chat" => HEADSET,
        "physical_in" => "alsa_input.headset",
    };
    answer(daemon, "Settings.GetSettings", Value::from(all).dumps().into());
}

fn told(t: &Test, call: &str) -> Vec<String> {
    let calls = lock(&t.daemon.calls);
    calls.iter().filter(|(n, _)| n.ends_with(call)).map(|(_, a)| Value::List(a.clone()).dumps()).collect()
}

fn cycle(t: &Test, channel: &str, devices: &[&str]) -> Result<String, String> {
    t.ctx.cycle_device(channel, &devices.iter().map(|d| d.to_string()).collect::<Vec<_>>())
}

#[test]
fn a_channel_goes_through_its_list() {
    let (t, _) = desk();
    t.write_config("channel_output_devices.json", r#"{"chat": "alsa_output.dac"}"#);
    let list = ["", "alsa_output.unplugged", "alsa_output.tv", "alsa_output.dac"];
    let next = || cycle(&t, "game", &list);
    assert_eq!(next().as_deref(), Ok("TV"));
    assert_eq!(t.config("channel_output_devices.json"), r#"{"chat": "alsa_output.dac", "game": "alsa_output.tv"}"#);
    assert_eq!(next().as_deref(), Ok("DAC"));
    assert_eq!(next().as_deref(), Ok("Arctis"));
    assert_eq!(t.config("channel_output_devices.json"), r#"{"chat": "alsa_output.dac"}"#);
}

#[test]
fn what_cannot_be_switched() {
    let (t, _) = desk();
    let error = |channel: &str, devices: &[&str]| cycle(&t, channel, devices).unwrap_err();
    assert!(error("game", &["", "alsa_output.unplugged"]).contains("no other"));
    assert!(error("game", &["alsa_output.gone"]).contains("no other"));
    assert!(error("media", &["", "alsa_output.tv"]).contains("media channel is unavailable"));
    assert!(error("x", &[]).contains("unknown channel"));
    assert!(told(&t, "SetSetting").is_empty() && t.config("channel_output_devices.json").is_empty());
    lock(&t.daemon.answers).clear();
    assert!(error("game", &["", "alsa_output.tv"]).contains("daemon"));
    t.write_config(".eq_mode", "custom");
    assert!(error("game", &["", "alsa_output.tv"]).contains("Sonar mode"));
}

/// The receiver stays plugged in, and would swallow the sound.
#[test]
fn a_headset_that_is_off_is_left_out() {
    let (t, _) = desk();
    t.write_config("channel_output_devices.json", r#"{"game": "alsa_output.tv"}"#);
    answer(&t.daemon, "Status.GetStatus", r#"{"headset": {"headset_power_status": {"value": "offline"}}}"#.into());
    assert!(cycle(&t, "game", &["", "alsa_output.tv"]).is_err());
    assert_eq!(cycle(&t, "game", &["", "alsa_output.tv", "alsa_output.dac"]).as_deref(), Ok("DAC"));
}

#[test]
fn a_failed_switch_is_undone() {
    let (t, w) = desk();
    t.write_config("channel_output_devices.json", r#"{"game": "alsa_output.dac"}"#);
    t.ctx.tools.pw_dump();
    lock(&w).stuck = true;
    let e = cycle(&t, "game", &["alsa_output.dac", "alsa_output.tv"]).unwrap_err();
    assert!(e.contains("could not link game to alsa_output.tv"), "{e}");
    assert_eq!(t.config("channel_output_devices.json"), r#"{"game": "alsa_output.dac"}"#);
    assert_eq!(told(&t, "ApplyChannelOutputs").len(), 2);

    let e = cycle(&t, "output", &["alsa_output.dac", "alsa_output.tv"]).unwrap_err();
    assert!(e.contains("could not link output"), "{e}");
    let undo = r#"["external_output_device", "{\"expected\": \"TV\", \"previous\": \"DAC\", \"auto_target\": null}"]"#;
    assert_eq!(told(&t, "RestoreDeviceSetting"), [undo]);
    assert_eq!(t.config("output_preference.json"), "");
}

#[test]
fn the_output_channel() {
    let (t, w) = desk();
    assert_eq!(cycle(&t, "output", &["alsa_output.dac", "alsa_output.tv"]).as_deref(), Ok("TV"));
    assert_eq!(told(&t, "SetSetting"), [r#"["external_output_device", "\"TV\""]"#]);
    assert!(t.config("output_preference.json").contains("alsa_output.tv"));
    // Chosen by ASM: it is what it plays to that counts.
    settings(&t.daemon, dict! {"external_output_device" => Value::Null});
    lock(&w).stuck = true;
    let e = cycle(&t, "output", &["alsa_output.tv", "alsa_output.dac"]).unwrap_err();
    assert!(e.contains("could not link output to alsa_output.dac"), "{e}");
    assert!(told(&t, "RestoreDeviceSetting")[0].contains(r#"\"auto_target\": \"alsa_output.tv\""#));
}

#[test]
fn the_microphone() {
    let (t, w) = desk();
    let list = ["alsa_input.desk", "alsa_input.headset"];
    let headset: BTreeSet<_> = ports("alsa_input.headset", "effect_input.sonar-micro-eq").into();
    assert_eq!(cycle(&t, "micro", &list).as_deref(), Ok("Desk"));
    assert_eq!(told(&t, "SetSetting"), [r#"["micro_input_source", "\"alsa_input.desk\""]"#]);
    assert_eq!(lock(&w).mic, ports("alsa_input.desk", "effect_input.sonar-micro-eq").into());

    let (t, w) = desk();
    lock(&w).no_links = true;
    assert!(cycle(&t, "micro", &list).unwrap_err().contains("could not link"));
    assert_eq!(told(&t, "RestoreDeviceSetting").len(), 1);
    lock(&w).no_links = false;
    assert_eq!(cycle(&t, "micro", &list).as_deref(), Ok("Desk"));
    assert_ne!(lock(&w).mic, headset);
}

/// Every channel of a link has to be there, on each stage.
#[test]
fn half_a_link_is_none() {
    let (_t, w) = desk();
    let routes = vec![("game".to_string(), "alsa_output.tv".to_string())];
    let graph = Value::loads(&graph(&lock(&w), &routes)).unwrap();
    let mut graph: Vec<_> = graph.as_list().unwrap().iter().cloned().map(Arc::new).collect();
    assert!(super::plays_to(&graph, "game", "alsa_output.tv"));
    assert!(!super::plays_to(&graph, "game", "alsa_output.dac"));
    let link = graph.iter().position(|o| o.get("type").as_str().unwrap().ends_with("Link")).unwrap();
    graph.remove(link);
    assert!(!super::plays_to(&graph, "game", "alsa_output.tv"));
}
