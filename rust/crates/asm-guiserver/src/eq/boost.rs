//! The settings beside the bands: volume boost, smart volume, the
//! microphone's processing; and the presets of the headset's own equalizer.

use super::{number, text};
use crate::{Answer, Call, Ctx, store};
use asm_base::{Dict, Value, dict};
use std::sync::Arc;

const BOOST: &str = "sonar_boost.json";
const SMART: &str = "sonar_smart_volume.json";
const PROCESSING: &str = "sonar_micro_processing.json";
const CUSTOM: &str = "eq_presets.json";

/// Whether a channel has a boost and smart volume.
pub(super) fn has(channel: &str) -> bool {
    ["game", "media", "aux", "chat"].contains(&channel)
}

impl Ctx {
    fn with_saved(&self, mut state: Dict, file: &str) -> Dict {
        state.extend(store::read_dict(&self.config.join(file)).unwrap_or_default());
        state
    }

    fn update(&self, mut state: Dict, changes: Dict, file: &str) -> Dict {
        state.extend(changes);
        self.save(file, &Value::from(state.clone()).dumps_indent2());
        state
    }

    pub(super) fn boost(&self) -> Dict {
        self.with_saved(dict! {"enabled" => false, "db" => 0.0}, BOOST)
    }

    pub(super) fn update_boost(&self, changes: Dict) -> Dict {
        self.update(self.boost(), changes, BOOST)
    }

    pub(super) fn smart_volume(&self) -> Dict {
        self.with_saved(dict! {"enabled" => false, "level" => 0.0, "loudness" => "balanced"}, SMART)
    }

    pub(super) fn update_smart_volume(&self, changes: Dict) -> Dict {
        self.update(self.smart_volume(), changes, SMART)
    }

    /// The stages of the microphone's processing.
    pub(super) fn processing(&self) -> Dict {
        let stage = |value: f64| dict! {"enabled" => false, "value" => value};
        let mut stages = dict! {
            "noiseCanceling" => dict! {"enabled" => false, "value" => 0.9, "engine" => "rnnoise"},
            "bgReduction" => stage(0.0),
            "impactReduction" => stage(0.0),
            "noiseGate" => dict! {"enabled" => false, "value" => -60.0, "auto" => false},
            "compressor" => stage(0.0),
        };
        for (name, saved) in store::read_dict(&self.config.join(PROCESSING)).into_iter().flatten() {
            match (stages.get_mut(&name), saved) {
                (Some(Value::Dict(stage)), Value::Dict(saved)) => stage.extend(saved),
                (_, saved) => {
                    stages.insert(name, saved);
                }
            }
        }
        stages
    }

    /// Changes (stage, key, value).
    pub(super) fn update_processing(
        &self, changes: impl IntoIterator<Item = (String, String, Value)>,
    ) -> Dict {
        let mut stages = self.processing();
        for (name, key, value) in changes {
            let stage = stages.entry(name).or_insert(Value::Null);
            if stage.as_dict().is_none() {
                *stage = Dict::new().into();
            }
            if let Some(stage) = stage.as_dict_mut() {
                stage.insert(key, value);
            }
        }
        self.save(PROCESSING, &Value::from(stages.clone()).dumps_indent2());
        stages
    }

    fn custom_presets(&self) -> Dict {
        store::read_dict(&self.config.join(CUSTOM)).unwrap_or_default()
    }

    fn save_custom_presets(&self, presets: Dict) -> Answer {
        self.try_save(CUSTOM, &Value::from(presets).dumps_indent2())?;
        Ok(true.into())
    }
}

/// Takes a value of a kind; None for another.
type Read = fn(&Value) -> Option<Value>;

/// The arguments that are there, each as its `Read` takes it.
fn changes(a: &Value, reads: &[(&str, Read)]) -> Result<Dict, String> {
    let given = reads.iter().filter(|(key, _)| !a.get(key).is_null());
    let one = |(key, read): &(&str, Read)| {
        Ok((key.to_string(), read(a.get(key)).ok_or_else(|| format!("{key}: a wrong value"))?))
    };
    given.map(one).collect()
}

fn switch(v: &Value) -> Option<Value> {
    v.as_bool().map(Value::from)
}

fn level(v: &Value) -> Option<Value> {
    v.as_f64().map(Value::from)
}

fn word(v: &Value) -> Option<Value> {
    v.as_str().map(Value::from)
}

/// `{enabled?, db?}` -> the state
fn boost_set(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    Ok(ctx.update_boost(changes(a, &[("enabled", switch), ("db", level)])?).into())
}

/// `{enabled?, level?, loudness?}` -> the state
fn smart_set(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let changes = changes(a, &[("enabled", switch), ("loudness", word), ("level", level)])?;
    Ok(ctx.update_smart_volume(changes).into())
}

/// `{changes: [[stage, key, value], …]}` -> the state
fn micro_set(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let change = |c: &Value| {
        let Some([Value::Str(stage), Value::Str(key), value]) = c.as_list() else {
            return Err("micro: want [stage, field, value]".to_string());
        };
        let value: Value = match key.as_str() {
            "enabled" | "auto" => value.truthy().into(),
            "value" => number(value)?.into(),
            "engine" => value.as_str().unwrap_or_default().into(),
            _ => return Err(format!("micro: unknown field {key}")),
        };
        Ok((stage.clone(), key.clone(), value))
    };
    let changes = a.get("changes").as_list().unwrap_or_default().iter().map(change);
    let changes: Vec<_> = changes.collect::<Result<_, _>>()?;
    Ok(ctx.update_processing(changes).into())
}

