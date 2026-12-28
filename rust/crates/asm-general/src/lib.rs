//! `general_settings.yaml`: the settings that belong to no headset, their
//! defaults, their validation and the description the GUI draws them from.
//! The daemon and the GUI both write the file.

mod config;
mod file;

pub use config::{Config, DAC_SETTINGS_CONFIG, Kind, SETTINGS_CONFIG, find_config};
pub use file::{atomic_write, settings_dir};

use asm_base::{Dict, Value, dict, pyfmt};
use std::io;
use std::path::{Path, PathBuf};
use std::sync::{LazyLock, Mutex, MutexGuard, PoisonError};

const DISPLAY_ORDER: [&str; 8] =
    ["sonar_mode", "profile", "eq", "eq_chat", "media", "spare_battery", "anc", "weather"];

/// Every setting with its default, in the order D-Bus clients get them.
static DEFAULTS: LazyLock<Dict> = LazyLock::new(|| {
    dict! {
        "redirect_audio_on_connect" => true,
        "redirect_audio_on_connect_channel" => 0,
        "redirect_audio_on_disconnect" => false,
        "redirect_audio_on_disconnect_device" => Value::Null,
        // The node that device last was, and the device that was noted for.
        "redirect_audio_on_disconnect_node" => Value::Null,
        "redirect_audio_on_disconnect_node_for" => Value::Null,
        "auto_repair_audio" => true,
        "external_output_device" => Value::Null,
        "external_max_channels" => true,
        "preferred_device" => Value::Null,
        "generic_device_mode" => false,
        "generic_output_device" => Value::Null,
        "generic_input_device" => Value::Null,
        "hrir_id" => "atmos",
        "micro_input_source" => "__auto__",
        "micro_alt_source" => "",
        "micro_autoswitch" => 0,
        "aux_enabled" => false,
        "streamer_mode" => false,
        "output_balance_enabled" => false,
        "output_volume_left" => 100,
        "output_volume_right" => 100,
        "output_channel_visible" => true,
        "hidden_channels" => Value::List(vec![]),
        "chatmix_channels" => vec!["game"],
        // Lowers Game, Media and Aux while Chat speaks.
        "ducking_enabled" => false,
        "ducking_amount_db" => 12,
        "headset_idle_off_minutes" => 0,
        "clips_enabled" => false,
        "clips_autostart" => false,
        "clips_capture_window" => false,
        "clips_fps" => 0,
        "clips_directory" => Value::Null,
        "pipewire_quantum" => 0,
        "oled_brightness" => 8,
        "oled_screen_timeout" => 30,
        "oled_scroll_speed" => 2,
        "oled_eq_scroll_speed" => 2,
        "oled_custom_display" => true,
        "oled_show_time" => true,
        "oled_show_battery" => true,
        "oled_show_profile" => true,
        "oled_show_eq" => true,
        "oled_show_mic_status" => true,
        "oled_show_sonar_mode" => true,
        "oled_show_eq_chat" => false,
        "oled_show_media" => true,
        "oled_show_weather_city" => true,
        "oled_show_spare_battery" => false,
        "oled_show_anc" => false,
        "oled_off_when_away" => true,
        "oled_time_24h" => true,
        "oled_display_order" => DISPLAY_ORDER.to_vec(),
        "oled_font_time" => 20,
        "oled_font_battery" => 16,
        "oled_font_mic" => 12,
        "oled_font_profile" => 8,
        "oled_font_eq" => 8,
        "oled_font_eq_chat" => 8,
        "oled_font_media" => 8,
        "oled_font_spare_battery" => 10,
        "oled_font_anc" => 10,
        "oled_font_sonar_mode" => 8,
        "oled_font_weather_temp" => 20,
        "weather_enabled" => false,
        "weather_location" => "",
        "weather_lat" => 0.0,
        "weather_lon" => 0.0,
        "weather_units" => "celsius",
        "weather_city_display" => "",
        "systray_show_battery" => true,
        "systray_icon_color" => 0,
        "systray_chatmix_osd" => true,
        "systray_master_osd" => false,
        "preset_sync_enabled" => true,
        "preset_sync_announce" => true,
        // ASM checks its own background activity (asm-watch).
        "behaviour_watch" => false,
        "theme" => "steelseries",
    }
});

