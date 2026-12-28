use super::*;
use crate::testing::{self, Test};

fn entry(devices: &[&str], key: &str) -> Value {
    let devices: Vec<String> = devices.iter().map(|d| d.to_string()).collect();
    dict! {"devices" => devices, "key" => key}.into()
}

fn save(t: &Test, config: Dict) -> Value {
    t.call("shortcuts.save", dict! {"config" => config}).unwrap()
}

#[test]
fn the_lists_are_stored() {
    let t = testing::ctx();
    let e = t.ctx.cycle_configured("game").unwrap_err();
    assert!(e.contains("choose devices for game"), "{e}");
    let two = entry(&["", "tv"], "F9");
    assert_eq!(save(&t, dict! {"game" => two.clone(), "chat" => entry(&["", "tv"], "")}).get("ok"), &true.into());
    let got = t.call("shortcuts.get", Value::Null).unwrap();
    assert_eq!(got.get("config").get("game"), &two);
    assert_eq!((got.get("hyprland"), got.get("configurable")), (&false.into(), &false.into()));
    assert!(t.config("device_shortcuts.json").starts_with("{\n  \"game\": {\n    \"devices\": [\n"));
    // A damaged entry takes no other with it.
    let text = r#"{"game": {"devices": ["", "tv"]}, "chat": {"devices": ["tv"]}, "x": {"devices": ["a", "b"]},
        "output": {"devices": ["", "tv"]}, "aux": {"devices": ["a", "a"]}, "micro": 3}"#;
    t.write_config("device_shortcuts.json", text);
    assert_eq!(t.ctx.load_shortcuts().keys().collect::<Vec<_>>(), ["game"]);
}

#[test]
fn what_is_refused() {
    let t = testing::ctx();
    let error = |config: Dict| {
        let r = save(&t, config);
        assert_eq!(r.get("ok"), &false.into());
        (pyfmt(r.get("channel")), pyfmt(r.get("error")))
    };
    let is = |config: Dict, channel: &str, key: &str| assert_eq!(error(config), (channel.into(), text(key)));
    let good = || entry(&["", "tv"], "F9");
    is(dict! {"game" => good(), "chat" => entry(&["tv"], "")}, "chat", "device_cycle_pair");
    is(dict! {"game" => entry(&["", "tv"], "A")}, "game", "device_cycle_invalid");
    let (channel, message) = error(dict! {"game" => good(), "chat" => good()});
    assert_eq!(channel, "chat");
    assert_eq!(message, text("device_cycle_duplicate").replace("{0}", "F9").replace("{1}", &text("game")));
    assert_eq!(t.config("device_shortcuts.json"), "");
}

fn pyfmt(v: &Value) -> String {
    v.as_str().unwrap_or_default().into()
}

#[test]
fn the_dialog_is_asked_for_once() {
    let t = testing::ctx();
    let asked = || t.call("shortcuts.asked", Value::Null).unwrap();
    assert_eq!(asked(), false.into());
    t.ctx.ask_for_shortcuts();
    assert_eq!((asked(), asked()), (true.into(), false.into()));
}
