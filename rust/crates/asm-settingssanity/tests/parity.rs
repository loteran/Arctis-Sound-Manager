use asm_base::Value;
use asm_general::same_model_unit;
use asm_settingssanity::*;

fn strings(v: &Value) -> Vec<String> {
    v.as_list().unwrap().iter().map(|s| s.as_str().unwrap().to_string()).collect()
}

#[test]
fn parity_with_python() {
    let p = concat!(env!("CARGO_MANIFEST_DIR"), "/../../../go/internal/settingssanity/testdata/parity.json");
    let cases = Value::loads(&std::fs::read_to_string(p).unwrap()).unwrap();
    let cases = cases.as_list().unwrap();
    assert!(cases.len() >= 1000);
    let (mut total, mut moved) = (0, 0);
    for c in cases {
        let get = |k: &str| c.get("values").get(k).clone();
        let ids = strings(c.get("ids"));
        let mut got = check(get, &strings(c.get("headset")));
        // The recording looked for the preferred headset after the outputs.
        let at = got.iter().take_while(|f| f.action == Action::Cleared).count();
        got.splice(at..at, live_findings(get, &ids, |_| true));
        let mut want = c.get("findings").as_list().unwrap().to_vec();
        // The same headset on another USB port is no finding any more.
        let preferred = get("preferred_device");
        if same_model_unit(preferred.as_str().unwrap_or(""), &ids).is_some() {
            let before = want.len();
            want.retain(|f| f.get("key").as_str() != Some("preferred_device"));
            moved += before - want.len();
        }
        // There is no choice any more: always hidraw.
        let old = |f: &Value| f.get("key").as_str() == Some("usb_transport");
        let transport = c.get("values").get("usb_transport") != c.get("after").get("usb_transport");
        want.retain(|f| !old(f));
        assert_eq!(got.len(), want.len(), "{got:?}");
        for (g, w) in got.iter().zip(&want) {
            let action = match g.action {
                Action::Cleared => "cleared",
                Action::Reset => "reset",
                Action::Kept => "kept",
            };
            let brief = [g.key, g.problem, action, g.message.as_str()];
            assert_eq!(brief.map(Some), ["key", "problem", "action", "message"].map(|k| w.get(k).as_str()));
            assert_eq!(&g.new_value, w.get("new_value"));
        }
        let mut after = c.get("values").as_dict().unwrap().clone();
        got.retain(|f| f.action != Action::Kept);
        let changed = apply(get, &got, |k, v| {
            after.insert(k.into(), v.clone());
        });
        assert_eq!(Some(changed || transport), c.get("changed").as_bool());
        let mut wanted = c.get("after").as_dict().unwrap().clone();
        after.shift_remove("usb_transport");
        wanted.shift_remove("usb_transport");
        assert_eq!(after, wanted);
        total += want.len();
    }
    assert!(total > 1000 && moved < 100, "{total} {moved}");
}

#[test]
fn a_headset_on_another_port_is_not_missing() {
    let one = ["1038:2202@1-4", "1038:12e0@1-2"].map(String::from);
    let get = |k: &str| if k == "preferred_device" { "1038:2202@3-1".into() } else { Value::Null };
    assert!(live_findings(get, &one, |_| true).is_empty());
    assert_eq!(live_findings(get, &[], |_| true)[0].key, "preferred_device");
}

#[test]
fn a_disconnect_device_that_is_away_is_pointed_out() {
    let found = |on: bool, noted_for: &'static str, there: &str| {
        let get = |k: &str| match k {
            "redirect_audio_on_disconnect" => on.into(),
            "redirect_audio_on_disconnect_device" => "HDMI 0".into(),
            "redirect_audio_on_disconnect_node" => "alsa_output.hdmi".into(),
            "redirect_audio_on_disconnect_node_for" => noted_for.into(),
            _ => Value::Null,
        };
        let f = live_findings(get, &[], |o| o == there);
        assert!(f.iter().all(|f| f.action == Action::Kept && f.problem == "matches no output"));
        f.len()
    };
    assert_eq!(found(true, "HDMI 0", "other"), 1);
    assert_eq!(found(true, "HDMI 0", "HDMI 0"), 0);
    assert_eq!(found(true, "HDMI 0", "alsa_output.hdmi"), 0);
    assert_eq!(found(true, "HDMI 1", "alsa_output.hdmi"), 1);
    assert_eq!(found(false, "HDMI 0", "other"), 0);
}