/// Whether `name` is a general setting.
pub fn has(name: &str) -> bool {
    DEFAULTS.contains_key(name)
}

/// The connected unit a `preferred_device` (`vendor:product@port`) still means
/// on another USB port: the only one of its model. Two are told apart by
/// nothing but the port.
pub fn same_model_unit<'a>(preferred: &str, connected_ids: &'a [String]) -> Option<&'a str> {
    let model = |id: &'a str| id.split('@').next();
    let wanted = preferred.split('@').next().filter(|m| !m.is_empty())?;
    let mut same = connected_ids.iter().map(String::as_str).filter(|id| model(id) == Some(wanted));
    let first = same.next()?;
    same.all(|id| id == first).then_some(first)
}

/// `~/.config/arctis_manager/settings/general_settings.yaml`.
pub fn path() -> PathBuf {
    settings_dir().join("general_settings.yaml")
}

/// Tells whether an `hrir_id` is in the bundled catalogue.
pub type ValidHrir = fn(&str) -> bool;

/// The settings: what the file holds over the defaults. Share it with an
/// `Arc`; reading never waits for the disk.
pub struct Settings {
    path: PathBuf,
    valid_hrir: Option<ValidHrir>,
    data: Mutex<Dict>,
    /// One writer at a time in this process; `file::lock` covers the others.
    writing: Mutex<()>,
}

fn lock<T>(m: &Mutex<T>) -> MutexGuard<'_, T> {
    m.lock().unwrap_or_else(PoisonError::into_inner)
}

impl Settings {
    /// The user's settings. A file that cannot be parsed is set aside as
    /// `.broken`, values out of their domain are dropped.
    pub fn load(valid_hrir: Option<ValidHrir>) -> Settings {
        Self::load_from(path(), valid_hrir)
    }

    pub fn load_from(path: impl Into<PathBuf>, valid_hrir: Option<ValidHrir>) -> Settings {
        let path = path.into();
        let mut data = read(&path, valid_hrir).unwrap_or_default();
        fix_display_order(&mut data);
        Settings { path, valid_hrir, data: Mutex::new(data), writing: Mutex::new(()) }
    }

    /// A setting's value, else its default; Null for an unknown name.
    pub fn get(&self, name: &str) -> Value {
        if let Some(v) = lock(&self.data).get(name) {
            return v.clone();
        }
        DEFAULTS.get(name).cloned().unwrap_or_default()
    }

    /// `get` as a boolean; false for anything else.
    pub fn get_bool(&self, name: &str) -> bool {
        self.get(name).as_bool().unwrap_or(false)
    }

    /// `get` as an integer; 0 for anything else.
    pub fn get_int(&self, name: &str) -> i64 {
        self.get(name).as_i64().unwrap_or(0)
    }

    /// `get` as text; empty for anything else.
    pub fn get_str(&self, name: &str) -> String {
        self.get(name).as_str().unwrap_or("").to_string()
    }

    /// Every setting, in declaration order.
    pub fn to_dict(&self) -> Dict {
        let data = lock(&self.data);
        DEFAULTS.iter().map(|(k, def)| (k.clone(), data.get(k).unwrap_or(def).clone())).collect()
    }

    /// Stores one setting and writes the file. The others are read from the
    /// file again first: writing the copy held here would undo what another
    /// process changed since.
    pub fn set(&self, name: &str, value: impl Into<Value>) -> io::Result<()> {
        self.store(name, None, value.into()).map(drop)
    }

    /// The same, but only over `expected`; whether that was still there.
    pub fn replace(&self, name: &str, expected: &Value, value: impl Into<Value>) -> io::Result<bool> {
        self.store(name, Some(expected), value.into())
    }

