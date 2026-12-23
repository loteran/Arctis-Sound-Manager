use asm_base::{Dict, Value};
use asm_profile::*;
use std::collections::HashMap;
use std::path::PathBuf;

fn repo(p: &str) -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../..").join(p)
}

fn bundled() -> Vec<std::sync::Arc<Profile>> {
    let (profiles, errors) = load_all(&[repo("src/arctis_sound_manager/devices")]);
    assert!(errors.is_empty(), "{errors:?}");
    profiles
}

fn named(file: &str) -> std::sync::Arc<Profile> {
    bundled().into_iter().find(|p| p.file.ends_with(file)).unwrap()
}

/// `yaml` as the body of a minimal profile.
fn profile(yaml: &str) -> Result<Profile, String> {
    let head = "device:\n  name: X\n  vendor_id: 1\n  product_ids: [2]\n  command_padding: {length: 4}\n";
    load_str(&(head.to_string() + yaml))
}

fn sorted(d: &Dict) -> Dict {
    let mut d = d.clone();
    d.sort_keys();
    d
}

#[test]
fn parity_with_python() {
    let text = std::fs::read_to_string(repo("go/internal/profile/testdata/parity.json")).unwrap();
    let cases = Value::loads(&text).unwrap();
    let profiles: HashMap<_, _> =
        bundled().into_iter().map(|p| (p.file.file_name().unwrap().to_owned(), p)).collect();
    let cases = cases.as_list().unwrap();
    for c in cases {
        let file = c.get("file").as_str().unwrap();
        let p = &profiles[std::ffi::OsStr::new(file)];
        let frame: Vec<u8> = c.get("frame").as_list().unwrap().iter().map(|b| b.as_i64().unwrap() as u8).collect();
        let raw = p.status.as_ref().unwrap().status_values(&frame, None).unwrap();
        assert_eq!(raw, sorted(c.get("raw").as_dict().unwrap()), "{file}");
        assert_eq!(p.parse_all(&raw), sorted(c.get("parsed").as_dict().unwrap()), "{file}");
    }
    assert!(cases.len() > 500, "{}", cases.len());
}

#[test]
fn bundled_profiles() {
    let all = bundled();
    assert!(all.len() >= 20);
    for p in &all {
        for s in &p.settings {
            assert!(s.default.as_i64().is_none_or(|v| s.accepts(v)), "{}: {}", p.name, s.name);
        }
        if let Some(o) = &p.online {
            let st = p.status.as_ref().unwrap();
            assert!(st.response_mapping.iter().any(|m| m.fields.iter().any(|(k, _)| *k == o.variable)));
        }
    }
    let p = match_device(&all, 0x1038, 0x12aa).unwrap();
    assert!(p.audio_only && p.name == "SteelSeries Arctis 5" && p.padding.length == 64);
    assert!(match_device(&all, 0x1038, 0xffff).is_none());
}

/// Bytes of any content and length give an answer, never a panic.
#[test]
fn random_and_truncated_reports() {
    let mut seed = 7u64;
    let mut rnd = |n: usize| {
        seed = seed.wrapping_mul(6364136223846793005).wrapping_add(1442695040888963407);
        (seed >> 33) as usize % n
    };
    for p in bundled() {
        let mut prefixes: Vec<Vec<u8>> = p.settings_readback.iter().map(|r| r.prefix.clone()).collect();
        let mut requests = vec![None];
        if let Some(s) = &p.status {
            prefixes.extend(s.response_mapping.iter().map(|m| m.prefix.clone()));
            requests.extend(s.response_mapping.iter().map(|m| m.reply_to));
        }
        prefixes.push(vec![]);
        for i in 0..2000 {
            let mut frame = prefixes[i % prefixes.len()].clone();
            frame.resize_with(frame.len() + 64, || rnd(256) as u8);
            frame.truncate(rnd(frame.len() + 1));
            for answers in &requests {
                if let Some(raw) = p.status.as_ref().and_then(|s| s.status_values(&frame, *answers)) {
                    for (k, v) in p.parse_all(&raw) {
                        let pct = matches!(p.status_type(&k), "percentage" | "signed_percentage");
                        assert!(!pct || v.as_i64().is_none_or(|n| (0..=100).contains(&n)), "{k}: {v:?}");
                    }
                }
            }
            for rb in &p.settings_readback {
                assert!(rb.values(&frame).iter().all(|(_, v)| (0..256).contains(v)));
            }
        }
    }
}

/// The Arctis Pro Wireless answers without an opcode: the battery's reply
/// must not be read as the power status or the spare battery.
#[test]
fn untagged_replies_only_answer_their_request() {
    let p = named("arctis_pro_wireless.yaml");
    let s = p.status.as_ref().unwrap();
    let names = |frame: &[u8], answers| {
        s.status_values(frame, answers).unwrap_or_default().keys().cloned().collect::<Vec<_>>()
    };
    assert_eq!(names(&[4, 2, 0], Some(0x40aa)), ["headset_battery_charge"]);
    assert_eq!(names(&[4, 2, 0], Some(0x42aa)), ["charge_slot_battery"]);
    assert_eq!(names(&[4, 2, 0], Some(0x41aa)), ["headset_power_status"]);
    assert!(names(&[3, 2, 0], Some(0x41aa)).is_empty() && names(&[4, 2, 0], None).is_empty());
}

