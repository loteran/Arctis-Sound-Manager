use asm_base::Value;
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
    let mut total = 0;
    for c in cases {
        let get = |k: &str| c.get("values").get(k).clone();
        let got = check(get, &strings(c.get("headset")), &strings(c.get("ids")));
        let want = c.get("findings").as_list().unwrap();
        assert_eq!(got.len(), want.len(), "{got:?}");
        for (g, w) in got.iter().zip(want) {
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
        let changed = apply(get, &got, |k, v| {
            after.insert(k.into(), v.clone());
        });
        assert_eq!(Some(changed), c.get("changed").as_bool());
        assert_eq!(&Value::Dict(after), c.get("after"));
        total += got.len();
    }
    assert!(total > 1000);
}
