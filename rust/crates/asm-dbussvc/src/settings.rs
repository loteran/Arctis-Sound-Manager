//! The Settings interface: every setting at once, and changing one.

use crate::{Daemon, thread};
use asm_base::{Dict, Value, dict};
use asm_device::{atomic_write, eq_bands_file, sanitise_eq_bands};
use asm_general::{DAC_SETTINGS_CONFIG, SETTINGS_CONFIG, find_config, has};
use std::sync::Arc;

/// What the display page shows, in its order.
const DAC_KEYS: [&str; 34] = [
    "oled_brightness", "oled_screen_timeout", "oled_scroll_speed", "oled_eq_scroll_speed", "oled_custom_display",
    "oled_show_time", "oled_time_24h", "oled_show_battery", "oled_show_profile",
    "oled_show_eq", "oled_show_mic_status", "oled_show_sonar_mode", "oled_show_eq_chat",
    "oled_show_media", "oled_show_spare_battery", "oled_show_anc", "oled_off_when_away",
    "oled_show_weather_city", "oled_display_order",
    "oled_font_time", "oled_font_battery", "oled_font_mic", "oled_font_profile",
    "oled_font_eq", "oled_font_eq_chat", "oled_font_media", "oled_font_sonar_mode",
    "oled_font_spare_battery", "oled_font_anc", "oled_font_weather_temp",
    "weather_enabled", "weather_location", "weather_units", "weather_city_display",
];

const NO_DEVICE: &str = r#"{"ok": false, "error": "no_device"}"#;
/// How far a band may go while there is no headset to say it.
const DEFAULT_RANGE_DB: i64 = 10;
/// Longer than any headset takes to answer one query.
const PROBE_WINDOW_S: f64 = 0.6;

pub fn all(d: &dyn Daemon) -> String {
    let general = d.general();
    let configs = |l: &[asm_general::Config]| -> Dict {
        l.iter().map(|c| (c.name.to_string(), c.to_dict().into())).collect()
    };
    let dac: Dict = DAC_KEYS.iter().map(|k| (k.to_string(), general.get(k))).collect();
    let mut settings = configs(&SETTINGS_CONFIG);
    let engine = d.engine();
    let mut station = Dict::new();
    for s in engine.iter().flat_map(|e| &e.profile.settings) {
        settings.insert(s.name.clone(), s.config().into());
        if s.section == "station" {
            station.insert(s.name.clone(), s.config().into());
        }
    }
    let mut out = dict! {
        "general" => general.to_dict(),
        "can_restore_device_setting" => true,
        "permission_error" => false,
        "device" => engine.as_ref().map(|e| e.store.ordered()).unwrap_or_default(),
        "dac" => dac,
        "settings_config" => settings,
        "dac_settings_config" => configs(&DAC_SETTINGS_CONFIG),
    };
    if let Some([out_, chat, mic]) = d.physical_nodes() {
        out.extend(dict! {"physical_out" => out_, "physical_out_chat" => chat, "physical_in" => mic});
    }
    if let Some(runtime) = d.runtime() {
        out.insert("runtime".into(), runtime.into());
    }
    if let Some(e) = &engine {
        let p = &e.profile;
        out.extend(dict! {
            "station_settings_config" => station,
            "device_name" => p.name.replace("SteelSeries ", ""),
            "vendor_id" => format!("0x{:04x}", p.vendor_id),
            "product_id" => format!("0x{:04x}", e.product_id),
            "has_dac" => asm_oled::for_profile(p).is_ok_and(|c| c.is_some()),
            "has_hardware_eq" => p.has_hardware_eq(),
            "hardware_eq_range_db" => p.hardware_eq_range_db(),
        });
    }
    Value::from(out).dumps_js()
}

/// The stored custom curve, flat without one.
pub fn eq_bands() -> String {
    std::fs::read_to_string(eq_bands_file()).unwrap_or_else(|_| Value::from(vec![20; 10]).dumps())
}

/// Stores a custom curve and sends it to the headset.
pub fn send_eq(d: &dyn Daemon, bands: &str) -> bool {
    let bands = Value::loads(bands).unwrap_or_default();
    let engine = d.engine();
    let range = engine.as_ref().map_or(DEFAULT_RANGE_DB, |e| e.profile.hardware_eq_range_db());
    let Some(bands) = bands.as_list().and_then(|b| sanitise_eq_bands(range, b)) else { return false };
    let bands = Value::from(bands.to_vec());
    if let Err(e) = atomic_write(&eq_bands_file(), bands.dumps().as_bytes()) {
        log::error!("could not write eq_bands.json: {e}");
        return false;
    }
    if let (Some(e), Some(bands)) = (engine, bands.as_list()) {
        e.send_eq(bands);
    }
    true
}

