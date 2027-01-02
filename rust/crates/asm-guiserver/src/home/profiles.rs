//! Profiles: the sound settings under a name, to go back to.

use super::apps::CARDS;
use super::mix::percent;
use crate::{Answer, Call, Ctx, store};
use asm_base::{Dict, Value, dict, pyfmt};
use asm_outputprofiles::{CONFIG_FILE, Config, Output, active_output};
use asm_pw::{Sink, is_external_output_sink, volume_flat};
use asm_pwconf::Env;
use std::path::PathBuf;
use std::sync::Arc;

const CHANNELS: [&str; 5] = ["game", "media", "chat", "micro", "output"];

/// The channels whose volume a profile has.
const VOLUMES: [&str; 3] = ["game", "chat", "media"];

/// The settings of the base station's display.
const DAC: [&str; 22] = [
    "oled_custom_display", "oled_brightness", "oled_screen_timeout", "oled_scroll_speed",
    "oled_eq_scroll_speed", "oled_show_time", "oled_time_24h", "oled_show_battery",
    "oled_show_profile", "oled_show_eq", "oled_display_order", "oled_font_time",
    "oled_font_battery", "oled_font_profile", "oled_font_eq", "oled_font_weather_temp",
    "weather_enabled", "weather_location", "weather_lat", "weather_lon", "weather_units",
    "weather_city_display",
];

const KEYS: [&str; 10] = [
    "name", "presets", "macros", "spatial_audio", "volumes", "eq_mode", "dac", "custom_eq_bands",
    "output_devices", "channels",
];

/// The name of a profile's file.
fn slug(name: &str) -> String {
    let word = |c: char| c.is_alphanumeric() || matches!(c, '-' | '_');
    name.to_lowercase().trim().chars().map(|c| if word(c) { c } else { '_' }).collect()
}

/// A profile as the file says; None unless it has exactly the known keys,
/// where the newer ones may be missing.
fn complete(mut file: Dict) -> Option<Dict> {
    let empty = |key: &str| match key {
        "eq_mode" => Some("".into()),
        "custom_eq_bands" => Some(Value::List(vec![])),
        "dac" | "output_devices" | "channels" => Some(Dict::new().into()),
        _ => None,
    };
    let of = |key: &&str| Some((key.to_string(), file.shift_remove(*key).or_else(|| empty(key))?));
    let profile: Dict = KEYS.iter().map_while(of).collect();
    (profile.len() == KEYS.len() && file.is_empty()).then_some(profile)
}

fn name_of(profile: &Dict) -> String {
    profile.get("name").map_or_else(String::new, pyfmt::str)
}

fn sink_of(channel: &str) -> &'static str {
    CARDS.iter().find(|(card, _)| *card == channel).map_or("", |(_, sink)| sink)
}

fn is_other_output(s: &Sink) -> bool {
    is_external_output_sink(s, true) && s.prop("device.vendor.id") != asm_pw::STEELSERIES_VENDOR_ID
}

impl Ctx {
    fn profile_file(&self, name: &str) -> PathBuf {
        self.config.join("profiles").join(format!("{}.json", slug(name)))
    }

    fn active_profile_file(&self) -> PathBuf {
        self.config.join(".active_profile")
    }

    fn profiles(&self) -> Vec<Dict> {
        let files = store::json_files(&self.config.join("profiles"));
        files.iter().filter_map(|p| complete(store::read_dict(p)?)).collect()
    }

    fn active_profile(&self) -> Option<String> {
        store::read_line(&self.active_profile_file()).filter(|n| !n.is_empty())
    }

    fn save_profile(&self, profile: Dict) -> Result<(), String> {
        let path = self.profile_file(&name_of(&profile));
        store::write(&path, &store::dumps_indented(&profile.into())).map_err(|e| crate::os_error(&e, &path))
    }

    fn snapshot_volumes(&self) -> Dict {
        let Ok(sinks) = self.tools.pulse_sinks() else {
            return VOLUMES.iter().map(|ch| (ch.to_string(), 100.into())).collect();
        };
        let mut out = Dict::new();
        for s in &sinks {
            let volume = percent(volume_flat(&s.volume));
            if let Some(ch) = VOLUMES.iter().find(|ch| s.name.contains(sink_of(ch))) {
                out.insert(ch.to_string(), volume.into());
            } else if is_other_output(s) {
                out.entry("output".into()).or_insert(volume.into());
            }
        }
        out
    }

