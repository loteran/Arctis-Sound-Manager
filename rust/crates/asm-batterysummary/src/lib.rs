//! Short battery texts for headsets with several batteries (GameBuds: two
//! buds and a charging case), read off a GetStatus payload.

use asm_base::Value;

/// "95%", a translated label ("charging"), or None.
fn reading(entry: &Value, translate: &impl Fn(&str, &str) -> String) -> Option<String> {
    match entry.get("value") {
        v @ (Value::Int(_) | Value::Bool(_)) if entry.get("type").as_str() == Some("percentage") => {
            Some(format!("{}%", asm_base::pyfmt::str(v)))
        }
        Value::Str(label) => Some(translate("status_values", label)),
        _ => None,
    }
}

/// "L 95% · R 100%"; None without a reading. `translate` takes a section and
/// a key.
pub fn buds_text(status: &Value, translate: impl Fn(&str, &str) -> String) -> Option<String> {
    let headset = status.get("headset");
    let parts: Vec<String> = [("L", "left_bud_battery"), ("R", "right_bud_battery")]
        .into_iter()
        .filter_map(|(side, key)| Some(format!("{side} {}", reading(headset.get(key), &translate)?)))
        .collect();
    (!parts.is_empty()).then(|| parts.join(" · "))
}

/// The case's own level, while it is plugged in.
pub fn case_percent(status: &Value) -> Option<i64> {
    match status.get("charging_case").get("case_battery_charge").get("value") {
        Value::Bool(b) => Some(i64::from(*b)),
        v => v.as_i64(),
    }
}