#[test]
fn earbuds() {
    let p = named("gamebuds.yaml");
    let mut frame = [0u8; 64];
    frame[..7].copy_from_slice(&[0xb0, 0, 0, 3, 1, 80, 60]);
    let raw = p.status.as_ref().unwrap().status_values(&frame, None).unwrap();
    assert_eq!(raw["left_bud_battery"], Value::Int(80));
    assert_eq!(raw["right_bud_battery"], Value::from("offline"));
    assert_eq!(raw["headset_battery_charge"], Value::Int(80));
}

#[test]
fn settings_keep_the_profile_order() {
    let p = profile(
        "  settings:\n    b:\n      z: {type: select, default: 1, values_mapping: {0x02: two, 0x01: one}, \
         update_sequence: [0x3a, value], hidden: true}\n      odd: {type: knob}\n    a:\n      \
         y: {type: slider, min: 1, max: 5, default: 0x02}\n",
    )
    .unwrap();
    assert_eq!(p.settings.iter().map(|s| s.name.as_str()).collect::<Vec<_>>(), ["z", "y"]);
    let z = p.setting("z").unwrap();
    assert_eq!(
        Value::Dict(z.config()).dumps(),
        r#"{"type": "select", "default_value": 1, "section": "b", "values_mapping": {"2": "two", "1": "one"}, "hidden": true}"#
    );
    assert_eq!(z.update_sequence, [Token::Byte(0x3a), Token::Symbol("value".into())]);
    assert!(z.accepts(2) && !z.accepts(3) && z.hidden());
    let y = p.setting("y").unwrap();
    assert!(y.accepts(1) && !y.accepts(0) && !y.accepts(6) && !y.hidden());
    assert_eq!((p.default_int("y"), p.default_int("nope")), (2, 0));
}

#[test]
fn readback_values() {
    let p = profile(
        "  settings_readback:\n    - {request: [6, 0x20], starts_with: 0x0620, skip_if_all_zero: [2, 3], \
         mapping: {b: 3, a: [2, 3], far: 9}}\n    - {request: 0x0620, reply: feature, report_id: 1, size: 8}\n",
    )
    .unwrap();
    let rb = &p.settings_readback[0];
    assert_eq!((&rb.request[..], &rb.prefix[..]), (&[6, 0x20][..], &[6, 0x20][..]));
    assert!(rb.matches(&[6, 0x20, 1]) && !rb.matches(&[6]));
    assert_eq!(rb.values(&[6, 0x20, 1, 7]), [("a", 7), ("b", 7)]);
    assert_eq!(rb.values(&[6, 0x20, 0, 7]), [("a", 0), ("b", 7)]);
    assert!(rb.values(&[6, 0x20, 0, 0]).is_empty());
    assert_eq!(p.settings_readback[1].feature, Some((1, 8)));
}

#[test]
fn defaults() {
    let p = profile("  listen_interface_indexes: [4]\n  hardware_eq: {format: parametric, range_db: 12}\n").unwrap();
    assert_eq!((p.command_interface, p.dial_interface_index, p.status_poll_interval), (-1, 4, 2.0));
    assert_eq!((p.hardware_eq_range_db(), p.has_hardware_eq(), p.spatial_engine.as_str()), (12, true, "hesuvi"));
    let p = profile("  status: {request: 1, poll_interval_s: 0.1}\n").unwrap();
    assert_eq!((p.status_poll_interval, p.hardware_eq_range_db(), p.has_hardware_eq()), (0.5, 10, false));
    assert_eq!(profile("  status: {request: 1, poll_interval_s: 0}\n").unwrap().status_poll_interval, 0.0);
}

#[test]
fn rejects_what_cannot_work() {
    for (yaml, why) in [
        ("x: 1", "missing 'device'"),
        ("device: {vendor_id: 1}", "device.name"),
        ("device: {name: X}", "vendor_id"),
        ("device: {name: X, vendor_id: 1}", "product_ids"),
        ("device: {name: X, generic: true}", "command_padding"),
        ("device: [", ""),
    ] {
        let e = load_str(yaml).unwrap_err();
        assert!(e.contains(why), "{yaml}: {e}");
    }
    for (yaml, why) in [
        ("  device_init: [[1, true]]\n", "device_init: invalid frame entry True"),
        ("  settings_readback: [{reply: x}]\n", "not 'x'"),
        ("  settings_readback: [{reply: feature}]\n", "needs report_id"),
        ("  settings_readback: [{skip_if_all_zero: [1]}]\n", "[first, last]"),
        ("  status: {response_mapping: [{a: {avg: [1]}}]}\n", "combinator: 'avg'"),
    ] {
        let e = profile(yaml).unwrap_err();
        assert!(e.contains(why), "{yaml}: {e}");
    }
}

#[test]
fn a_bad_file_does_not_cost_the_others() {
    let dir = tempfile::tempdir().unwrap();
    std::fs::write(dir.path().join("a.yaml"), "device: [").unwrap();
    std::fs::write(dir.path().join("b.yaml"), "device: {name: B, generic: true, command_padding: {}}").unwrap();
    std::fs::write(dir.path().join("c.yml"), "").unwrap();
    let (p, e) = load_all(&[dir.path().join("none"), dir.path().into()]);
    assert_eq!((p.len(), e.len()), (1, 1));
    assert!(e[0].contains("a.yaml: "));
}

#[test]
fn values_on_the_wire() {
    assert_eq!(hex_bytes(0), [0]);
    assert_eq!(hex_bytes(0x20), [0x20]);
    assert_eq!(hex_bytes(0x0620), [6, 0x20]);
    assert_eq!(hex_bytes(-1), [0xff]);
}