    /// The ten bands of the headset's own equalizer, flat unless all are
    /// readable.
    fn snapshot_bands(&self) -> Vec<i64> {
        let saved = store::read(&self.config.join("eq_bands.json")).unwrap_or_default();
        let bands: Option<Vec<i64>> = saved.as_list().and_then(|l| l.iter().map(pyfmt::int_of).collect());
        bands.filter(|b| b.len() == 10).unwrap_or_else(|| vec![20; 10])
    }

    fn snapshot_dac(&self) -> Dict {
        let file = self.config.join("settings/general_settings.yaml");
        let text = std::fs::read_to_string(file).unwrap_or_default();
        let saved = asm_yaml::load(&text).unwrap_or_default();
        let known = DAC.iter().filter_map(|k| Some((k.to_string(), saved.as_dict()?.get(*k)?.clone())));
        known.collect()
    }

    /// The settings as they are now.
    fn snapshot(&self, name: &str) -> Dict {
        let of_channels = |f: &dyn Fn(&str) -> Value| -> Dict {
            CHANNELS.iter().map(|ch| (ch.to_string(), f(ch))).collect()
        };
        let general = self.general();
        let hidden = general.get("hidden_channels");
        dict! {
            "name" => name,
            "presets" => of_channels(&|ch| self.active_preset(ch).into()),
            "macros" => of_channels(&|ch| self.macros(ch).into()),
            "spatial_audio" => self.spatial("game"),
            "volumes" => self.snapshot_volumes(),
            "eq_mode" => self.eq_mode(),
            "dac" => self.snapshot_dac(),
            "custom_eq_bands" => self.snapshot_bands(),
            "output_devices" => self.channel_outputs(),
            "channels" => dict! {
                "hidden" => if hidden.as_list().is_some() { hidden } else { Value::List(vec![]) },
                "aux" => general.get_bool("aux_enabled"),
                "output" => general.get_bool("output_channel_visible"),
            },
        }
    }

    fn apply_volumes(&self, volumes: &Value) {
        let Ok(sinks) = self.tools.pulse_sinks() else { return };
        let volume = |ch| pyfmt::float_of(volumes.get(ch)).map(|v| v.clamp(0.0, 100.0) / 100.0);
        let set = |s: &Sink, v: f64| {
            if let Err(e) = self.tools.set_sink_volumes(s, &vec![v; s.volume.len().max(1)]) {
                log::warn!("could not set the volume of {}: {e}", s.name);
            }
        };
        for ch in VOLUMES {
            if let Some(v) = volume(ch) {
                sinks.iter().filter(|s| s.name == sink_of(ch)).for_each(|s| set(s, v));
            }
        }
        if let (Some(v), Some(s)) = (volume("output"), sinks.iter().find(|s| is_other_output(s))) {
            set(s, v);
        }
    }

    /// Stores the channels' devices and moves the applications there.
    fn apply_output_devices(&self, devices: &Dict) {
        if let Err(e) = self.save_channel_outputs(devices.clone()) {
            log::warn!("could not save the channels' devices: {e}");
        }
        let Ok(sinks) = self.tools.pulse_sinks() else { return };
        let Ok(inputs) = self.tools.pulse_sink_inputs() else { return };
        for ch in VOLUMES {
            let device = devices.get(ch).and_then(Value::as_str);
            let Some(target) = sinks.iter().find(|s| Some(s.name.as_str()) == device) else { continue };
            let on_channel = |si: &&asm_pw::SinkInput| {
                let sink = sinks.iter().find(|s| Some(s.index) == si.sink);
                !si.prop("application.name").is_empty()
                    && sink.is_some_and(|s| s.index != target.index && s.name.contains(sink_of(ch)))
            };
            for si in inputs.iter().filter(on_channel) {
                if let Err(e) = self.tools.move_sink_input(si.index, target.index) {
                    log::warn!("could not move a stream to {}: {e}", target.name);
                }
            }
        }
    }

