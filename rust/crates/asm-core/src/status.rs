//! What a report of the headset sets off.

use crate::{Core, lock};
use asm_base::Value;
use asm_device::Engine;
use asm_general::Settings;
use asm_pw::MICRO_SOURCE_AUTO;

/// The dial wobbles between neighbouring values.
const MIX_JITTER: i64 = 1;

/// When the microphone EQ is switched to the other microphone.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum MicSwitch {
    Off,
    Connection,
    Mute,
    Both,
}

impl MicSwitch {
    fn of(setting: i64) -> MicSwitch {
        match setting {
            1 => MicSwitch::Connection,
            2 => MicSwitch::Mute,
            3 => MicSwitch::Both,
            _ => MicSwitch::Off,
        }
    }
    /// Whether it follows the (headset being on, mute button).
    fn follows(self) -> (bool, bool) {
        (matches!(self, Self::Connection | Self::Both), matches!(self, Self::Mute | Self::Both))
    }
}

/// The microphone to use after status `key` changed: the headset's
/// ("auto"), `other`, or None to leave it.
fn switch_mic<'a>(
    mode: MicSwitch, key: &str, online_key: &str, online: bool, muted: bool, other: &'a str,
) -> Option<&'a str> {
    let (connection, mute) = mode.follows();
    let asked = connection && !online_key.is_empty() && key == online_key || mute && key == "mic_status";
    if other.is_empty() || !asked {
        return None;
    }
    Some(if connection && !online || mute && muted { other } else { MICRO_SOURCE_AUTO })
}

fn number(v: &Value) -> Option<i64> {
    match v {
        Value::Int(i) => Some(*i),
        Value::Float(f) => Some(*f as i64),
        _ => None,
    }
}

/// Reaching an end always counts.
fn is_jitter(old: i64, new: i64) -> bool {
    old == new || (new - old).abs() <= MIX_JITTER && !matches!(new, 0 | 100)
}

/// Picks the microphone the settings ask for now that status `key` changed;
/// true when that is another one, which `micro_input_source` then names.
pub fn switched_mic(general: &Settings, e: &Engine, key: &str) -> bool {
    let mode = MicSwitch::of(general.get_int("micro_autoswitch"));
    let other = general.get_str("micro_alt_source");
    if mode == MicSwitch::Off || other.is_empty() {
        return false;
    }
    let online_key = e.profile.online.as_ref().map_or("", |o| o.variable.as_str());
    let muted = e.status().get("mic_status").and_then(Value::as_str) == Some("muted");
    let Some(target) = switch_mic(mode, key, online_key, e.online(), muted, &other) else { return false };
    let now = general.get_str("micro_input_source");
    if target == if now.is_empty() { MICRO_SOURCE_AUTO } else { &now } {
        return false;
    }
    if let Err(e) = general.set("micro_input_source", target) {
        log::warn!("Auto mic-switch: could not save the source: {e}");
        return false;
    }
    let which = if target == MICRO_SOURCE_AUTO { "headset mic" } else { "alternate mic" };
    log::info!("Auto mic-switch: Sonar Micro EQ input → {which}");
    true
}

/// The wheel of the headset picked a level for a band of its equaliser.
pub fn note_eq_wheel(e: &Engine, key: &str, value: &Value) {
    // It counts bands from 1.
    if key == "eq_band_value"
        && let (Some(band), Some(v)) = (number(&e.raw_status("eq_band_index")), number(value))
    {
        e.update_eq_band_file(band - 1, v);
    }
}

impl Core {
    /// The headset's status value `key` changed to `value` (raw).
    pub fn on_status_key(&self, e: &Engine, key: &str, value: &Value) {
        if e.profile.online.as_ref().is_some_and(|o| o.variable == key) {
            if e.online() {
                self.redirect(|r| {
                    r.cancel_offline_redirect();
                    r.wake_from_idle_cut();
                    r.redirect_to_media_sink();
                });
            } else {
                self.redirect(|r| r.schedule_offline_redirect());
            }
        }
        note_eq_wheel(e, key, value);
        self.auto_switch_mic(e, key);
        self.screen_status_changed(key);
        if matches!(key, "media_mix" | "chat_mix") {
            self.mix_changed(e);
        }
    }

    fn mix_changed(&self, e: &Engine) {
        if e.raw_status("media_mix").is_null() || e.raw_status("chat_mix").is_null() {
            return;
        }
        let status = e.status();
        let (media, chat) = {
            let mut st = lock(&self.state);
            let old = st.mix.unwrap_or((100, 100));
            let read = |key, old| status.get(key).and_then(number).unwrap_or(old);
            let new = (read("media_mix", old.0), read("chat_mix", old.1));
            if st.mix.is_some() && is_jitter(old.0, new.0) && is_jitter(old.1, new.1) {
                return;
            }
            st.mix = Some(new);
            new
        };
        if let Err(e) = self.parts.tools.set_mix(media, chat, &self.parts.general.chatmix_channels()) {
            log::warn!("Setting the mix failed: {e}");
        }
    }

    fn auto_switch_mic(&self, e: &Engine, key: &str) {
        if !switched_mic(&self.parts.general, e, key) {
            return;
        }
        if let Err(e) = self.parts.sonar.ensure_micro_capture_link(&self.parts.tools.pw_dump()) {
            log::warn!("Auto mic-switch: relink failed: {e}");
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::tests::recorded;

    #[test]
    fn mic_parity() {
        for c in recorded("mic") {
            let c = c.as_list().unwrap();
            let mode = ["off", "connection", "mute", "both"].iter().position(|m| c[0].as_str() == Some(m)).map_or(-1, |m| m as i64);
            let text = |i: usize| c[i].as_str().unwrap();
            let got = switch_mic(
                MicSwitch::of(mode), text(1), text(2), c[3].truthy(), c[4].truthy(), text(5),
            );
            assert_eq!(got.unwrap_or(""), text(6), "{c:?}");
        }
    }

    #[test]
    fn jitter_parity() {
        for c in recorded("jitter") {
            let n: Vec<i64> = c.as_list().unwrap()[..4].iter().map(|v| v.as_i64().unwrap()).collect();
            let got = is_jitter(n[0], n[2]) && is_jitter(n[1], n[3]);
            assert_eq!(got, c.as_list().unwrap()[4].truthy(), "{n:?}");
        }
    }
}
