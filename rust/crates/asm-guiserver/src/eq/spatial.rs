//! Spatial Audio: how Game, Media and Aux sound around the listener,
//! and the tuning kept for single presets.

use super::{number, presets, text};
use crate::{Answer, Call, Ctx, store};
use asm_base::{Dict, Value, dict, pyfmt};
use std::sync::Arc;

/// What is tuned per preset.
const TUNED: [&str; 3] = ["immersion", "distance", "channel_gains"];
const SPEAKERS: [&str; 7] = ["FC", "FL", "FR", "SL", "SR", "RL", "RR"];

/// Whose Spatial Audio settings a channel uses.
pub(super) fn of_channel(channel: &str) -> Option<&'static str> {
    match channel {
        "game" => Some("game"),
        "media" => Some("media"),
        "aux" => Some("aux"),
        _ => None,
    }
}

/// "" for Game, which came first.
fn suffix(channel: &str) -> String {
    if channel == "game" { String::new() } else { format!("_{channel}") }
}

/// The tuned part of a state.
fn tuning(state: &Dict) -> Dict {
    let level = |k| state.get(k).cloned().unwrap_or_else(|| 50.into());
    let gains = state.get("channel_gains").and_then(Value::as_dict).cloned().unwrap_or_default();
    dict! {"immersion" => level("immersion"), "distance" => level("distance"), "channel_gains" => gains}
}

fn is_tuned(state: &Dict) -> bool {
    TUNED.iter().any(|k| state.contains_key(*k))
}

/// `==` as in Python: 50 is 50.0.
fn same(a: &Value, b: &Value) -> bool {
    match (a, b) {
        (Value::Dict(a), Value::Dict(b)) => {
            a.len() == b.len() && a.iter().all(|(k, v)| b.get(k).is_some_and(|w| same(v, w)))
        }
        (Value::List(a), Value::List(b)) => a.len() == b.len() && a.iter().zip(b).all(|(a, b)| same(a, b)),
        _ => a.as_f64().zip(b.as_f64()).map_or(a == b, |(a, b)| a == b),
    }
}

/// The tunings of one channel.
struct Tunings {
    /// For presets without their own.
    default: Option<Dict>,
    presets: Dict,
}

fn key(channel: &str, preset: &str) -> String {
    format!("{channel}/{preset}")
}

impl Ctx {
    pub fn spatial(&self, channel: &str) -> Dict {
        let mut state = dict! {
            "enabled" => true, "auto" => false, "mode" => "headphones", "immersion" => 50, "distance" => 50,
        };
        let file = self.config.join(format!("sonar_spatial_audio{}.json", suffix(channel)));
        state.extend(store::read_dict(&file).unwrap_or_default());
        state
    }

    fn save_spatial(&self, channel: &str, state: &Dict) -> Result<(), String> {
        let text = Value::from(state.clone()).dumps_indent2();
        self.try_save(&format!("sonar_spatial_audio{}.json", suffix(channel)), &text)
    }

    fn tunings(&self, channel: &str) -> Tunings {
        let file = self.config.join(format!("sonar_spatial_tuning{}.json", suffix(channel)));
        if channel == "aux" && !file.exists() {
            // Aux used to share Media's file: take over what was saved for its
            // presets there, but not Media's common tuning (#499).
            let mut presets = self.tunings("media").presets;
            presets.retain(|k, _| k.starts_with("aux/"));
            return Tunings { default: None, presets };
        }
        let saved = Value::from(store::read_dict(&file));
        let mut presets = saved.get("presets").as_dict().cloned().unwrap_or_default();
        presets.retain(|_, v| v.as_dict().is_some());
        Tunings { default: saved.get("default").as_dict().cloned(), presets }
    }

    fn save_tunings(&self, channel: &str, t: &Tunings) -> Result<(), String> {
        let all = dict! {"default" => t.default.clone(), "presets" => t.presets.clone()};
        let file = format!("sonar_spatial_tuning{}.json", suffix(channel));
        self.try_save(&file, &store::dumps_indented(&all.into()))
    }