    fn apply_channels(self: &Arc<Self>, channels: &Dict) {
        let general = self.general();
        let set = |name: &str, value: Value| {
            if let Err(e) = general.set(name, value) {
                log::warn!("could not save {name}: {e}");
            }
        };
        if let Some(hidden) = channels.get("hidden") {
            set("hidden_channels", Value::List(hidden.as_list().unwrap_or_default().into()));
        }
        if let Some(output) = channels.get("output") {
            set("output_channel_visible", output.truthy().into());
        }
        if let Some(aux) = channels.get("aux").map(Value::truthy) {
            let changed = general.get_bool("aux_enabled") != aux;
            set("aux_enabled", aux.into());
            if changed {
                self.change_settings(vec![("aux_enabled".into(), aux.into())]);
            }
        }
    }

    fn apply_profile(self: &Arc<Self>, profile: &Dict) {
        let part = |key| profile.get(key).unwrap_or(&Value::Null);
        let write = |name: String, text: String| {
            if let Err(e) = store::write(&self.config.join(&name), &text) {
                log::warn!("could not write {name}: {e}");
            }
        };
        for ch in CHANNELS {
            if let Some(preset) = part("presets").as_dict().and_then(|p| p.get(ch)) {
                write(format!(".sonar_preset_{ch}"), pyfmt::str(preset));
            }
            if let Some(macros) = part("macros").as_dict().and_then(|m| m.get(ch)) {
                write(format!("sonar_macro_{ch}.json"), macros.dumps());
            }
        }
        write("sonar_spatial_audio.json".into(), part("spatial_audio").dumps_indent2());
        self.apply_volumes(part("volumes"));
        if part("custom_eq_bands").as_list().is_some_and(|b| b.len() == 10) {
            let bands = part("custom_eq_bands").dumps();
            write("eq_bands.json".into(), bands.clone());
            self.tell_daemon("Settings", "SendEqCommand", 5.0, vec![bands.into()]);
        }
        let mode = part("eq_mode");
        if mode.truthy() && pyfmt::str(mode) != self.eq_mode() {
            let mode = pyfmt::str(mode);
            self.switch_device_files(mode == "sonar");
            Env::new(&self.home).generate_virtual_sinks_conf();
            write(".eq_mode".into(), mode);
        }
        let dac = part("dac").as_dict().into_iter().flatten();
        let dac = dac.filter(|(k, _)| DAC.contains(&k.as_str()));
        self.change_settings(dac.map(|(k, v)| (k.clone(), v.clone())).collect());
        let filled = |key| part(key).as_dict().filter(|d| !d.is_empty());
        if let Some(devices) = filled("output_devices") {
            self.apply_output_devices(devices);
        }
        if let Some(channels) = filled("channels") {
            self.apply_channels(channels);
        }
        write(".active_profile".into(), name_of(profile));
    }

    fn profile(&self, name: &str) -> Result<Dict, String> {
        let profile = self.profiles().into_iter().find(|p| name_of(p) == name);
        profile.ok_or_else(|| format!("no profile {}", Value::from(name).dumps_js()))
    }

    /// What of a profile a change of the output applies.
    fn automatic_part(&self, mut profile: Dict) -> Dict {
        let mut clear = |key: &str| drop(profile.insert(key.into(), Dict::new().into()));
        for key in ["output_devices", "dac", "channels"] {
            clear(key);
        }
        if !Config::load(&self.config.join(CONFIG_FILE)).include_volumes {
            clear("volumes");
        }
        // A game that is running keeps its own preset.
        let games = self.xdg_config.join("arctis_manager/game_presets.json");
        let state = self.config.join(".game_preset_state.json");
        if asm_gamepresets::Config::load(&games).enabled
            && asm_gamepresets::State::load(&state).game.is_some()
        {
            for key in ["presets", "macros"] {
                if let Some(channels) = profile.get_mut(key).and_then(Value::as_dict_mut) {
                    channels.shift_remove("game");
                }
            }
        }
        profile
    }

    /// Applies a profile and lets it be heard, which the Home page does with
    /// a second call.
    pub(crate) fn apply_profile_fully(self: &Arc<Self>, name: &str, auto: bool) -> Result<(), String> {
        let profile = self.profile(name)?;
        let profile = if auto { self.automatic_part(profile) } else { profile };
        let before = self.eq_mode();
        self.apply_profile(&profile);
        let mode = self.eq_mode();
        if mode != before {
            self.ask_daemon("Config", "RecreateLoopbacks", 120.0, &[]);
        }
        if mode == "sonar" && !self.apply_all() {
            return Err("the equalizers could not be applied".into());
        }
        Ok(())
    }
}

