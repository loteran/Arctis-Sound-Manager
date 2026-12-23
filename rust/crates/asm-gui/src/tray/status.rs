//! What the icon and the tooltip say about the headset, from the daemon's
//! status: `{category: {variable: {"value", "type"}}}`.

use super::APP_NAME;
use crate::osd::Mix;
use asm_base::{Value, pyfmt};

fn powered(v: &Value) -> bool {
    let v = v.as_str().map(|s| s.trim().to_lowercase());
    matches!(v.as_deref(), Some("on" | "online" | "cable_charging"))
}

fn int(v: &Value) -> Option<i64> {
    match v {
        Value::Int(i) => Some(*i),
        Value::Bool(b) => Some(i64::from(*b)),
        Value::Float(f) if f.is_finite() => Some(*f as i64),
        Value::Str(s) => pyfmt::int(s),
        _ => None,
    }
}

/// The headset's battery level, while it is not known to be off.
pub fn battery_percent(status: &Value) -> Option<i64> {
    let category = status.as_dict()?.values().find(|c| {
        c.get("headset_battery_charge").get("type").as_str() == Some("percentage")
    })?;
    let power = category.get("headset_power_status");
    if power.as_dict().is_some() && !powered(power.get("value")) {
        return None;
    }
    int(category.get("headset_battery_charge").get("value"))
}

pub fn tooltip(
    status: &Value, percent: Option<i64>, show_battery: bool, mix: Option<&Mix>,
    tr: &dyn Fn(&str, &str) -> String,
) -> String {
    let mut text = match percent {
        None => APP_NAME.to_string(),
        Some(p) => match asm_batterysummary::buds_text(status, tr) {
            Some(buds) => format!("Arctis — {buds}"),
            None => format!("Arctis — {p}%"),
        },
    };
    if show_battery && let Some(case) = asm_batterysummary::case_percent(status) {
        text += &format!(" · {} {case}%", tr("ui", "headset_tile_case_battery_charge"));
    }
    if let Some(mix) = mix {
        let names: Vec<_> = mix.channels.iter().map(|c| tr("ui", c)).collect();
        let line = tr("ui", "tray_chatmix_line")
            .replace("{channels}", &names.join(", "))
            .replace("{channels_pct}", &mix.level.to_string())
            .replace("{chat}", &tr("ui", "chat"))
            .replace("{chat_pct}", &mix.chat.to_string());
        text += &format!("\n{line}");
    }
    text
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::testutil::python;
    use std::io::Write;
    use std::process::Stdio;

    const CASES: [&str; 12] = [
        r#"{}"#,
        r#"{"headset": {"headset_battery_charge": {"value": 80, "type": "percentage"}}}"#,
        r#"{"headset": {"headset_battery_charge": {"value": 80, "type": "percentage"}, "headset_power_status": {"value": "online"}}}"#,
        r#"{"headset": {"headset_battery_charge": {"value": 0, "type": "percentage"}, "headset_power_status": {"value": "standby"}}}"#,
        r#"{"headset": {"headset_battery_charge": {"value": 55, "type": "percentage"}, "headset_power_status": {"value": "offline"}}}"#,
        r#"{"headset": {"headset_battery_charge": {"value": 55, "type": "percentage"}, "headset_power_status": {"value": "cable_charging"}}}"#,
        r#"{"headset": {"headset_battery_charge": {"value": "70", "type": "percentage"}}}"#,
        r#"{"headset": {"headset_battery_charge": {"value": 7.9, "type": "percentage"}}}"#,
        r#"{"headset": {"headset_battery_charge": {"value": "full", "type": "percentage"}}}"#,
        r#"{"headset": {"headset_battery_charge": {"value": 3, "type": "level"}}, "x": {"headset_battery_charge": {"value": 33, "type": "percentage"}}}"#,
        r#"{"headset": {"headset_battery_charge": {"value": 90, "type": "percentage"}, "left_bud_battery": {"value": 95, "type": "percentage"}, "right_bud_battery": {"value": "charging"}}, "charging_case": {"case_battery_charge": {"value": 42}}}"#,
        r#"{"charging_case": {"case_battery_charge": {"value": 42}}}"#,
    ];

    /// As tests/test_chatmix_summary.py has it.
    #[test]
    fn the_mix_has_its_own_line() {
        let en = asm_i18n::english();
        let tr = |s: &str, k: &str| en[s][k].clone();
        let line = |levels: &[(&'static str, i64)]| {
            let channels = ["game", "media", "aux"].map(String::from);
            let mix = Mix::of(&levels.iter().copied().collect(), &channels);
            tooltip(&Value::Null, Some(95), true, mix.as_ref(), &tr)
        };
        // Aux is not running.
        let levels = [("game", 100), ("media", 51), ("chat", 60)];
        assert_eq!(line(&levels), "Arctis — 95%\nChatMix: Game, Media 76% · Chat 60%");
        assert_eq!(line(&levels[..2]), "Arctis — 95%");
        assert_eq!(line(&levels[2..]), "Arctis — 95%");
    }

    #[test]
    fn matches_python() {
        let Some(py) = python("PySide6.QtWidgets, pulsectl") else { return };
        let home = tempfile::tempdir().unwrap();
        let mut child = py
            .script("internal/gui/tray/testdata/status_dump.py", home.path())
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .spawn()
            .unwrap();
        let input = format!("[{}]", CASES.join(","));
        child.stdin.take().unwrap().write_all(input.as_bytes()).unwrap();
        let out = child.wait_with_output().unwrap();
        assert!(out.status.success());
        let want = Value::loads(&String::from_utf8(out.stdout).unwrap()).unwrap();

        let en = asm_i18n::english();
        let tr = |s: &str, k: &str| en[s][k].clone();
        for (case, want) in CASES.iter().zip(want.as_list().unwrap()) {
            let st = Value::loads(case).unwrap();
            let pct = battery_percent(&st);
            let got = Value::List(vec![
                pct.into(), tooltip(&st, pct, true, None, &tr).into(),
                tooltip(&st, None, false, None, &tr).into(),
            ]);
            assert_eq!(got, *want, "{case}");
        }
    }
}
