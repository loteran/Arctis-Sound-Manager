use asm_base::{Dict, Value, dict};
use asm_hweq::*;

fn bytes(v: &Value) -> Vec<u8> {
    v.as_list().unwrap().iter().map(|b| b.as_i64().unwrap() as u8).collect()
}

fn frames(v: &Value) -> Vec<Vec<u8>> {
    v.as_list().unwrap().iter().map(bytes).collect()
}

#[test]
fn parity_with_python() {
    let p = concat!(env!("CARGO_MANIFEST_DIR"), "/../../../go/internal/hweq/testdata/parity.json");
    let data = Value::loads(&std::fs::read_to_string(p).unwrap()).unwrap();
    let cases = data.get("cases").as_list().unwrap();
    assert!(!cases.is_empty());
    for c in cases {
        let gains: Vec<f64> = c.get("gains").as_list().unwrap().iter().map(|g| g.as_f64().unwrap()).collect();
        let bands = layout(c.get("layout").as_str().unwrap(), &gains.try_into().unwrap()).unwrap();
        let opts = c.get("opts").as_dict().unwrap();
        assert_eq!(encoder("parametric").unwrap()(&bands, opts).unwrap(), frames(c.get("frames")));
        assert_eq!(encoder("elite_parametric").unwrap()(&bands, &Dict::new()).unwrap(), frames(c.get("elite")));
        let gain = GainEncoding::parse(c.get("encoding").as_str().unwrap()).unwrap();
        let decoded = decode_preset_data(&bytes(c.get("raw")), 2, gain).unwrap();
        let want = c.get("decoded").as_list().unwrap();
        assert_eq!(want.len(), decoded.len());
        for (d, w) in decoded.iter().zip(want) {
            assert_eq!(Some(i64::from(d.frequency)), w.get("frequency").as_i64());
            assert_eq!(Some(i64::from(d.filter_type)), w.get("filter_type").as_i64());
            assert!((d.gain_db - w.get("gain_db").as_f64().unwrap()).abs() < 1e-9);
            assert!((d.q - w.get("q").as_f64().unwrap()).abs() < 1e-9);
        }
    }
    let ten = data.get("ten_band").as_list().unwrap();
    assert!(!ten.is_empty());
    for t in ten {
        let slot = t.get("slot").as_i64().unwrap() as u8;
        let p = onboard_presets(t.get("kind").as_str().unwrap()).iter().find(|p| p.slot == slot).unwrap();
        assert_eq!(encode_ten_band(0x1D, p, 1), bytes(t.get("frame")));
    }
}

#[test]
fn refuses_what_it_does_not_know() {
    let bands = layout("graphic", &[0.0; 10]).unwrap();
    assert!(layout("x", &[0.0; 10]).is_none() && encoder("x").is_none() && onboard_presets("x").is_empty());
    assert!(encoder("parametric").unwrap()(&bands, &dict! {"gain_encoding" => "x"}).is_err());
    assert!(encoder("elite_parametric").unwrap()(&bands, &dict! {"band_command" => 1}).is_err());
}

#[test]
fn extreme_gains_stay_in_range() {
    for g in [f64::NAN, f64::INFINITY, -1e300] {
        let bands = layout("shelving", &[g; 10]).unwrap();
        for e in ["decibel_signed", "offset_binary"] {
            encoder("parametric").unwrap()(&bands, &dict! {"gain_encoding" => e}).unwrap();
        }
    }
}

#[test]
fn replies_of_any_length() {
    let mut full = vec![0x01, 0x1A, 4];
    full.extend(b"CUST\0\0Custom");
    full.resize(3 + 6 + 61 + 60, 0);
    let (slot, name, _) = decode_elite_settings(&full).unwrap();
    assert_eq!((slot, name.as_str()), (4, "Custom"));
    assert!(decode_elite_settings(&full[1..]).is_ok());
    for n in 0..full.len() {
        assert!(decode_elite_settings(&full[..n]).is_err());
        let _ = decode_preset_data(&full[..n], 1, GainEncoding::OffsetBinary);
        assert_eq!(decode_preset_name(&full[..n]).is_ok(), n >= 64);
    }
    assert!(decode_preset_data(&full, usize::MAX, GainEncoding::DecibelSigned).is_err());
    let mut named = vec![0xa6, 0, 1, 0xff];
    named.resize(64, 0);
    assert_eq!(decode_preset_name(&named).unwrap(), ("\u{fffd}".to_string(), 1));
}
