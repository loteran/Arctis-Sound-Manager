use asm_base::Value;
use asm_devstate::*;

#[test]
fn parity_with_python() {
    let p = concat!(env!("CARGO_MANIFEST_DIR"), "/../../../go/internal/devstate/testdata/parity.json");
    let ops = Value::loads(&std::fs::read_to_string(p).unwrap()).unwrap();
    let ops = ops.as_list().unwrap();
    assert!(!ops.is_empty());
    let s = State::new();
    for op in ops {
        if op.get("op").as_str() == Some("clear") {
            s.clear();
        } else {
            let a: Vec<&str> = op.get("args").as_list().unwrap().iter().map(|v| v.as_str().unwrap()).collect();
            s.set_current_device(a[0], a[1], a[2], a[3], a[4], a[5]);
        }
        let mut got = vec![Value::Bool(s.is_device_set())];
        got.extend(
            [s.physical_out_game(), s.physical_out_chat(), s.physical_out(), s.physical_in(), s.spatial_engine(),
                s.device_name(), s.channel_label()]
            .map(Value::from),
        );
        assert_eq!(&Value::List(got), op.get("state"), "{}", op.dumps());
    }
}

#[test]
fn starts_cleared() {
    assert!(!is_device_set() && DEFAULT.spatial_engine() == "hesuvi");
}
