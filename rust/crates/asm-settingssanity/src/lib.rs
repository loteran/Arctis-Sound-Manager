//! The consistency check of the general settings: values that cannot work are
//! put right once per start, devices that are missing are pointed out while
//! they are.

use asm_base::{Value, pyfmt};
use asm_general::{DAC_SETTINGS_CONFIG, Kind, SETTINGS_CONFIG, same_model_unit};

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Action {
    Cleared,
    Reset,
    /// Only reported.
    Kept,
}

/// One inconsistency.
#[derive(Clone, Debug, PartialEq)]
pub struct Finding {
    pub key: &'static str,
    pub problem: &'static str,
    pub action: Action,
    /// For the log and the bug report.
    pub message: String,
    /// What [`apply`] writes; Null when the setting is kept.
    pub new_value: Value,
}

const IDLE: &str = "headset_idle_off_minutes";

/// str.casefold(), as far as device names go.
fn casefold(s: &str) -> String {
    let upper = s.chars().flat_map(char::to_uppercase);
    upper.flat_map(char::to_lowercase).collect::<String>().replace('ß', "ss")
}

/// One of ASM's virtual sinks, or the input of a filter chain.
fn is_asm_sink(name: &str) -> bool {
    let name = name.strip_suffix('\n').unwrap_or(name).to_ascii_lowercase();
    matches!(name.as_str(), "arctis_game" | "arctis_chat" | "arctis_media" | "arctis_aux")
        || name.strip_prefix("effect_input.sonar-").is_some_and(|rest| !rest.contains('\n'))
}

/// What the settings name that is not there now. It may show up any time, so
/// nothing is changed, and the answer is good for the moment only. `present`
/// tells whether a saved output is in the graph.
pub fn live_findings(
    get: impl Fn(&str) -> Value,
    connected_ids: &[String],
    present: impl Fn(&str) -> bool,
) -> Vec<Finding> {
    const DEVICE: &str = "redirect_audio_on_disconnect_device";
    let text = |k: &str| get(k).as_str().unwrap_or_default().to_string();
    let kept = |key, problem, message| Finding { key, problem, action: Action::Kept, message, new_value: Value::Null };
    let mut findings = Vec::new();

    let device = text(DEVICE);
    let on = get("redirect_audio_on_disconnect").as_bool() == Some(true);
    let noted = text("redirect_audio_on_disconnect_node");
    let noted = text("redirect_audio_on_disconnect_node_for") == device && !noted.is_empty() && present(&noted);
    if on && !device.is_empty() && !noted && !present(&device) {
        let message = format!(
            "{DEVICE}={} matches no output right now; kept (it may be unplugged or switched off). Until it is back, \
             the headset-off sound goes to the Output channel's device or the best other output — pick the device \
             again in Settings if it was renamed",
            pyfmt::repr_str(&device)
        );
        findings.push(kept(DEVICE, "matches no output", message));
    }

    let preferred = text("preferred_device");
    if !preferred.is_empty()
        && !connected_ids.contains(&preferred)
        && same_model_unit(&preferred, connected_ids).is_none()
    {
        let mut ids = connected_ids.to_vec();
        ids.sort();
        ids.dedup();
        let message = format!(
            "preferred_device={} is not among the connected devices {}; kept in case it is plugged in later",
            pyfmt::repr_str(&preferred),
            pyfmt::repr_strs(&ids)
        );
        findings.push(kept("preferred_device", "not connected", message));
    }
    findings
}

/// The mistakes in the settings `get` returns (a Null is "not set").
/// `headset_names` are the descriptions of the headset's own sinks.
pub fn check<S: AsRef<str>>(get: impl Fn(&str) -> Value, headset_names: &[S]) -> Vec<Finding> {
    let mut findings = Vec::new();
    for key in ["external_output_device", "redirect_audio_on_disconnect_device"] {
        let Value::Str(v) = get(key) else { continue };
        let folded = casefold(pyfmt::strip(&v));
        let own = |n: &S| !n.as_ref().is_empty() && casefold(pyfmt::strip(n.as_ref())) == folded;
        if !v.is_empty() && (is_asm_sink(&v) || headset_names.iter().any(own)) {
            findings.push(Finding {
                key,
                problem: "names the headset itself",
                action: Action::Cleared,
                message: format!(
                    "{key}={} is the headset itself (or one of ASM's own sinks); \
                     redirecting away from the headset to the headset does nothing — cleared",
                    pyfmt::repr_str(&v)
                ),
                new_value: "".into(),
            });
        }
    }
    let idle = get(IDLE);
    if idle.as_i64().is_none_or(|n| n < 0) {
        findings.push(Finding {
            key: IDLE,
            problem: "negative or not a number",
            action: Action::Reset,
            message: format!("{IDLE}={} is not a number of minutes >= 0 — reset to 0", pyfmt::repr(&idle)),
            new_value: 0.into(),
        });
    }
    for c in SETTINGS_CONFIG.iter().chain(DAC_SETTINGS_CONFIG.iter()) {
        if c.name == IDLE || !matches!(c.kind, Kind::Slider(_) | Kind::ButtonGroup(_)) {
            continue;
        }
        let v = get(c.name);
        if v.is_null() || c.valid(&v) {
            continue;
        }
        findings.push(Finding {
            key: c.name,
            problem: "outside its allowed range",
            action: Action::Reset,
            message: format!(
                "{}={} is outside its allowed range — reset to {}",
                c.name,
                pyfmt::repr(&v),
                pyfmt::repr(&c.default)
            ),
            new_value: c.default.clone(),
        });
    }
    findings
}

/// Hands every correction that changes something to `set`; true when there
/// was one.
pub fn apply(get: impl Fn(&str) -> Value, findings: &[Finding], mut set: impl FnMut(&str, &Value)) -> bool {
    let mut changed = false;
    for f in findings {
        if !equal(&get(f.key), &f.new_value) {
            set(f.key, &f.new_value);
            changed = true;
        }
    }
    changed
}

/// Python's ==: numbers and booleans compare by value.
fn equal(a: &Value, b: &Value) -> bool {
    let number = |v: &Value| v.as_bool().map(f64::from).or_else(|| v.as_f64());
    match (number(a), number(b)) {
        (None, None) => a == b,
        (a, b) => a == b,
    }
}