pub fn read_hardware_eq(d: &dyn Daemon) -> String {
    d.engine().map_or(NO_DEVICE.into(), |e| Value::from(e.read_hardware_eq()).dumps_js())
}

pub fn probe_device(d: &dyn Daemon) -> String {
    d.engine().map_or(NO_DEVICE.into(), |e| Value::from(e.probe_device(PROBE_WINDOW_S)).dumps_js())
}

pub fn list_options(d: &dyn Daemon, list: &str) -> String {
    let options = match list {
        "hrir_files" => asm_hrir::options().iter().map(|o| o.to_dict()).collect(),
        "connected_arctis_devices" => d.connected(),
        "pulse_audio_devices" | "external_audio_devices" | "pulse_audio_sources" => d.list_options(list),
        _ => Vec::new(),
    };
    Value::from(options).dumps_js()
}

fn save(d: &Arc<dyn Daemon>, name: &str, value: impl Into<Value>) -> bool {
    if let Err(e) = d.general().set(name, value) {
        log::error!("could not write general_settings.yaml: {e}");
        return false;
    }
    // The caller does not wait for the sound to follow.
    let (d, name) = (d.clone(), name.to_string());
    thread("setting", move || {
        let value = d.general().get(&name);
        d.setting_changed(&name, &value);
    });
    true
}

/// Saves the weather settings; a new place is looked up first.
pub fn set_weather(d: &Arc<dyn Daemon>, enabled: bool, location: &str, units: &str) -> String {
    let general = d.general();
    let mut out = dict! {"ok" => true, "city" => general.get("weather_city_display")};
    let mut new = dict! {};
    if !location.is_empty() && location != general.get_str("weather_location") {
        let Some(place) = d.geocode(location) else {
            return r#"{"ok": false, "error": "City not found"}"#.into();
        };
        out.extend(dict! {"city" => &place.display_name, "lat" => place.lat, "lon" => place.lon});
        new.extend(dict! {
            "weather_lat" => place.lat, "weather_lon" => place.lon, "weather_city_display" => place.display_name,
        });
    }
    new.extend(dict! {"weather_location" => location, "weather_units" => units});
    for (k, v) in new {
        if let Err(e) = general.set(&k, v) {
            log::error!("could not write general_settings.yaml: {e}");
        }
    }
    save(d, "weather_enabled", enabled);
    Value::from(out).dumps_js()
}

/// Sets one setting, general or the headset's, to a JSON value.
pub fn set(d: &Arc<dyn Daemon>, name: &str, json: &str) -> bool {
    let value = match Value::loads(json) {
        Ok(v) => v,
        Err(e) => {
            log::error!("SetSetting {name}: {json:?} is no JSON: {e}");
            return false;
        }
    };
    let Some(general) = checked(name, value.clone()) else { return set_on_headset(d, name, &value) };
    match general {
        Some(v) => save(d, name, v),
        None => {
            log::error!("SetSetting {name}: value {} rejected", value.dumps());
            false
        }
    }
}

/// Undoes a switch to another device that failed, unless something else was
/// chosen since. `request`: `{expected, previous, auto_target}`, the last
/// where the Output channel was while no device was set.
pub fn restore_device(d: &dyn Daemon, name: &str, request: &str) -> bool {
    if !matches!(name, "external_output_device" | "micro_input_source") {
        return false;
    }
    let request = Value::loads(request).unwrap_or_default();
    let (expected, previous, auto) = (request.get("expected"), request.get("previous"), request.get("auto_target"));
    let has_previous = request.as_dict().is_some_and(|r| r.contains_key("previous"));
    let text_or_null = |v: &Value| v.is_null() || v.as_str().is_some();
    if expected.as_str().is_none_or(str::is_empty)
        || !has_previous
        || !text_or_null(previous)
        || !text_or_null(auto)
        || !auto.is_null() && (name != "external_output_device" || previous.truthy())
    {
        return false;
    }
    match d.general().replace(name, expected, previous.clone()) {
        Ok(true) => {}
        Ok(false) => return false,
        Err(e) => {
            log::error!("could not write general_settings.yaml: {e}");
            return false;
        }
    }
    if let Some(device) = auto.as_str().filter(|a| !a.is_empty()) {
        d.restore_automatic_output(device);
    }
    true
}

