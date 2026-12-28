use super::*;
use crate::testing::{self, Test};

const SINKS: &str = r#"[
 {"index":1,"name":"Arctis_Game","state":"IDLE","volume":{"front-left":{"value":32768},"front-right":{"value":32768}}},
 {"index":2,"name":"Arctis_Chat","volume":{"front-left":{"value":65536}}},
 {"index":3,"name":"Arctis_Media","volume":{"front-left":{"value":65536}}},
 {"index":11,"name":"Arctis_Game","state":"RUNNING","volume":{"front-left":{"value":16384}}},
 {"index":4,"name":"alsa_output.tv","description":"The TV","volume":{"mono":{"value":65536}},
  "properties":{"node.nick":"TV","node.description":"The TV"}},
 {"index":5,"name":"alsa_output.dac","volume":{"mono":{"value":65536}},"properties":{"node.nick":"DAC"}}]"#;
const INPUTS: &str = r#"[
 {"index":70,"sink":11,"volume":{"front-left":{"value":65536}},"properties":{"application.name":"mpv","application.process.id":"42"}},
 {"index":71,"sink":4,"volume":{"front-left":{"value":65536}},"properties":{"application.name":"Firefox"}}]"#;
const SOURCES: &str = r#"[{"index":9,"name":"alsa_input.mic","volume":{"mono":{"value":32768}},"properties":{"node.name":"alsa_input.mic"}}]"#;
const RECORDERS: &str = r#"[{"index":90,"source":9,"properties":{"application.name":"Discord"}}]"#;

