//! What the GUI shows for each setting, and which values it takes.

use asm_base::{Dict, Value, dict};
use std::ops::RangeInclusive;
use std::sync::LazyLock;

#[derive(Clone, Debug, PartialEq)]
pub enum Kind {
    Toggle,
    /// Text, or null for "none".
    Select,
    Slider(RangeInclusive<i64>),
    /// One of these numbers.
    ButtonGroup(Vec<i64>),
}

impl Kind {
    pub fn name(&self) -> &'static str {
        match self {
            Kind::Toggle => "toggle",
            Kind::Select => "select",
            Kind::Slider(_) => "slider",
            Kind::ButtonGroup(_) => "button_group",
        }
    }
}

/// One setting's description.
#[derive(Clone, Debug, PartialEq)]
pub struct Config {
    pub name: &'static str,
    pub kind: Kind,
    pub default: Value,
    /// What else the GUI needs: labels, bounds, where the options come from.
    pub extra: Dict,
}

impl Config {
    fn with(mut self, key: &str, v: impl Into<Value>) -> Self {
        self.extra.insert(key.into(), v.into());
        self
    }

    /// As `GetSettings` sends it.
    pub fn to_dict(&self) -> Dict {
        let mut d = dict! {"type" => self.kind.name(), "default_value" => self.default.clone()};
        d.extend(self.extra.clone());
        d
    }

    /// Whether the setting may hold `v`. Booleans are not numbers here.
    pub fn valid(&self, v: &Value) -> bool {
        match &self.kind {
            Kind::Toggle => v.as_bool().is_some(),
            Kind::Select => v.is_null() || v.as_str().is_some(),
            Kind::Slider(range) => v.as_i64().is_some_and(|n| range.contains(&n)),
            Kind::ButtonGroup(allowed) => v.as_i64().is_some_and(|n| allowed.contains(&n)),
        }
    }
}

/// The description of `name`, on either page.
pub fn find_config(name: &str) -> Option<&'static Config> {
    SETTINGS_CONFIG.iter().chain(DAC_SETTINGS_CONFIG.iter()).find(|c| c.name == name)
}

fn toggle(name: &'static str, default: bool) -> Config {
    let values = dict! {"on" => true, "off" => false, "off_label" => "off", "on_label" => "on"};
    Config { name, kind: Kind::Toggle, default: default.into(), extra: dict! {"values" => values} }
}

fn buttons(name: &'static str, default: i64, options: &[(i64, &str)]) -> Config {
    let mapping: Dict = options.iter().map(|(n, label)| (n.to_string(), Value::from(*label))).collect();
    let kind = Kind::ButtonGroup(options.iter().map(|(n, _)| *n).collect());
    Config { name, kind, default: default.into(), extra: dict! {"values_mapping" => mapping} }
}

fn select(name: &'static str, default: impl Into<Value>, source: &str, label: &str) -> Config {
    let mapping = dict! {"value" => "id", "label" => label};
    let extra = dict! {"options_source" => source, "options_mapping" => mapping};
    Config { name, kind: Kind::Select, default: default.into(), extra }
}

fn slider(name: &'static str, default: i64, range: RangeInclusive<i64>, step: i64) -> Config {
    let extra = dict! {"min" => *range.start(), "max" => *range.end(), "step" => step};
    Config { name, kind: Kind::Slider(range), default: default.into(), extra }
}

/// The settings page.
pub static SETTINGS_CONFIG: LazyLock<Vec<Config>> = LazyLock::new(|| {
    vec![
        toggle("redirect_audio_on_connect", true),
        buttons(
            "redirect_audio_on_connect_channel",
            0,
            &[(0, "redirect_channel_media"), (1, "redirect_channel_game"), (2, "redirect_channel_chat")],
        ),
        toggle("redirect_audio_on_disconnect", false)
            .with("inert_without", "redirect_audio_on_disconnect_device"),
        select("redirect_audio_on_disconnect_device", Value::Null, "pulse_audio_devices", "description"),
        select("external_output_device", Value::Null, "external_audio_devices", "description"),
        toggle("external_max_channels", true),
        select("preferred_device", Value::Null, "connected_arctis_devices", "name"),
        buttons(
            "headset_idle_off_minutes",
            0,
            &[
                (0, "never"),
                (1, "1_minute"),
                (5, "5_minutes"),
                (10, "10_minutes"),
                (15, "15_minutes"),
                (20, "20_minutes"),
                (30, "30_minutes"),
                (45, "45_minutes"),
                (60, "60_minutes"),
                (75, "75_minutes"),
                (90, "90_minutes"),
            ],
        ),
        buttons("usb_transport", 1, &[(1, "usb_transport_hidraw"), (0, "usb_transport_libusb")]),
        toggle("generic_device_mode", false),
        select("generic_output_device", Value::Null, "external_audio_devices", "description"),
        select("generic_input_device", Value::Null, "pulse_audio_sources", "description"),
        select("hrir_id", Value::Null, "hrir_files", "name"),
        select("micro_input_source", "__auto__", "pulse_audio_sources", "name"),
        select("micro_alt_source", "", "pulse_audio_sources", "name"),
        buttons(
            "micro_autoswitch",
            0,
            &[
                (0, "micro_autoswitch_off"),
                (1, "micro_autoswitch_connection"),
                (2, "micro_autoswitch_mute"),
                (3, "micro_autoswitch_both"),
            ],
        )
        .with("option_requires_status", dict! {"2" => "mic_status"}),
        buttons(
            "pipewire_quantum",
            0,
            &[(0, "pipewire_quantum_auto"), (1024, "pipewire_quantum_1024"), (2048, "pipewire_quantum_2048")],
        ),
        toggle("systray_show_battery", true),
        toggle("systray_chatmix_osd", true),
        toggle("systray_master_osd", false),
        buttons(
            "systray_icon_color",
            0,
            &[(0, "systray_icon_color_auto"), (1, "systray_icon_color_white"), (2, "systray_icon_color_black")],
        ),
        toggle("preset_sync_enabled", true),
        toggle("preset_sync_announce", true),
    ]
});

/// The DAC page (headsets with a screen).
pub static DAC_SETTINGS_CONFIG: LazyLock<Vec<Config>> = LazyLock::new(|| {
    vec![
        toggle("oled_custom_display", true),
        slider("oled_brightness", 8, 0..=10, 1),
        slider("oled_screen_timeout", 30, 0..=300, 10).with("values_mapping", dict! {"0" => "never"}),
        toggle("oled_off_when_away", true),
        slider("oled_scroll_speed", 2, 0..=5, 1),
        slider("oled_eq_scroll_speed", 2, 0..=5, 1),
        toggle("oled_show_time", true),
        toggle("oled_time_24h", true),
        toggle("oled_show_battery", true),
        toggle("oled_show_profile", true),
        toggle("oled_show_eq", true),
        toggle("oled_show_mic_status", true),
        toggle("oled_show_sonar_mode", true),
        toggle("oled_show_eq_chat", false),
        toggle("oled_show_media", true),
        toggle("oled_show_weather_city", true),
        toggle("oled_show_spare_battery", false),
        toggle("oled_show_anc", false),
    ]
});