    /// At the first start, what is set counts for all presets.
    pub(super) fn init_tunings(&self) {
        for channel in ["game", "media", "aux"] {
            let mut t = self.tunings(channel);
            if t.default.is_none() {
                t.default = Some(tuning(&self.spatial(channel)));
                if let Err(e) = self.save_tunings(channel, &t) {
                    log::warn!("could not save the Spatial Audio tuning: {e}");
                }
            }
        }
    }

    /// Takes over the tuning for a preset; whether that changed anything.
    pub(super) fn load_preset_tuning(&self, spatial: &str, channel: &str, preset: &str) -> bool {
        let tunings = self.tunings(spatial);
        let own = tunings.presets.get(&key(channel, preset)).and_then(Value::as_dict);
        let own = own.filter(|t| !t.is_empty()).cloned();
        // Older versions kept it in the preset.
        let in_file = || {
            let file = store::read(&self.presets(channel).get(preset)?.path).ok()?;
            file.get("settings").get("spatial").as_dict().filter(|s| is_tuned(s)).cloned()
        };
        let default = || tunings.default.clone().filter(|t| !t.is_empty());
        own.or_else(in_file).or_else(default).is_some_and(|t| self.set_tuning(spatial, tuning(&t)))
    }

    /// Whether that changed anything.
    fn set_tuning(&self, spatial: &str, wanted: Dict) -> bool {
        let mut state = self.spatial(spatial);
        if same(&wanted.clone().into(), &tuning(&state).into()) {
            return false;
        }
        state.extend(wanted);
        if let Err(e) = self.save_spatial(spatial, &state) {
            log::warn!("could not save the Spatial Audio settings: {e}");
        }
        true
    }

    /// Whether a preset of the user's has a tuning from an older version.
    fn preset_has_tuning(&self, channel: &str, preset: &str) -> bool {
        let file = store::read(&self.own_preset(channel, preset)).unwrap_or_default();
        file.get("settings").get("spatial").as_dict().is_some_and(is_tuned)
    }

    fn remove_preset_tuning(&self, channel: &str, preset: &str) {
        let path = self.own_preset(channel, preset);
        let Some(mut file) = store::read_dict(&path) else { return };
        let settings = file.get_mut("settings").and_then(Value::as_dict_mut);
        let spatial = settings.and_then(|s| s.get_mut("spatial")).and_then(Value::as_dict_mut);
        let Some(spatial) = spatial.filter(|s| is_tuned(s)) else { return };
        spatial.retain(|k, _| !TUNED.contains(&k.as_str()));
        if let Err(e) = store::write(&path, &store::dumps_indented(&file.into())) {
            log::warn!("could not rewrite {}: {e}", path.display());
        }
    }
}

fn spatial_channel(a: &Value) -> Result<&'static str, String> {
    of_channel(text(a, "channel")).ok_or_else(|| "spatial: channel must be game, media or aux".into())
}

/// `{channel, key, value, speaker}` -> `{state, changed}`
fn set(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let channel = spatial_channel(a)?;
    let (key, value) = (text(a, "key"), a.get("value"));
    let mut state = ctx.spatial(channel);
    let gains = state.get("channel_gains").and_then(Value::as_dict).cloned().unwrap_or_default();
    // What to store under which name, if it is news.
    let change: Option<(&str, Value)> = match key {
        "enabled" | "auto" => Some((key, value.as_bool().ok_or("spatial: want true or false")?.into())),
        "mode" => {
            let mode = value.as_str().ok_or("spatial: want a mode")?;
            let speakers = state.get("mode").and_then(Value::as_str) == Some("speakers");
            let now = if speakers { "speakers" } else { "headphones" };
            (mode != now).then(|| ("mode", mode.into()))
        }
        "immersion" | "distance" => Some((key, (number(value)? as i64).into())),
        "gain" => {
            let mut gains = gains;
            gains.insert(text(a, "speaker").into(), number(value)?.into());
            Some(("channel_gains", gains.into()))
        }
        "reset_gains" => {
            let heard = |v: &Value| pyfmt::float_of(v).is_some_and(|v| v.abs() >= 0.05);
            let none = || SPEAKERS.iter().map(|s| (s.to_string(), 0.0.into())).collect::<Dict>();
            gains.values().any(heard).then(|| ("channel_gains", none().into()))
        }
        _ => return Err(format!("spatial: unknown key {key}")),
    };
    let changed = change.is_some();
    if let Some((key, value)) = change {
        state.insert(key.into(), value);
        ctx.save_spatial(channel, &state)?;
    }
    Ok(dict! {"state" => state, "changed" => changed}.into())
}