fn sound(t: &Test) {
    t.runner.on("pactl", 0, "");
    t.runner.on("pactl --format=json list sinks", 0, SINKS);
    t.runner.on("pactl --format=json list sink-inputs", 0, INPUTS);
    t.runner.on("pactl --format=json list sources", 0, SOURCES);
    t.runner.on("pactl --format=json list source-outputs", 0, RECORDERS);
    t.runner.on("pactl --format=json info", 0, r#"{"default_source_name":"alsa_input.mic"}"#);
    t.runner.on("pw-dump", 0, "[]");
}

fn poll(t: &Test) -> Value {
    t.call("home.poll", dict! {"general" => dict! {"external_output_device" => "TV"}, "physical_out" => ""}).unwrap()
}

/// The commands that change something.
fn changes(t: &Test) -> Vec<String> {
    let reads = |c: &String| c.contains("format=json") || c.starts_with("pw-dump");
    t.runner.commands().into_iter().filter(|c| !reads(c)).collect()
}

#[test]
fn poll_without_sound() {
    let t = testing::ctx();
    let r = poll(&t);
    assert_eq!((r.get("pulse"), r.get("connected")), (&false.into(), &false.into()));
    assert!(r.get("error").as_str().is_some());
    assert_eq!(r.get("presets").get("game"), &Value::Null);
    t.runner.on("pactl --format=json list sinks", 0, "[]");
    let r = poll(&t);
    assert_eq!((r.get("pulse"), r.get("connected")), (&true.into(), &false.into()));
    assert_eq!(r.as_dict().unwrap().get("error"), None);
}

#[test]
fn poll_cards() {
    let t = testing::ctx();
    sound(&t);
    t.write_config(".eq_mode", "sonar");
    t.write_config(".sonar_favorites_game.json", r#"["Mine", ""]"#);
    let r = poll(&t);
    // Of the two Game sinks the one that plays.
    let volumes = dict! {"game" => 25, "chat" => 100, "media" => 100, "ext" => 100, "mic" => 50};
    assert_eq!(r.get("volumes"), &volumes.into());
    assert_eq!((r.get("ext_name").as_str(), r.get("ext_present")), (Some("The TV"), &true.into()));
    let first = |card: &str| r.get("apps").get(card).as_list().unwrap().first().cloned().unwrap_or_default();
    assert!(first("game").dumps().contains("mpv") && first("ext").dumps().contains("Firefox"));
    assert_eq!(first("chat"), Value::Null);
    assert!(r.get("mic_apps").dumps().contains("Discord"));
    assert_eq!(r.get("presets").get("game"), &dict! {"names" => vec!["Mine"], "active" => "Flat"}.into());
    assert_eq!(r.get("mic_label").as_str(), Some("\0settings_values.micro_source_auto"));
    assert_eq!(changes(&t), Vec::<String>::new());

    // A silenced application stays dismissed.
    let key = |r: &Value| r.get("unassigned").as_list().unwrap().first().map(|u| u.get("key").clone());
    t.runner.on("pactl --format=json list sink-inputs", 0, &INPUTS.replace("\"sink\":4", "\"sink\":5"));
    let app = key(&poll(&t)).unwrap();
    t.call("home.dismiss_app", dict! {"key" => app}).unwrap();
    let r = poll(&t);
    assert_eq!((key(&r), r.get("hidden_count")), (None, &1.into()));
    t.call("home.unhide_all", Value::Null).unwrap();
    assert!(key(&poll(&t)).is_some());
    assert_eq!(t.config("hidden_apps.json"), "[]");
}

#[test]
fn volumes_and_moves() {
    let t = testing::ctx();
    sound(&t);
    let set = |card: &str, value: i64| t.call("home.set_volume", dict! {"card" => card, "value" => value});
    // Before the first poll it is not known which sink that is.
    assert_eq!(set("game", 40), Ok(Value::Null));
    assert_eq!(changes(&t), Vec::<String>::new());
    poll(&t);
    set("chat", 40).unwrap();
    set("mic", 200).unwrap();
    assert!(set("other", 1).is_err());
    assert_eq!(changes(&t), ["pactl set-sink-volume 2 26214", "pactl set-source-volume 9 99957"]);
    assert_eq!(t.config("channel_volumes.json"), r#"{"Arctis_Chat": 40}"#);

    let drop = |target: &str| {
        t.call("home.move_stream", dict! {"si" => 70, "app" => "mpv", "pid" => 42, "target" => target}).unwrap()
    };
    drop("Arctis_Chat");
    drop("@ext");
    drop("nowhere");
    assert_eq!(changes(&t), ["pactl move-sink-input 70 2", "pactl move-sink-input 70 4"]);
    assert_eq!(t.config("routing_overrides.json"), r#"{"mpv": "alsa_output.tv"}"#);
}

#[test]
fn mutes() {
    let t = testing::ctx();
    sound(&t);
    let mute = |card: &str, muted: bool| t.call("home.set_mute", dict! {"card" => card, "muted" => muted});
    // Before the first poll it is not known which sink that is.
    assert_eq!(mute("chat", true), Ok(Value::Null));
    assert_eq!(changes(&t), Vec::<String>::new());
    let all = |on: &[&str]| -> Value {
        let cards = ["game", "chat", "media", "ext"];
        Value::Dict(cards.iter().map(|c| (c.to_string(), on.contains(c).into())).collect())
    };
    // There is no Aux, and no headset for Master.
    assert_eq!(poll(&t).get("muted"), &all(&[]));
    // The Game sink that plays is the muted one of the two.
    let muted = SINKS.replace(r#""index":11,"#, r#""index":11,"mute":true,"#);
    let muted = muted.replace(r#""index":4,"#, r#""index":4,"mute":true,"#);
    t.runner.on("pactl --format=json list sinks", 0, &muted);
    assert_eq!(poll(&t).get("muted"), &all(&["game", "ext"]));

    changes(&t);
    mute("game", false).unwrap();
    mute("ext", true).unwrap();
    assert!(mute("mic", true).is_err());
    assert_eq!(
        changes(&t),
        ["pactl set-sink-mute 1 0", "pactl set-sink-mute 11 0", "pactl set-sink-mute 4 1"]
    );
}

#[test]
fn settings_and_mix() {
    let t = testing::ctx();
    let toggle = |ch: &str, on: bool| {
        t.call("home.chatmix_toggle", dict! {"channel" => ch, "enabled" => on}).unwrap().dumps()
    };
    let before = toggle("aux", true);
    assert!(before.contains("aux"));
    for ch in ["game", "media", "aux"] {
        toggle(ch, false);
    }
    // Never none.
    assert_eq!(toggle("game", false), r#"["game"]"#);
    let set = |name: &str| t.call("home.set_setting", dict! {"name" => name, "value" => true, "notify" => false});
    assert_eq!(set("aux_enabled"), Ok(Value::Null));
    assert!(t.ctx.general().get_bool("aux_enabled"));
    assert!(set("theme").is_err());
    let visible = |on: bool| t.call("home.set_channel_visible", dict! {"channel" => "chat", "visible" => on});
    assert_eq!(visible(false).unwrap().dumps(), r#"["chat"]"#);
    assert_eq!(visible(true).unwrap().dumps(), "[]");

    t.call("home.stream_set", dict! {"channel" => "game", "volume" => 30, "muted" => true}).unwrap();
    let state = t.call("home.stream_state", Value::Null).unwrap();
    assert_eq!(state.get("game"), &dict! {"volume" => 30, "muted" => true}.into());
}

#[test]
fn picking_the_microphone() {
    let t = testing::ctx();
    sound(&t);
    let pick = || t.call("home.mic_pick", dict! {"id" => "alsa_input.mic"}).unwrap();
    assert_eq!(pick(), dict! {"ok" => false}.into());
    lock(&t.daemon.answers).insert("Settings.SetSetting".into(), Ok(false.into()));
    assert_eq!(pick(), dict! {"ok" => false}.into());
    lock(&t.daemon.answers).insert("Settings.SetSetting".into(), Ok(true.into()));
    assert_eq!(pick(), dict! {"ok" => true}.into());
    let call = lock(&t.daemon.calls).last().cloned().unwrap();
    assert_eq!(call.1, ["micro_input_source".into(), Value::from("\"alsa_input.mic\"")]);
    // Shown at once, although the settings do not have it yet.
    let options = t.call("home.mic_options", Value::Null).unwrap();
    assert_eq!(options.get("current").as_str(), Some("alsa_input.mic"));
    assert_eq!(options.get("options").as_list().unwrap().len(), 3);
}

#[test]
fn picking_an_output() {
    let t = testing::ctx();
    sound(&t);
    lock(&t.daemon.answers).insert("Settings.SetSetting".into(), Ok(true.into()));
    let pick = |channel: &str, id: &str| {
        let r = t.call("home.output_pick", dict! {"channel" => channel, "id" => id}).unwrap();
        r.get("ok").truthy()
    };
    assert!(!pick("output", "alsa_output.gone") && !pick("game", "alsa_output.gone") && !pick("x", ""));
    assert!(lock(&t.daemon.calls).is_empty());
    // Without the Sonar chain there is nothing to move yet.
    assert!(pick("output", "alsa_output.dac"));
    assert_eq!(lock(&t.daemon.calls)[0].1[1], "\"DAC\"".into());
    assert_eq!(t.config("output_preference.json"), "{\n  \"order\": [\n    \"alsa_output.dac\"\n  ]\n}");
    let options = t.call("home.output_options", dict! {"channel" => "output"}).unwrap();
    assert_eq!(options.get("current").as_str(), Some("alsa_output.dac"));
    // The daemon has to link the others.
    assert!(!pick("game", "alsa_output.tv"));
    lock(&t.daemon.answers).insert("Config.ApplyChannelOutputs".into(), Ok(true.into()));
    assert!(pick("game", "alsa_output.tv") && pick("chat", "alsa_output.tv") && pick("game", ""));
    assert_eq!(t.config("channel_output_devices.json"), r#"{"chat": "alsa_output.tv"}"#);
    assert!(t.call("home.output_options", dict! {"channel" => "x"}).is_err());
}

#[test]
fn daemon_views() {
    let t = testing::ctx();
    assert_eq!(t.call("home.health", Value::Null), Ok(Value::Null));
    let r = t.call("home.repair", Value::Null).unwrap();
    assert_eq!(r.get("error").as_str(), Some("unavailable"));
    lock(&t.daemon.answers).insert("Status.RepairAudio".into(), Ok(r#"{"ok": true, "steps": []}"#.into()));
    assert_eq!(t.call("home.repair", Value::Null).unwrap().get("ok"), &true.into());
    lock(&t.daemon.answers).insert("Status.GetHealth".into(), Ok(r#"{"ok": true}"#.into()));
    assert_eq!(t.call("home.health", Value::Null).unwrap().get("raw").get("ok"), &true.into());
}

const PAD: &str = r#",
 {"index":6,"name":"ds5_dongle_sink","description":"DualSense","volume":{"aux0":{"value":65536},"aux1":{"value":65536},
  "aux2":{"value":45875},"aux3":{"value":45875}},"properties":{"device.vendor.id":"0x054c","device.product.id":"0x0ce6"}}]"#;

#[test]
fn the_controller() {
    let t = testing::ctx();
    sound(&t);
    assert_eq!((poll(&t).get("gamepad"), poll(&t).get("gamepad_present")), (&Value::Null, &false.into()));
    let sinks = |pad: &str| format!("{}{pad}", SINKS.strip_suffix(']').unwrap());
    let plug = |json: &str| t.runner.on("pactl --format=json list sinks", 0, json);
    plug(&sinks(PAD));
    let playing = INPUTS.replace("\"sink\":4", "\"sink\":6");
    t.runner.on("pactl --format=json list sink-inputs", 0, &playing);
    let r = poll(&t);
    let part = |name: &str, volume: i64, muted: bool| dict! {"part" => name, "volume" => volume, "muted" => muted};
    let parts = |r: &Value| r.get("gamepad").get("parts").clone();
    assert_eq!(parts(&r), vec![part("speaker", 100, false), part("haptics", 70, false)].into());
    assert!(r.get("gamepad").get("apps").dumps().contains("Firefox"));
    assert_eq!(r.get("unassigned"), &Value::List(vec![]));
    changes(&t);

    // One slider leaves the other pair.
    let set = |args: Dict| t.call("home.gamepad_set", args);
    set(dict! {"part" => "speaker", "volume" => 50}).unwrap();
    set(dict! {"part" => "speaker", "volume" => 50, "muted" => true}).unwrap();
    assert!(set(dict! {"part" => "all", "volume" => 50}).is_err());
    assert_eq!(changes(&t), [
        "pactl set-sink-volume 6 32768 32768 45875 45875", "pactl set-sink-volume 6 0 0 45875 45875"
    ]);
    assert_eq!(t.config("gamepad_volumes.json"), r#"{"speaker": {"volume": 50, "muted": true}}"#);
    let silent = sinks(PAD).replace(r#""aux0":{"value":65536},"aux1":{"value":65536}"#, r#""aux0":{"value":0},"aux1":{"value":0}"#);
    plug(&silent);
    assert_eq!(parts(&poll(&t)), vec![part("speaker", 50, true), part("haptics", 70, false)].into());

    // The desktop muted the whole controller; only the speaker is wanted.
    plug(&silent.replace(r#""index":6,"#, r#""index":6,"mute":true,"#));
    assert_eq!(parts(&poll(&t)), vec![part("speaker", 50, true), part("haptics", 70, true)].into());
    changes(&t);
    set(dict! {"part" => "speaker", "muted" => false}).unwrap();
    assert_eq!(changes(&t), ["pactl set-sink-volume 6 32768 32768 0 0", "pactl set-sink-mute 6 0"]);

    // Two channels, one slider.
    plug(&sinks(PAD).replace(r#","aux1":{"value":65536},
  "aux2":{"value":45875},"aux3":{"value":45875}"#, ""));
    assert_eq!(parts(&poll(&t)), vec![part("all", 100, false)].into());

    // Hidden, its applications are listed again.
    t.call("home.set_channel_visible", dict! {"channel" => "gamepad", "visible" => false}).unwrap();
    let r = poll(&t);
    assert_eq!((r.get("gamepad"), r.get("gamepad_present")), (&Value::Null, &true.into()));
    assert!(r.get("unassigned").dumps().contains("Firefox"));

    // It does not need a headset.
    t.call("home.set_channel_visible", dict! {"channel" => "gamepad", "visible" => true}).unwrap();
    plug(&PAD.replacen(',', "[", 1));
    let r = poll(&t);
    assert_eq!((r.get("connected"), parts(&r).as_list().unwrap().len()), (&false.into(), 2));
}