fn list(ctx: &Arc<Ctx>, _: &Value) -> Answer {
    let names: Vec<String> = ctx.profiles().iter().map(name_of).collect();
    Ok(dict! {"profiles" => names, "active" => ctx.active_profile()}.into())
}

fn apply(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let name = a.get("name").as_str().unwrap_or_default();
    ctx.apply_profile(&ctx.profile(name)?);
    ctx.hub.publish("settings", dict! {"name" => "profile", "value" => name});
    Ok(Value::Null)
}

fn delete(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let _ = std::fs::remove_file(ctx.profile_file(a.get("name").as_str().unwrap_or_default()));
    Ok(Value::Null)
}

/// `{name, volumes, spatial, eq_mode, output_devices}`: the parts to keep.
fn save(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let name = pyfmt::strip(a.get("name").as_str().unwrap_or_default());
    if name.is_empty() {
        return Err("empty name".into());
    }
    let mut profile = ctx.snapshot(name);
    for (key, option) in [
        ("volumes", "volumes"), ("spatial_audio", "spatial"), ("output_devices", "output_devices"),
    ] {
        if !a.get(option).truthy() {
            profile.insert(key.into(), Dict::new().into());
        }
    }
    if !a.get("eq_mode").truthy() {
        profile.insert("eq_mode".into(), "".into());
    }
    ctx.save_profile(profile).map(|()| Value::Null)
}

/// Stores the settings of now in the active profile; false without one.
fn update(ctx: &Arc<Ctx>, _: &Value) -> Answer {
    let Some(name) = ctx.active_profile() else { return Ok(false.into()) };
    ctx.save_profile(ctx.snapshot(&name)).map(|()| true.into())
}

/// The profiles per output, and the output of now: `{enabled,
/// include_volumes, fallback, outputs: {key: {label, profile}},
/// output: {key, label} | null}`.
fn outputs(ctx: &Arc<Ctx>, _: &Value) -> Answer {
    let mut all = Config::load(&ctx.config.join(CONFIG_FILE)).to_value();
    if let Some(all) = all.as_dict_mut() {
        all.insert("output".into(), active_output(&ctx.tools).map(|o| o.to_value()).into());
    }
    Ok(all)
}

/// `{enabled?, include_volumes?, fallback?, output?: {key, label}, profile?}`:
/// what is given changes. Null for a profile takes it away.
fn set_outputs(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let path = ctx.config.join(CONFIG_FILE);
    let mut config = Config::load(&path);
    let given = a.as_dict().ok_or("no arguments")?;
    if let Some(on) = given.get("enabled") {
        config.enabled = on.truthy();
    }
    if let Some(on) = given.get("include_volumes") {
        config.include_volumes = on.truthy();
    }
    if let Some(profile) = given.get("fallback") {
        config.fallback = profile.as_str().map(Into::into);
    }
    if let Some(output) = given.get("output") {
        let text = |key| output.get(key).as_str().map(String::from).ok_or("no output");
        let output = Output { key: text("key")?, label: text("label")? };
        config.tie(&output, a.get("profile").as_str());
    }
    config.save(&path).map_err(|e| crate::os_error(&e, &path))?;
    Ok(Value::Null)
}

pub(crate) const CALLS: &[Call] = &[
    Call::plain("home.profiles", list),
    Call::plain("home.profile_apply", apply),
    Call::plain("home.profile_outputs", outputs),
    Call::plain("home.profile_outputs_set", set_outputs),
    Call::plain("home.profile_delete", delete),
    Call::plain("home.profile_save", save),
    Call::plain("home.profile_update", update),
];

#[cfg(test)]
mod tests {
    use super::*;
    use crate::testing::{self, parity};

    #[test]
    fn slug_parity() {
        for c in parity("home").get("slug").as_list().unwrap() {
            let [name, want] = c.as_list().unwrap() else { panic!() };
            assert_eq!(Some(slug(name.as_str().unwrap()).as_str()), want.as_str());
        }
        assert_eq!(slug("../../x"), "______x");
    }