const DUCKING_DB: std::ops::RangeInclusive<f64> = 3.0..=30.0;

/// None for what is no general setting, Some(None) for a value it cannot
/// have.
fn checked(name: &str, v: Value) -> Option<Option<Value>> {
    let ok = match name {
        "weather_enabled" | "output_balance_enabled" | "aux_enabled" | "streamer_mode" | "ducking_enabled" => {
            v.as_bool().is_some()
        }
        "ducking_amount_db" => {
            let db = v.as_f64().filter(|db| v.as_bool().is_none() && DUCKING_DB.contains(db));
            return Some(db.map(|db| Value::Int(db as i64)));
        }
        "weather_location" | "weather_units" | "weather_city_display" => v.as_str().is_some(),
        "weather_lat" | "weather_lon" => matches!(v, Value::Float(_)),
        "oled_display_order" => v.as_list().is_some(),
        "hrir_id" => v.is_null() || v.as_str().is_some_and(asm_hrir::valid),
        "output_volume_left" | "output_volume_right" => v.as_i64().is_some_and(|n| (0..=100).contains(&n)),
        "chatmix_channels" => {
            let known = |c: &Value| matches!(c.as_str(), Some("game" | "media" | "aux"));
            match v.as_list() {
                Some([]) => return Some(Some(vec!["game"].into())),
                Some(l) => l.iter().all(known),
                None => false,
            }
        }
        _ if DAC_KEYS.contains(&name) && name.starts_with("oled_font_") => {
            v.as_i64().is_some_and(|n| (7..=30).contains(&n))
        }
        _ if has(name) => find_config(name).is_some_and(|c| c.valid(&v)),
        _ => return None,
    };
    Some(ok.then_some(v))
}

fn set_on_headset(d: &Arc<dyn Daemon>, name: &str, v: &Value) -> bool {
    let Some(e) = d.engine() else { return false };
    let Some(setting) = e.profile.setting(name) else { return false };
    let n = match v {
        Value::Bool(b) => i64::from(*b),
        Value::Int(n) => *n,
        _ => {
            log::error!("SetSetting {name}: {} is not a whole number", v.dumps());
            return false;
        }
    };
    if let Err(e) = e.set_setting(name, n) {
        log::error!("SetSetting {name}: {e}");
        return false;
    }
    if name == "pm_shutdown"
        && let Some(label) = setting.extra.get("values_mapping").map(|m| m.get(&n.to_string()))
    {
        // ASM's own idle detection lets the headset reach its timeout.
        match label.as_str().and_then(minutes) {
            Some(m) => {
                save(d, "headset_idle_off_minutes", m);
            }
            None => log::warn!("pm_shutdown {n}: no minutes in its label; headset_idle_off_minutes untouched"),
        }
    }
    true
}

/// "never" or "30_minutes".
fn minutes(label: &str) -> Option<i64> {
    if label == "never" {
        return Some(0);
    }
    label.strip_suffix("_minutes").or(label.strip_suffix("_minute"))?.parse().ok().filter(|m| *m >= 0)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn values_are_checked() {
        let f = |name, json| checked(name, Value::loads(json).unwrap());
        for (name, good, bad) in [
            ("aux_enabled", "true", "1"),
            ("weather_lat", "1.0", "1"),
            ("output_volume_left", "100", "101"),
            ("ducking_enabled", "true", "1"),
            ("ducking_amount_db", "3", "31"),
            ("ducking_amount_db", "12.5", "true"),
            ("oled_font_time", "7", "31"),
            ("chatmix_channels", r#"["aux"]"#, r#"["chat"]"#),
            ("hrir_id", "null", r#""../x""#),
            ("weather_units", r#""celsius""#, "null"),
            ("generic_device_mode", "true", r#""true""#),
        ] {
            assert!(matches!(f(name, good), Some(Some(_))), "{name}");
            assert_eq!(f(name, bad), Some(None), "{name}");
        }
        assert_eq!(f("chatmix_channels", "[]"), Some(Some(vec!["game"].into())));
        assert_eq!(f("sidetone", "1"), None);
    }

    #[test]
    fn minutes_of_a_label() {
        assert_eq!(["never", "1_minute", "30_minutes"].map(minutes), [Some(0), Some(1), Some(30)]);
        assert_eq!(["x_minutes", "-5_minutes", "30", "_minutes"].map(minutes), [None; 4]);
    }
}