/// `{channel, sonar_channel, name}` -> `{has_own}`: whether the preset has a
/// tuning that could be forgotten.
fn menu(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let spatial = spatial_channel(a)?;
    let (channel, preset) = (text(a, "sonar_channel"), text(a, "name"));
    let own = !preset.is_empty()
        && (ctx.tunings(spatial).presets.contains_key(&key(channel, preset))
            || ctx.preset_has_tuning(channel, preset));
    Ok(dict! {"has_own" => own}.into())
}

/// `{op: save_preset|save_all|forget, channel, sonar_channel, name}` ->
/// `{state, changed}`
fn tune(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let spatial = spatial_channel(a)?;
    let (channel, preset) = (text(a, "sonar_channel"), text(a, "name"));
    let now = tuning(&ctx.spatial(spatial));
    let mut tunings = ctx.tunings(spatial);
    let mut changed = false;
    match text(a, "op") {
        "save_preset" | "forget" if preset.is_empty() => {}
        "save_preset" => {
            tunings.presets.insert(key(channel, preset), now.into());
            ctx.save_tunings(spatial, &tunings)?;
        }
        "save_all" => {
            tunings.default = Some(now);
            tunings.presets.retain(|k, _| !k.starts_with(&key(channel, "")));
            ctx.save_tunings(spatial, &tunings)?;
            let end = format!(" {}.json", presets::tag(channel));
            for file in store::files_like(&ctx.config.join("sonar_presets"), &end) {
                let file = file.file_name().unwrap_or_default().to_string_lossy();
                ctx.remove_preset_tuning(channel, file.strip_suffix(&end).unwrap_or(&file));
            }
        }
        "forget" => {
            tunings.presets.shift_remove(&key(channel, preset));
            ctx.save_tunings(spatial, &tunings)?;
            ctx.remove_preset_tuning(channel, preset);
            if let Some(default) = tunings.default.filter(|t| !t.is_empty()) {
                changed = ctx.set_tuning(spatial, default);
            }
        }
        op => return Err(format!("spatial: unknown op {op}")),
    }
    Ok(dict! {"state" => ctx.spatial(spatial), "changed" => changed}.into())
}

pub(crate) const CALLS: &[Call] = &[
    Call::with_args("equalizer.spatial.set", set),
    Call::with_args("equalizer.spatial.menu", menu),
    Call::with_args("equalizer.spatial.tuning", tune),
];

#[cfg(test)]
mod tests {
    use super::*;
    use crate::testing::{self, Test};

    fn put(t: &Test, key: &str, value: impl Into<Value>) -> Value {
        let args = dict! {"channel" => "media", "key" => key, "value" => value.into(), "speaker" => "FL"};
        t.call("equalizer.spatial.set", args).unwrap()
    }

    #[test]
    fn settings() {
        let t = testing::ctx();
        put(&t, "gain", 1);
        assert_eq!(put(&t, "immersion", 70.9).get("changed"), &true.into());
        assert_eq!(put(&t, "mode", "headphones").get("changed"), &false.into());
        assert_eq!(
            t.config("sonar_spatial_audio_media.json"),
            "{\n  \"enabled\": true,\n  \"auto\": false,\n  \"mode\": \"headphones\",\n  \"immersion\": 70,\n  \
             \"distance\": 50,\n  \"channel_gains\": {\n    \"FL\": 1.0\n  }\n}"
        );
        assert_eq!(put(&t, "reset_gains", Value::Null).get("changed"), &true.into());
        assert_eq!(put(&t, "reset_gains", Value::Null).get("changed"), &false.into());
        for bad in [
            dict! {"channel" => "chat", "key" => "enabled", "value" => true},
            dict! {"channel" => "game", "key" => "enabled", "value" => 1},
            dict! {"channel" => "game", "key" => "other", "value" => 1},
        ] {
            assert!(t.call("equalizer.spatial.set", bad).is_err());
        }
        assert_eq!(t.config("sonar_spatial_audio.json"), "");
    }