    #[test]
    fn save_and_apply() {
        let t = testing::ctx();
        t.write_config(".sonar_preset_game", "Déjà\n");
        t.write_config("sonar_macro_chat.json", r#"{"basses": 1.5, "voix": 0, "aigus": -2.0}"#);
        t.write_config("channel_output_devices.json", r#"{"game": "alsa_output.tv"}"#);
        t.write_config("eq_bands.json", "[1, 2, 3, 4, 5, 6, 7, 8, 9, 10]");
        t.write_config("settings/general_settings.yaml", "oled_brightness: 4\nhidden_channels: [chat]\naux_enabled: true\n");
        t.write_config("devices/x.yaml", "a: [0x06, 0x3b, 0x00]\n");
        let sinks = r#"[{"index":1,"name":"Arctis_Game","volume":{"front-left":{"value":32768},"front-right":{"value":32768}}},
            {"index":2,"name":"alsa_output.tv","volume":{"mono":{"value":65536}}}]"#;
        t.runner.on("pactl --format=json list sinks", 0, sinks);
        t.runner.on("pactl --format=json list sink-inputs", 0,
            r#"[{"index":7,"sink":1,"properties":{"application.name":"mpv"}},{"index":8,"sink":1,"properties":{}}]"#);
        t.runner.on("pactl set-", 0, "");
        t.runner.on("pactl move-", 0, "");
        let save = |eq_mode| dict! {
            "name" => " Late Night ", "volumes" => true, "spatial" => true, "eq_mode" => eq_mode, "output_devices" => true,
        };
        t.write_config(".eq_mode", "sonar");
        assert_eq!(t.call("home.profile_save", save(true)), Ok(Value::Null));
        let want = r#"{
  "name": "Late Night",
  "presets": {
    "game": "Déjà",
    "media": "Flat",
    "chat": "Flat",
    "micro": "Flat",
    "output": "Flat"
  },
"#;
        let text = t.config("profiles/late_night.json");
        assert!(text.starts_with(want), "{text}");
        let saved = Value::loads(&text).unwrap();
        assert_eq!(saved.get("volumes"), &dict! {"game" => 50, "output" => 100}.into());
        assert_eq!(saved.get("dac"), &dict! {"oled_brightness" => 4}.into());
        assert_eq!(saved.get("channels"), &dict! {"hidden" => vec!["chat"], "aux" => true, "output" => true}.into());

        // Everything changes, and comes back.
        for name in [".sonar_preset_game", "sonar_macro_chat.json", "eq_bands.json", ".eq_mode", "channel_output_devices.json"] {
            std::fs::remove_file(t.ctx.config.join(name)).unwrap();
        }
        t.write_config("settings/general_settings.yaml", "aux_enabled: false\n");
        t.runner.commands();
        let named = |n: &str| dict! {"name" => n};
        assert!(t.call("home.profile_apply", named("none")).is_err());
        assert_eq!(t.call("home.profile_apply", named("Late Night")), Ok(Value::Null));
        assert_eq!(t.config(".sonar_preset_game"), "Déjà");
        assert_eq!(t.config("sonar_macro_chat.json"), r#"{"basses": 1.5, "voix": 0, "aigus": -2.0}"#);
        assert_eq!(t.config("eq_bands.json"), "[1, 2, 3, 4, 5, 6, 7, 8, 9, 10]");
        assert_eq!((t.config(".eq_mode"), t.config("devices/x.yaml")), ("sonar".into(), "a: [0x06, 0x3b, 0x00]\n".into()));
        assert_eq!(t.config("channel_output_devices.json"), r#"{"game": "alsa_output.tv"}"#);
        assert!(t.ctx.general().get_bool("aux_enabled"));
        let ran: Vec<_> = t.runner.commands().into_iter().filter(|c| !c.contains("json")).collect();
        assert_eq!(ran, ["pactl set-sink-volume 1 32768 32768", "pactl set-sink-volume 2 65536", "pactl move-sink-input 7 2"]);
        assert_eq!(
            t.call("home.profiles", Value::Null),
            Ok(dict! {"profiles" => vec!["Late Night"], "active" => "Late Night"}.into())
        );

        assert_eq!(t.call("home.profile_update", Value::Null), Ok(true.into()));
        t.call("home.profile_delete", named("Late Night")).unwrap();
        assert_eq!(t.config("profiles/late_night.json"), "");
        assert!(t.call("home.profile_save", named(" ")).is_err());
    }

    #[test]
    fn profiles_per_output() {
        let t = testing::ctx();
        t.runner.on("pactl --format=json info", 0, r#"{"default_sink_name": "alsa_output.tv"}"#);
        t.runner.on("pactl --format=json list sinks", 0,
            r#"[{"index": 2, "name": "alsa_output.tv", "description": "TV"}]"#);
        let tv = dict! {"key" => "alsa_output.tv", "label" => "TV"};
        let all = || t.call("home.profile_outputs", Value::Null).unwrap();
        assert_eq!(all(), dict! {
            "enabled" => false, "include_volumes" => true, "fallback" => Value::Null,
            "outputs" => Dict::new(), "output" => tv.clone(),
        }.into());
        let set = |change: Dict| t.call("home.profile_outputs_set", change);
        set(dict! {"output" => tv.clone(), "profile" => "Speakers"}).unwrap();
        set(dict! {"fallback" => "Default", "enabled" => true, "include_volumes" => false}).unwrap();
        assert_eq!(all(), dict! {
            "enabled" => true, "include_volumes" => false, "fallback" => "Default",
            "outputs" => dict! {"alsa_output.tv" => dict! {"label" => "TV", "profile" => "Speakers"}},
            "output" => tv.clone(),
        }.into());
        set(dict! {"output" => tv, "profile" => Value::Null}).unwrap();
        set(dict! {"fallback" => Value::Null}).unwrap();
        assert_eq!((all().get("outputs"), all().get("fallback")), (&Dict::new().into(), &Value::Null));
        assert!(set(dict! {"output" => "x"}).is_err());
    }

    #[test]
    fn an_automatic_apply_does_less() {
        let t = testing::ctx();
        let profile = r#"{"name": "TV", "presets": {"game": "A", "chat": "B"}, "macros": {"game": {}, "chat": {}},
            "spatial_audio": {}, "volumes": {"game": 50}, "eq_mode": "custom", "dac": {"oled_brightness": 3},
            "output_devices": {"game": "hdmi"}, "channels": {"aux": true, "output": false}}"#;
        t.write_config("profiles/tv.json", profile);
        t.write_config(".eq_mode", "sonar");
        t.runner.on("pactl --format=json list sinks", 0,
            r#"[{"index": 1, "name": "Arctis_Game", "volume": {"mono": {"value": 65536}}}]"#);
        t.runner.on("pactl set-", 0, "");
        let apply = |auto| {
            t.write_config(".sonar_preset_game", "Doom");
            t.ctx.apply_profile_fully("TV", auto).unwrap();
            t.ctx.finish();
            t.runner.commands().into_iter().filter(|c| c.contains(" set-")).collect::<Vec<_>>()
        };
        assert_eq!(apply(true), ["pactl set-sink-volume 1 32768"]);
        assert_eq!((t.config(".sonar_preset_game"), t.config(".active_profile")), ("A".into(), "TV".into()));
        assert_eq!(t.config("channel_output_devices.json"), "");
        assert!(!t.ctx.general().get_bool("aux_enabled"));
        // Only the change of the mode concerns the daemon.
        let calls: Vec<_> = t.daemon.calls.lock().unwrap().iter().map(|c| c.0.clone()).collect();
        assert_eq!(calls, ["Config.RecreateLoopbacks"]);

        t.write_config("output_profiles.json", r#"{"include_volumes": false}"#);
        t.write_config("game_presets.json", r#"{"enabled": true}"#);
        t.write_config(".game_preset_state.json", r#"{"game": {"key": "steam:1", "title": "Doom"}}"#);
        assert!(apply(true).is_empty());
        assert_eq!((t.config(".sonar_preset_game"), t.config(".sonar_preset_chat")), ("Doom".into(), "B".into()));

        // By hand it is all of it.
        assert_eq!(apply(false).len(), 1);
        assert_eq!(t.config("channel_output_devices.json"), r#"{"game": "hdmi"}"#);
        assert!(t.ctx.general().get_bool("aux_enabled"));
        assert!(t.ctx.apply_profile_fully("Gone", true).is_err());
    }

    #[test]
    fn foreign_files_are_left_out() {
        let old = dict! {
            "name" => "Old", "presets" => Dict::new(), "macros" => Dict::new(), "spatial_audio" => Dict::new(),
            "volumes" => Dict::new(),
        };
        assert_eq!(complete(old.clone()).unwrap().keys().collect::<Vec<_>>(), KEYS);
        let mut unknown = old.clone();
        unknown.insert("extra".into(), 1.into());
        assert_eq!(complete(unknown), None);
        let mut short = old;
        short.shift_remove("volumes");
        assert_eq!(complete(short), None);
    }
}