/// `{enabled}`
fn passthrough(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let state = Value::from(dict! {"enabled" => a.get("enabled").truthy()});
    ctx.try_save("sonar_output_passthrough.json", &state.dumps())?;
    Ok(true.into())
}

/// `{enabled, channels}`: what a screen share may carry.
fn guard_set(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let channels = a.get("channels").as_list().unwrap_or_default();
    let channels: Vec<&str> = channels.iter().filter_map(Value::as_str).collect();
    let config = asm_streamguard::GuardConfig::new(a.get("enabled").truthy(), &channels);
    if let Err(e) = config.save(&asm_streamguard::config_file(&ctx.home)) {
        log::warn!("could not save the stream guard's settings: {e}");
    }
    Ok(true.into())
}

/// `{enabled}`: a preset for each game.
fn autogame_set(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let path = ctx.game_presets_file();
    let mut config = asm_gamepresets::Config::load(&path);
    config.enabled = a.get("enabled").truthy();
    if let Err(e) = config.save(&path) {
        log::warn!("could not save {}: {e}", path.display());
    }
    Ok(true.into())
}

fn custom_list(ctx: &Arc<Ctx>, _: &Value) -> Answer {
    let presets = ctx.custom_presets().into_iter();
    Ok(presets.map(|(name, bands)| dict! {"name" => name, "bands" => bands}).collect::<Vec<_>>().into())
}

/// `{name, bands}`: the ten bands of the headset's own equalizer.
fn custom_save(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let bands = a.get("bands").as_list().unwrap_or_default().iter();
    let bands: Option<Vec<i64>> = bands.map(Value::as_i64).collect();
    let mut presets = ctx.custom_presets();
    presets.insert(text(a, "name").into(), bands.ok_or("bands: want whole numbers")?.into());
    ctx.save_custom_presets(presets)
}

/// `{name}`
fn custom_delete(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let mut presets = ctx.custom_presets();
    presets.shift_remove(text(a, "name"));
    ctx.save_custom_presets(presets)
}

pub(crate) const CALLS: &[Call] = &[
    Call::with_args("equalizer.boost.set", boost_set),
    Call::with_args("equalizer.smart.set", smart_set),
    Call::with_args("equalizer.micro.set", micro_set),
    Call::with_args("equalizer.output.passthrough", passthrough),
    Call::with_args("equalizer.guard.set", guard_set),
    Call::with_args("equalizer.autogame.set", autogame_set),
    Call::plain("equalizer.custom.list", custom_list),
    Call::with_args("equalizer.custom.save", custom_save),
    Call::with_args("equalizer.custom.delete", custom_delete),
];

#[cfg(test)]
mod tests {
    use super::*;
    use crate::testing;

    #[test]
    fn states() {
        let t = testing::ctx();
        t.call("equalizer.boost.set", dict! {"db" => 3}).unwrap();
        assert_eq!(t.config(BOOST), "{\n  \"enabled\": false,\n  \"db\": 3.0\n}");
        let smart = t.call("equalizer.smart.set", dict! {"enabled" => true, "loudness" => "quiet"});
        assert_eq!(smart, Ok(dict! {"enabled" => true, "level" => 0.0, "loudness" => "quiet"}.into()));
        assert!(t.call("equalizer.boost.set", dict! {"db" => "loud"}).is_err());
        let change = |c: &str| t.call("equalizer.micro.set", dict! {"changes" => vec![Value::loads(c).unwrap()]});
        let state = change(r#"["noiseGate", "value", -40]"#).unwrap();
        assert_eq!(state.get("noiseGate"), &dict! {"enabled" => false, "value" => -40.0, "auto" => false}.into());
        assert!(change(r#"["noiseGate", "other", 1]"#).is_err());
        assert!(change("[1]").is_err());
        t.call("equalizer.output.passthrough", dict! {"enabled" => true}).unwrap();
        assert_eq!(t.config("sonar_output_passthrough.json"), r#"{"enabled": true}"#);
        t.call("equalizer.autogame.set", dict! {"enabled" => true}).unwrap();
        assert!(t.config("game_presets.json").starts_with("{\n  \"enabled\": true"));
        t.call("equalizer.guard.set", dict! {"enabled" => false, "channels" => vec!["chat", "x"]}).unwrap();
        assert!(t.config("stream_guard.json").contains("\"chat\"\n"));
    }

    #[test]
    fn custom_presets() {
        let t = testing::ctx();
        let save = |name: &str, bands: Vec<i64>| {
            t.call("equalizer.custom.save", dict! {"name" => name, "bands" => bands}).unwrap()
        };
        save("Bass", vec![20, 24]);
        save("Two", (0..3).collect());
        t.call("equalizer.custom.delete", dict! {"name" => "Bass"}).unwrap();
        assert_eq!(t.config(CUSTOM), "{\n  \"Two\": [\n    0,\n    1,\n    2\n  ]\n}");
        let list = t.call("equalizer.custom.list", Value::Null);
        assert_eq!(list, Ok(vec![dict! {"name" => "Two", "bands" => vec![0, 1, 2]}].into()));
    }
}