    /// #499: Aux wrote Media's file, which the daemon never reads for Aux.
    #[test]
    fn aux_has_its_own() {
        let t = testing::ctx();
        let shared = r#"{"default": {"immersion": 11}, "presets": {"aux/A": {"immersion": 70}, "media/B": {"immersion": 1}}}"#;
        t.write_config("sonar_spatial_tuning_media.json", shared);
        put(&t, "immersion", 11);
        t.ctx.init_tunings();
        let own = t.ctx.tunings("aux");
        assert_eq!(own.presets.keys().collect::<Vec<_>>(), ["aux/A"]);
        assert_eq!(own.default.unwrap()["immersion"], 50.into());
        assert!(t.ctx.load_preset_tuning("aux", "aux", "A"));
        assert_eq!(t.ctx.spatial("aux")["immersion"], 70.into());
        assert_eq!(t.ctx.spatial("media")["immersion"], 11.into());
        let args = dict! {"channel" => "aux", "key" => "distance", "value" => 80};
        t.call("equalizer.spatial.set", args).unwrap();
        assert!(t.config("sonar_spatial_audio_aux.json").contains("\"distance\": 80"));
    }

    #[test]
    fn tuning_per_preset() {
        let t = testing::ctx();
        t.ctx.init_tunings();
        t.write_config(
            "sonar_presets/Old [Game].json",
            r#"{"parametricEQ": {}, "settings": {"spatial": {"enabled": true, "immersion": 10}}}"#,
        );
        let tune = |op: &str, name: &str| {
            let args = dict! {"op" => op, "channel" => "media", "sonar_channel" => "aux", "name" => name};
            t.call("equalizer.spatial.tuning", args.clone()).unwrap();
            t.call("equalizer.spatial.menu", args).unwrap().get("has_own").truthy()
        };
        let load = |name| t.ctx.load_preset_tuning("media", "aux", name);
        let immersion = || t.ctx.spatial("media")["immersion"].clone();
        put(&t, "immersion", 80);
        assert!(tune("save_preset", "Mine"));
        // Without its own, the default; then the preset's; then the file's.
        assert!(load("Flat") && immersion() == 50.into());
        assert!(!load("Flat"));
        assert!(load("Mine") && immersion() == 80.into());
        assert!(load("Old") && immersion() == 10.into());
        // Forgetting goes back to the default.
        assert!(!tune("forget", "Old") && immersion() == 50.into());
        let file = Value::loads(&t.config("sonar_presets/Old [Game].json")).unwrap();
        assert_eq!(file.get("settings").get("spatial"), &dict! {"enabled" => true}.into());
        put(&t, "immersion", 30);
        t.write_config("sonar_presets/Old [Game].json", r#"{"settings": {"spatial": {"immersion": 10}}}"#);
        assert!(!tune("save_all", "Mine"));
        assert!(!t.config("sonar_presets/Old [Game].json").contains("immersion"));
        assert!(!load("Mine"));
        let odd = dict! {"channel" => "../x", "sonar_channel" => "game", "name" => "a"};
        assert!(t.call("equalizer.spatial.menu", odd).is_err());
    }

    #[test]
    fn python_equality() {
        let v = |s| Value::loads(s).unwrap();
        assert!(same(&v(r#"{"a": 50, "b": [1.0]}"#), &v(r#"{"b": [1], "a": 50.0}"#)));
        assert!(!same(&v(r#"{"a": 50}"#), &v(r#"{"a": 50, "b": null}"#)));
        assert!(!same(&v(r#""1""#), &v("1")));
    }
}
