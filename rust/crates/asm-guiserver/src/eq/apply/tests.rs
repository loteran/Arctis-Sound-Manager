use super::*;
use crate::testing::{self, Test};
use std::time::{Duration, Instant};

/// What `pw-dump` says of these nodes.
fn graph(t: &Test, nodes: &[&str]) {
    let node = |(i, name): (usize, &&str)| {
        dict! {"id" => 100 + i, "type" => "PipeWire:Interface:Node", "info" => dict! {"props" => dict! {"node.name" => *name}}}
    };
    let nodes: Vec<_> = nodes.iter().enumerate().map(node).collect();
    t.runner.on("pw-dump", 0, &Value::from(nodes).dumps());
}

fn setup() -> Test {
    let t = testing::ctx();
    t.installed(&["systemctl"]);
    t.runner.on("systemctl", 0, "");
    t.runner.on("pw-cli", 0, "");
    t.runner.on("pw-metadata", 0, "");
    t.runner.on("pactl", 0, "[]");
    graph(&t, &["effect_input.sonar-game-eq", "effect_input.sonar-chat-eq", "effect_output.sonar-micro-eq"]);
    t
}

fn apply(t: &Test, channel: &str, gain: f64) -> bool {
    let band = dict! {"freq" => 100, "gain" => gain, "q" => 1, "type" => "peakingEQ", "enabled" => true};
    let args = dict! {"channel" => channel, "bands" => vec![band], "basses" => 0, "voix" => 0, "aigus" => 0};
    t.call("equalizer.apply", args).unwrap().truthy()
}

/// The commands that change something.
fn changes(t: &Test) -> Vec<String> {
    let reads = ["pw-dump", "pactl --format=json", "systemctl --user is-active", "systemctl --user show"];
    let plain = |c: String| c.strip_prefix("/bin/").map_or(c.clone(), String::from);
    let commands = t.runner.commands().into_iter().map(plain);
    commands.filter(|c| !reads.iter().any(|r| c.starts_with(r))).collect()
}

fn asked(t: &Test) -> Vec<String> {
    std::mem::take(&mut *lock(&t.daemon.calls)).into_iter().map(|(name, _)| name).collect()
}

fn until(what: &str, mut f: impl FnMut() -> bool) {
    let end = Instant::now() + Duration::from_secs(10);
    while !f() {
        assert!(Instant::now() < end, "{what}");
        std::thread::sleep(Duration::from_millis(5));
    }
}

fn restarts(commands: &[String]) -> usize {
    commands.iter().filter(|c| c.contains("restart") && c.contains("filter-chain")).count()
}

#[test]
fn one_channel() {
    let t = setup();
    // New: the chain has to be started with it.
    assert!(apply(&t, "game", 3.0));
    assert_eq!(restarts(&changes(&t)), 1);
    assert_eq!(asked(&t), ["Config.RecreateLoopbackSingle", "Config.ApplyChannelOutputs"]);
    // The same again: nothing to do but the links.
    assert!(apply(&t, "game", 3.0));
    assert_eq!((changes(&t), asked(&t)), (vec![], vec!["Config.ApplyChannelOutputs".to_string()]));
    // Another value: the running chain gets it.
    assert!(apply(&t, "game", 5.0));
    let ran = changes(&t);
    assert!(ran.len() == 1 && ran[0].starts_with("pw-cli set-param 100 Props") && ran[0].contains("Gain"), "{ran:?}");
    // Chat has no spatial stage, so nothing for the daemon.
    asked(&t);
    assert!(apply(&t, "chat", 1.0));
    assert_eq!(asked(&t), Vec::<String>::new());
    assert!(t.call("equalizer.apply", dict! {"channel" => "../x"}).is_err());
}

#[test]
fn failures() {
    let t = setup();
    // The node does not come back.
    graph(&t, &[]);
    assert!(!apply(&t, "game", 1.0));
    // Its file is there now: it waits for the chain, which is started.
    changes(&t);
    t.runner.on("systemctl --user is-active", 3, "inactive");
    assert!(apply(&t, "game", 2.0));
    let ran = changes(&t);
    assert!(ran.iter().any(|c| c.contains("start") && c.contains("filter-chain")), "{ran:?}");
    // In safe mode the daemon starts it.
    t.write_config("filter_chain_safe_mode.json", "{}");
    assert!(apply(&t, "game", 3.0));
    assert_eq!(changes(&t), Vec::<String>::new());

    let t = setup();
    t.runner.on("systemctl --user restart", 1, "");
    assert!(!apply(&t, "game", 1.0));
    // A chain that refuses the values is restarted.
    let t = setup();
    assert!(apply(&t, "chat", 1.0));
    changes(&t);
    t.runner.on("pw-cli", 1, "");
    assert!(apply(&t, "chat", 2.0));
    assert!(changes(&t).iter().any(|c| c.starts_with("pw-cli")));
}

