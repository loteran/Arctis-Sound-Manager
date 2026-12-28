//! The Python ChatMix OSD (Qt offscreen) against ours: bar positions, the
//! wheel, the styles, and the pixels. The labels come from another text
//! stack, hence a tolerance.

use super::style::Palette;
use super::style::{Levels, Mix, volume_to_mix};
use super::*;
use crate::testutil::{Pixels, python};
use asm_base::{Dict, Value, dict};
use std::io::Write;
use std::process::Stdio;

fn steelseries() -> Palette {
    [
        ("BG_CARD", "#1C2026"), ("BG_BUTTON", "#2D363E"), ("TEXT_PRIMARY", "#C8C8C8"),
        ("TEXT_SECONDARY", "#8D96AA"), ("BORDER", "#2A3038"), ("COLOR_GAME", "#04C5A8"),
        ("COLOR_CHAT", "#2791CE"), ("COLOR_AUX", "#FB4A00"), ("COLOR_AUX2", "#E4B53C"),
        ("COLOR_MASTER", "#9E9E9E"),
    ]
    .map(|(k, v)| (k.to_string(), v.to_string()))
    .into()
}

fn english(key: &str) -> String {
    match key {
        "dac_wheel" => "DAC wheel".into(),
        k => k[..1].to_uppercase() + &k[1..],
    }
}

/// The middle of the bright fader cap on the bar's row.
fn cap_x(p: &Pixels) -> i64 {
    let bright: Vec<usize> =
        (0..p.w).filter(|&x| p.at(x, 24)[1..].iter().all(|c| *c > 200)).collect();
    (bright.first().unwrap() + bright.last().unwrap()) as i64 / 2
}

#[test]
fn matches_python() {
    let Some(py) = python("PySide6.QtWidgets, pulsectl") else { return };
    type Case = (&'static [(&'static str, i64)], &'static [&'static str]);
    let positions: [Case; 11] = [
        (&[("game", 100), ("chat", 100)], &["game"]),
        (&[("game", 100), ("chat", 31)], &["game"]),
        (&[("game", 45), ("chat", 100)], &["game"]),
        (&[("game", 100), ("media", 50), ("chat", 100)], &["game", "media"]),
        (&[("game", 99), ("media", 100), ("chat", 100)], &["game", "media"]),
        (&[("game", 100)], &["game"]),
        (&[("chat", 50)], &["game"]),
        (&[("game", 1), ("chat", 100)], &["game", "aux"]),
        (&[("game", 100), ("chat", 1)], &["game"]),
        (&[("game", 100), ("chat", 3)], &["game"]),
        (&[("game", 97), ("chat", 100)], &["game"]),
    ];
    let volumes = [0.0, 0.1, 0.5, 0.7937, 0.9, 1.0, 1.2, -0.1];
    let wheels = [
        r#"{"gamedac": {"station_volume": {"type": "percentage", "value": 42}}}"#,
        r#"{"gamedac": {"station_volume": {"type": "percentage", "value": 42.0}}}"#,
        r#"{"gamedac": {"station_volume": {"type": "level", "value": 42}}}"#,
        "{}",
        "not json",
        "[]",
    ];
    let renders: [(&str, i64, &[&str]); 5] = [
        ("chatmix", 30, &["game", "media"]),
        ("chatmix", 50, &["game"]),
        ("chatmix", 100, &["aux", "game", "media"]),
        ("master", 70, &[]),
        ("master", 0, &[]),
    ];
    let strings = |l: &[&str]| l.iter().map(|s| s.to_string()).collect::<Vec<_>>();
    let cases = dict! {
        "positions" => positions
            .iter()
            .map(|(levels, ch)| {
                let levels: Dict = levels.iter().map(|(k, v)| (k.to_string(), (*v).into())).collect();
                Value::List(vec![levels.into(), strings(ch).into()])
            })
            .collect::<Vec<_>>(),
        "volumes" => volumes.to_vec(),
        "wheels" => wheels.to_vec(),
        "renders" => renders
            .iter()
            .map(|(kind, v, ch)| Value::List(vec![(*kind).into(), (*v).into(), strings(ch).into()]))
            .collect::<Vec<_>>(),
    };

    let dir = tempfile::tempdir().unwrap();
    let mut child = py
        .script("internal/gui/osd/testdata/osd_dump.py", dir.path())
        .arg(dir.path())
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .spawn()
        .unwrap();
    child.stdin.take().unwrap().write_all(Value::Dict(cases).dumps().as_bytes()).unwrap();
    let out = child.wait_with_output().unwrap();
    assert!(out.status.success());
    let want = Value::loads(&String::from_utf8(out.stdout).unwrap()).unwrap();

    let got: Vec<_> = positions
        .iter()
        .map(|(l, ch)| Mix::of(&Levels::from_iter(l.iter().copied()), &strings(ch)).map(|m| m.bar_position()))
        .collect();
    assert_eq!(Value::from(got), *want.get("positions"));
    assert_eq!(Value::from(volumes.map(volume_to_mix).to_vec()), *want.get("volumes"));
    let got = wheels.map(|w| dac_wheel_level(&Value::loads(w).unwrap_or_default()));
    assert_eq!(Value::from(got.to_vec()), *want.get("wheels"));

    for (i, (kind, value, ch)) in renders.iter().enumerate() {
        let style = match *kind {
            "chatmix" => Style::chatmix(&strings(ch), &steelseries(), english),
            _ => Style::master(*value, &steelseries(), english),
        };
        assert_eq!(Value::Dict(style.to_dict()), want.get("styles").as_list().unwrap()[i]);
        let ours = Pixels::of(render(&style, *value, "Sans Serif"));
        let theirs = Pixels::png(&dir.path().join(format!("osd_{i}.png")));
        let (diff, cap) = (ours.mean_diff(&theirs), (cap_x(&ours), cap_x(&theirs)));
        assert!(diff <= 6.0, "render {i}: mean difference {diff:.2}");
        assert!((cap.0 - cap.1).abs() <= 4, "render {i}: cap at {} not {}", cap.0, cap.1);
    }
}