    fn store(&self, name: &str, expected: Option<&Value>, value: Value) -> io::Result<bool> {
        let _writing = lock(&self.writing);
        let _file = file::lock(&self.path);
        if expected.is_some_and(|e| self.get(name) != *e) {
            return Ok(false);
        }
        let mut data = match read(&self.path, self.valid_hrir) {
            Some(mut d) => {
                fix_display_order(&mut d);
                d
            }
            None => lock(&self.data).clone(),
        };
        data.insert(name.to_string(), value);
        let data = Value::Dict(data);
        let text = asm_yaml::dump(&data);
        if let Value::Dict(d) = data {
            *lock(&self.data) = d;
        }
        atomic_write(&self.path, text.as_bytes()).map(|()| true)
    }

    /// The channels the ChatMix dial treats as "game"; never empty.
    pub fn chatmix_channels(&self) -> Vec<String> {
        let v = self.get("chatmix_channels");
        let out: Vec<String> =
            v.as_list().unwrap_or(&[]).iter().filter_map(Value::as_str).map(str::to_string).collect();
        if out.is_empty() { vec!["game".into()] } else { out }
    }
}

/// The file's valid content; None when it is missing or unusable.
fn read(path: &Path, valid_hrir: Option<ValidHrir>) -> Option<Dict> {
    let raw = std::fs::read(path).ok()?;
    let parsed = String::from_utf8(raw)
        .map_err(|_| "invalid UTF-8".to_string())
        .and_then(|t| asm_yaml::load(&t).map_err(|e| e.to_string()));
    let mut data = match parsed {
        Ok(Value::Dict(d)) => d,
        other => {
            let why = other.err().unwrap_or_else(|| "not a mapping".into());
            log::warn!("general_settings.yaml is unreadable; backing up and using defaults: {why}");
            let mut broken = path.as_os_str().to_owned();
            broken.push(".broken");
            if let Err(e) = std::fs::rename(path, broken) {
                log::warn!("general_settings.yaml could not be backed up: {e}");
            }
            return None;
        }
    };
    migrate(&mut data);
    data.retain(|k, v| {
        let ok = find_config(k).is_none_or(|c| c.valid(v));
        if !ok {
            log::warn!("general_settings.yaml: {k}={} is out of its domain; using default", pyfmt::repr(v));
        }
        ok
    });
    if let (Some(valid), Some(id)) = (valid_hrir, data.get("hrir_id").and_then(Value::as_str))
        && !valid(id)
    {
        log::warn!("general_settings.yaml: hrir_id={} is not in the HRIR catalogue; using default", pyfmt::repr_str(id));
        data.shift_remove("hrir_id");
    }
    Some(data)
}

/// Settings renamed since they were written.
fn migrate(data: &mut Dict) {
    if let Some(Value::Str(id)) = data.get_mut("hrir_id") {
        match id.as_str() {
            "ssc_hù" => *id = "ssc_hu".into(),
            "ssc_hù+" => *id = "ssc_hu+".into(),
            _ => {}
        }
    }
    if !data.contains_key("chatmix_channels")
        && let Some(Value::List(old)) = data.get("chatmix_extra_channels")
    {
        let game = Value::from("game");
        let mut all = vec![game.clone()];
        all.extend(old.iter().filter(|c| **c != game).cloned());
        data.shift_remove("chatmix_extra_channels");
        data.insert("chatmix_channels".into(), Value::List(all));
    }
}

/// Keeps `oled_display_order` to the known items and appends new ones.
fn fix_display_order(data: &mut Dict) {
    let known = |v: &Value| v.as_str().is_some_and(|s| DISPLAY_ORDER.contains(&s));
    let mut order: Vec<Value> = match data.get("oled_display_order") {
        Some(Value::List(l)) => l.iter().filter(|v| known(v)).cloned().collect(),
        _ => Vec::new(),
    };
    for item in DISPLAY_ORDER.map(Value::from) {
        if !order.contains(&item) {
            order.push(item);
        }
    }
    data.insert("oled_display_order".into(), Value::List(order));
}
