//! Against what Go's yaml.v3 wrote and read (tests/yaml_v3.json.gz:
//! random values with their encoding, random plain scalars with their value).

use asm_base::{Value, dict};
use asm_yaml::{dump, load};
use std::io::Read;
use std::path::Path;

fn recorded() -> Value {
    let p = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/yaml_v3.json.gz");
    let mut s = String::new();
    flate2::read::GzDecoder::new(std::fs::File::open(p).unwrap()).read_to_string(&mut s).unwrap();
    Value::loads(&s).unwrap()
}

/// What yaml.v3 itself cannot read back: a leading line break is lost, and a
/// "<<" is left unquoted.
fn lossy(v: &Value) -> bool {
    match v {
        Value::Str(s) => s.starts_with('\n') || s == "<<",
        Value::List(l) => l.iter().any(lossy),
        Value::Dict(d) => d.iter().any(|(k, v)| k.starts_with('\n') || k == "<<" || lossy(v)),
        _ => false,
    }
}

#[test]
fn dumps_the_same_bytes() {
    let r = recorded();
    let mut checked = 0;
    for c in r.get("dumps").as_list().unwrap() {
        let [v, want] = c.as_list().unwrap() else { panic!() };
        let got = dump(v);
        if !lossy(v) {
            assert_eq!(got, want.as_str().unwrap(), "{}", v.dumps());
            checked += 1;
        }
    }
    assert!(checked > 4000, "{checked}");
}

fn sorted(v: &Value) -> Value {
    match v {
        Value::List(l) => Value::List(l.iter().map(sorted).collect()),
        Value::Dict(d) => {
            let mut d: asm_base::Dict = d.iter().map(|(k, v)| (k.clone(), sorted(v))).collect();
            d.sort_keys();
            Value::Dict(d)
        }
        _ => v.clone(),
    }
}

#[test]
fn what_is_dumped_loads_back() {
    for c in recorded().get("dumps").as_list().unwrap() {
        let v = &c.as_list().unwrap()[0];
        let text = dump(v);
        assert_eq!(sorted(&load(&text).unwrap()), sorted(v), "{text}");
    }
}

#[test]
fn plain_scalars_resolve_the_same() {
    let r = recorded();
    let l = r.get("scalars").as_list().unwrap();
    let mut bad = Vec::new();
    for c in l {
        let [s, want] = c.as_list().unwrap() else { panic!() };
        let s = s.as_str().unwrap();
        let got = load(&format!("- {s}"));
        let ok = match (want.as_str(), &got) {
            // Go's parser refuses an empty key.
            (Some("ERROR"), g) => g.is_err() || s.starts_with(':'),
            // Dates stay text.
            (Some("TIME"), Ok(Value::List(g))) => g[0].as_str() == Some(s) && dump(&g[0]).starts_with('"'),
            (Some("ANYMAP"), Ok(Value::List(g))) => g[0].as_dict().is_some(),
            (_, Ok(Value::List(g))) => sorted(&g[0]) == sorted(want),
            _ => false,
        };
        if !ok {
            bad.push(format!("{s:?}: {got:?}, want {}", want.dumps()));
        }
    }
    assert!(bad.is_empty(), "{} of {}\n{}", bad.len(), l.len(), bad[..bad.len().min(20)].join("\n"));
}

#[test]
fn structure() {
    let t = "a: &x {p: 1, q: 2}\nb: *x\nc:\n  <<: *x\n  p: 3\n0x0a: ten\n~: n\ntrue: t\n1.5: f\non: off\ns: !!str 5\nf: !!float 2\n";
    assert_eq!(
        load(t).unwrap().dumps(),
        r#"{"a": {"p": 1, "q": 2}, "b": {"p": 1, "q": 2}, "c": {"p": 3, "q": 2}, "10": "ten", "null": "n", "true": "t", "1.5": "f", "on": "off", "s": "5", "f": 2.0}"#
    );
    assert_eq!(load("").unwrap(), Value::Null);
    assert_eq!(load("# only a comment\n").unwrap(), Value::Null);
    assert_eq!(load("\u{feff}a: 1\n---\nb: 2\n").unwrap(), Value::Dict(dict! {"a" => 1}));
}

#[test]
fn rejects() {
    let bomb = (1..12).fold("a0: &a0 [x, x, x, x, x, x, x, x, x]\n".to_string(), |s, i| {
        let r = vec![format!("*a{}", i - 1); 9].join(", ");
        s + &format!("a{i}: &a{i} [{r}]\n")
    });
    for t in [
        "a: 1\na: 2", "a: [1", "a: b: c", "a: *none", "a: &r [*r]", "!!int x", "? [a]\n: 1", "<<: 5",
        "a: 'x", &"[".repeat(100_000), &bomb,
    ] {
        assert!(load(t).is_err(), "{:?}", &t[..t.len().min(80)]);
    }
}

/// A damaged file is an error or a value, never a panic.
#[test]
fn survives_damage() {
    let dir = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../../src/arctis_sound_manager/devices");
    let text = std::fs::read_to_string(dir.join("gamebuds.yaml")).unwrap();
    let chars: Vec<char> = text.lines().filter(|l| !l.trim_start().starts_with('#')).flat_map(|l| l.chars().chain(['\n'])).collect();
    let mut seed = 1u64;
    let mut rnd = |n: usize| {
        seed = seed.wrapping_mul(6364136223846793005).wrapping_add(1442695040888963407);
        (seed >> 33) as usize % n
    };
    let noise: Vec<char> = "{}[]:,-?&*!|>'\"%@`# \n\t\0é\u{2028}~<".chars().collect();
    for _ in 0..1500 {
        let from = rnd(chars.len());
        let mut c = chars[from..(from + 600).min(chars.len())].to_vec();
        for _ in 0..rnd(6) {
            let at = rnd(c.len());
            c[at] = noise[rnd(noise.len())];
        }
        c.truncate(rnd(c.len() + 1));
        let _ = load(&c.iter().collect::<String>());
    }
}