#[test]
fn restarts_keep_their_distance() {
    let t = setup();
    let clock = &t.ctx.tools.clock;
    let start = clock.monotonic();
    for _ in 0..3 {
        assert!(t.ctx.restart_filter_chain(1.0));
    }
    let took = clock.monotonic() - start;
    assert!((5.0..6.0).contains(&took), "{took}");
    // None was taken for a repetition of the one before.
    assert_eq!(restarts(&changes(&t)), 3);
}

#[test]
fn only_microphone_recordings_move() {
    let t = setup();
    t.runner.on("pactl --format=json list sources", 0, r#"[
        {"index":1,"name":"alsa_input.mic"},{"index":2,"name":"alsa_output.tv.monitor"},
        {"index":3,"name":"effect_output.sonar-micro-eq"}]"#);
    t.runner.on("pactl --format=json list source-outputs", 0, r#"[
        {"index":10,"source":1,"properties":{"application.name":"Discord"}},
        {"index":11,"source":2,"properties":{"application.name":"OBS"}},
        {"index":12,"source":1,"properties":{"node.name":"effect_input.sonar-micro-eq"}}]"#);
    assert!(apply(&t, "micro", 1.0));
    let ran = changes(&t);
    let moves: Vec<_> = ran.iter().filter(|c| c.contains("move-source-output")).collect();
    assert_eq!(moves, ["pactl move-source-output 10 3"]);
    let name = r#"{"name": "effect_output.sonar-micro-eq"}"#;
    for key in ["default.configured.audio.source", "default.audio.source"] {
        assert!(ran.contains(&format!("pw-metadata 0 {key} {name}")), "{ran:?}");
    }
}

#[test]
fn all_channels() {
    let t = setup();
    t.write_config("settings/general_settings.yaml", "aux_enabled: true\n");
    let done = || t.call("equalizer.apply_all_from_files", Value::Null);
    assert_eq!(done(), Ok(dict! {"ok" => true}.into()));
    assert_eq!(restarts(&changes(&t)), 1);
    assert_eq!(asked(&t), ["Config.RegenerateHesuvi", "Config.RecreateLoopbacksGameMedia", "Config.ApplyChannelOutputs"]);
    assert!(t.ctx.env().eq_conf_path("aux").exists());
    // Nothing changed: nothing restarts.
    assert_eq!(done(), Ok(dict! {"ok" => true}.into()));
    assert_eq!(changes(&t), Vec::<String>::new());
    until("the headset's part", || asked(&t).contains(&"Config.ApplySpatialAudio".into()));

    let preset = |name: &str| t.call("equalizer.apply_preset", dict! {"channel" => "chat", "name" => name}).unwrap();
    assert_eq!(preset("none"), dict! {"ok" => false, "error" => "preset not found"}.into());
    assert_eq!(preset("Flat"), dict! {"ok" => true}.into());
    assert_eq!(t.ctx.active_preset("chat"), "Flat");
}

fn toggled(t: &Test, from: &str, to: &str) {
    let r = t.call("equalizer.mode.toggle", Value::Null);
    assert_eq!(r, Ok(dict! {"from" => from, "to" => to}.into()));
    until("the switch", || !t.ctx.eq.toggling.load(Ordering::SeqCst));
}

#[test]
fn mode_switch() {
    let t = setup();
    t.write_config("devices/x.yaml", "a: [0x06, 0x3b, 0x01]\n");
    t.write_config("routing_overrides.json", r#"{"mpv": "effect_input.sonar-game-eq", "a": "tv"}"#);
    assert_eq!(t.call("equalizer.mode", Value::Null), Ok(dict! {"mode" => "custom"}.into()));
    toggled(&t, "custom", "sonar");
    assert_eq!((t.config(".eq_mode"), t.config("devices/x.yaml")), ("sonar".into(), "a: [0x06, 0x3b, 0x00]\n".into()));
    assert_eq!(t.config("routing_overrides.json"), "{\n  \"mpv\": \"Arctis_Game\",\n  \"a\": \"tv\"\n}");
    let ran = changes(&t);
    assert_eq!(restarts(&ran), 1);
    assert!(ran.contains(&r#"pw-metadata 0 default.audio.sink {"name": "effect_input.sonar-game-eq"}"#.into()));

    // It cannot be restarted: everything as before.
    t.runner.on("systemctl --user restart", 1, "");
    // Past the time in which one restart stands for the next.
    t.ctx.tools.clock.sleep(60.0);
    toggled(&t, "sonar", "custom");
    assert_eq!((t.config(".eq_mode"), t.config("devices/x.yaml")), ("sonar".into(), "a: [0x06, 0x3b, 0x00]\n".into()));

    t.ctx.eq.toggling.store(true, Ordering::SeqCst);
    assert_eq!(t.call("equalizer.mode.toggle", Value::Null), Ok(false.into()));
}
