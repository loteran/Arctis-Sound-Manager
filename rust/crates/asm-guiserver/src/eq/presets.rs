//! The presets of the Sonar channels: bundled ones, the user's own, the
//! community's and synced ones, all files like `Name [Game].json`.

use super::{CHANNELS, boost, channel, named_channel, number, spatial, text};
use crate::{Answer, Call, Ctx, os_error, store};
use asm_base::{Dict, Value, assets, dict, pyfmt};
use asm_pwconf::EqBand;
use indexmap::IndexMap;
use std::path::PathBuf;
use std::sync::Arc;

pub(crate) struct Preset {
    pub path: PathBuf,
    /// "builtin", "custom", "community" or "synced".
    pub origin: &'static str,
}

/// What ends the names of the preset files of a channel.
pub(super) fn tag(channel: &str) -> &'static str {
    match channel.to_lowercase().as_str() {
        "chat" => "[Chat]",
        "micro" | "mic" => "[Mic]",
        _ => "[Game]",
    }
}

// ── reading ─────────────────────────────────────────────────────────────────

/// The preset itself, which imported files have in `data`.
fn payload(file: &Value) -> &Value {
    file.as_dict().and_then(|d| d.get("data")).unwrap_or(file)
}

fn clamped(v: &Value, low: f64, high: f64, default: f64) -> f64 {
    pyfmt::float_of(v).filter(|v| v.is_finite()).map_or(default, |v| v.clamp(low, high))
}

pub(super) fn bands_of(file: &Value) -> Vec<EqBand> {
    let number = |k: &str| {
        let digits = k.strip_prefix("filter").filter(|n| n.bytes().all(|b| b.is_ascii_digit()));
        digits.and_then(|n| n.parse::<u64>().ok())
    };
    let filters = payload(file).get("parametricEQ").as_dict().into_iter().flatten();
    let mut filters: Vec<_> = filters.filter_map(|(k, f)| Some((number(k)?, f))).collect();
    filters.sort_by_key(|(n, _)| *n);
    let band = |(_, f): (u64, &Value)| EqBand {
        freq: clamped(f.get("frequency"), 20.0, 20000.0, 1000.0),
        gain: clamped(f.get("gain"), -12.0, 12.0, 0.0),
        q: clamped(f.get("qFactor"), 0.1, 10.0, 0.707),
        kind: f.get("type").as_str().unwrap_or("peakingEQ").into(),
        enabled: f.as_dict().and_then(|f| f.get("enabled")).is_none_or(Value::truthy),
    };
    filters.into_iter().map(band).collect()
}

/// The bands as the page has them.
fn bands_view(bands: &[EqBand]) -> Vec<Dict> {
    let band = |b: &EqBand| {
        dict! {"freq" => b.freq, "gain" => b.gain, "q" => b.q, "type" => &b.kind, "enabled" => b.enabled}
    };
    bands.iter().map(band).collect()
}

/// The microphone's processing in a preset of Sonar, under our names.
fn processing_of(file: &Value) -> Dict {
    const STAGES: [(&str, &str); 5] = [
        ("noiseCancelingState", "noiseCanceling"),
        ("noiseReductionState", "bgReduction"),
        ("impactNoiseReductionState", "impactReduction"),
        ("noiseGateState", "noiseGate"),
        ("volumeStabilizerState", "compressor"),
    ];
    let preset = payload(file);
    let mut out = Dict::new();
    for (theirs, ours) in STAGES {
        let state = preset.get(theirs);
        if state.as_dict().is_none() {
            continue;
        }
        let mut stage = dict! {"enabled" => state.get("enabled").truthy()};
        let (low, high) = if ours == "noiseGate" { (-60.0, -10.0) } else { (0.0, 1.0) };
        if pyfmt::float_of(state.get("value")).is_some() {
            stage.insert("value".into(), clamped(state.get("value"), low, high, low).into());
        }
        out.insert(ours.into(), stage.into());
    }
    let mut set = |stage: &str, key: &str, value: bool| {
        if let Some(stage) = out.get_mut(stage).and_then(Value::as_dict_mut) {
            stage.insert(key.into(), value.into());
        }
    };
    let auto = preset.get("automaticNoiseGateState");
    if auto.as_dict().is_some() {
        set("noiseGate", "auto", auto.get("enabled").truthy());
    }
    // Noise cancelling does the work of the other two.
    if preset.get("noiseCancelingState").get("enabled").truthy() {
        set("bgReduction", "enabled", false);
        set("impactReduction", "enabled", false);
    }
    out
}

impl Ctx {
    fn own_presets(&self) -> PathBuf {
        self.config.join("sonar_presets")
    }

    pub(super) fn community_presets(&self) -> PathBuf {
        self.config.join("sonar_presets_community")
    }

    /// The presets of a channel by name, in the order they are listed. The
    /// first of the same name counts.
    pub fn presets(&self, channel: &str) -> IndexMap<String, Preset> {
        let end = format!(" {}.json", tag(channel));
        let dirs = [
            (assets::dir("ASM_GUI_PRESETS", "gui/presets"), "builtin"),
            (self.own_presets(), "custom"),
            (self.community_presets(), "community"),
            (self.config.join("sonar_presets_synced"), "synced"),
        ];
        let mut presets = IndexMap::new();
        for (dir, origin) in dirs {
            for path in store::files_like(&dir, &end) {
                let file = path.file_name().unwrap_or_default().to_string_lossy();
                let name = pyfmt::strip(file.strip_suffix(&end).unwrap_or(&file)).to_string();
                presets.entry(name).or_insert(Preset { path, origin });
            }
        }
        presets
    }

    /// The file of a preset of the user's.
    pub(super) fn own_preset(&self, channel: &str, name: &str) -> PathBuf {
        // A slash that looks the same but is none.
        let name = name.replace('/', "∕").replace('\0', "");
        self.own_presets().join(format!("{name} {}.json", tag(channel)))
    }

    fn is_own_preset(&self, channel: &str, name: &str) -> bool {
        self.own_preset(channel, name).exists()
    }

    /// The bands of the active preset, or of the first there is.
    pub(super) fn active_bands(&self, channel: &str) -> Vec<EqBand> {
        let presets = self.presets(channel);
        let preset = presets.get(&self.active_preset(channel)).or_else(|| presets.values().next());
        preset.and_then(|p| store::read(&p.path).ok()).map(|f| bands_of(&f)).unwrap_or_default()
    }

    // ── the active one, favourites, macros ──────────────────────────────────

    pub fn active_preset(&self, channel: &str) -> String {
        store::read_line(&self.config.join(format!(".sonar_preset_{channel}"))).unwrap_or_else(|| "Flat".into())
    }

    pub(super) fn set_active_preset(&self, channel: &str, name: &str) {
        self.save(&format!(".sonar_preset_{channel}"), name);
    }

    pub fn favorites(&self, channel: &str) -> Vec<Value> {
        let saved = store::read(&self.config.join(format!(".sonar_favorites_{channel}.json")));
        saved.unwrap_or_default().as_list().unwrap_or_default().into()
    }

    fn save_favorites(&self, channel: &str, names: Vec<Value>) -> Answer {
        self.try_save(&format!(".sonar_favorites_{channel}.json"), &Value::List(names.clone()).dumps())?;
        Ok(self.favorites_view(channel, names).into())
    }

    fn favorites_view(&self, channel: &str, names: Vec<Value>) -> Vec<Dict> {
        let own = |n: &Value| n.as_str().is_some_and(|n| !n.is_empty() && self.is_own_preset(channel, n));
        names.into_iter().map(|n| dict! {"custom" => own(&n), "name" => n}).collect()
    }

    /// The bass, voice and treble sliders.
    pub fn macros(&self, channel: &str) -> Dict {
        let saved = store::read_dict(&self.config.join(format!("sonar_macro_{channel}.json")));
        saved.unwrap_or_else(|| macros([0.0; 3]))
    }

    pub(super) fn macro_values(&self, channel: &str) -> [f64; 3] {
        let saved = Value::from(self.macros(channel));
        MACROS.map(|k| pyfmt::float_of(saved.get(k)).unwrap_or(0.0))
    }

    // ── saving ──────────────────────────────────────────────────────────────

    /// What a preset keeps of the channel's other settings.
    fn preset_settings(&self, channel: &str) -> Dict {
        let mut settings = Dict::new();
        if let Some(spatial) = spatial::of_channel(channel) {
            settings.insert("spatial".into(), self.spatial(spatial).into());
        }
        if boost::has(channel) {
            settings.insert("boost".into(), self.boost().into());
            settings.insert("smart_volume".into(), self.smart_volume().into());
        }
        settings
    }

    fn save_own_preset(
        &self, channel: &str, name: &str, bands: &[EqBand], values: [f64; 3], settings: Dict,
    ) -> Result<(), String> {
        let filter = |b: &EqBand| {
            dict! {
                "enabled" => b.enabled, "qFactor" => round(b.q, 4), "frequency" => round(b.freq, 2),
                "gain" => round(b.gain, 4), "type" => &b.kind,
            }
        };
        let filters = bands.iter().enumerate().map(|(i, b)| (format!("filter{}", i + 1), filter(b).into()));
        let mut preset = dict! {
            "parametricEQ" => filters.collect::<Dict>(),
            "macros" => macros(values.map(|v| round(v, 2))),
        };
        if !settings.is_empty() {
            preset.insert("settings".into(), settings.into());
        }
        let path = self.own_preset(channel, name);
        store::write(&path, &store::dumps_indented(&preset.into())).map_err(|e| os_error(&e, &path))
    }

    /// Makes a preset the active one, with everything it brings along; None
    /// when it cannot be read.
    fn load_preset(&self, channel: &str, name: &str) -> Option<Dict> {
        let file = store::read(&self.presets(channel).get(name)?.path).ok()?;
        self.set_active_preset(channel, name);
        let bands = bands_view(&bands_of(&file));
        let mut out = dict! {"ok" => true, "name" => name, "bands" => bands};
        if let Some(spatial) = spatial::of_channel(channel) {
            let changed = self.load_preset_tuning(spatial, channel, name);
            let state = self.spatial(spatial);
            out.insert("spatial".into(), dict! {"changed" => changed, "state" => state}.into());
        }
        let own = file.get("macros").as_dict().filter(|m| !m.is_empty());
        let value = |k: &str| own.and_then(|m| m.get(k)).cloned().unwrap_or_else(|| 0.0.into());
        let macros: Dict = MACROS.iter().map(|k| (k.to_string(), value(k))).collect();
        self.save(&format!("sonar_macro_{channel}.json"), &Value::from(macros.clone()).dumps());
        out.insert("macros".into(), macros.into());
        if boost::has(channel) {
            let settings = file.get("settings");
            if let Some(boost) = settings.get("boost").as_dict().filter(|b| !b.is_empty()) {
                self.update_boost(boost.clone());
            }
            if let Some(smart) = settings.get("smart_volume").as_dict().filter(|s| !s.is_empty()) {
                self.update_smart_volume(smart.clone());
            }
            out.insert("boost".into(), self.boost().into());
            out.insert("smart".into(), self.smart_volume().into());
        }
        let processing = processing_of(&file);
        if channel == "micro" && !processing.is_empty() {
            let changes = processing.into_iter().flat_map(|(stage, values)| {
                let values = values.as_dict().cloned().unwrap_or_default();
                values.into_iter().map(move |(k, v)| (stage.clone(), k, v))
            });
            out.insert("processing".into(), self.update_processing(changes).into());
        }
        Some(out)
    }

    /// Everything a channel's tab shows.
    fn channel_state(&self, channel: &str) -> Dict {
        let active = self.active_preset(channel);
        let file = self.presets(channel).get(&active).and_then(|p| store::read(&p.path).ok());
        let bands = file.map(|f| bands_view(&bands_of(&f))).unwrap_or_default();
        let mut state = dict! {
            "channel" => channel, "active" => active, "bands" => bands, "macros" => self.macros(channel),
            "favs" => self.favorites_view(channel, self.favorites(channel)),
        };
        if let Some(spatial) = spatial::of_channel(channel) {
            state.insert("spatial".into(), self.spatial(spatial).into());
        }
        if boost::has(channel) {
            state.insert("boost".into(), self.boost().into());
            state.insert("smart".into(), self.smart_volume().into());
        }
        if channel == "output" {
            state.insert("passthrough".into(), self.tools.load_output_passthrough().into());
        }
        state
    }

    pub(super) fn channel_states(&self) -> Dict {
        let mut states: Dict =
            CHANNELS.iter().map(|ch| (ch.to_string(), self.channel_state(ch).into())).collect();
        if let Some(micro) = states.get_mut("micro").and_then(Value::as_dict_mut) {
            micro.insert("processing".into(), self.processing().into());
        }
        states
    }
}

const MACROS: [&str; 3] = ["basses", "voix", "aigus"];

fn macros(values: [f64; 3]) -> Dict {
    MACROS.iter().zip(values).map(|(k, v)| (k.to_string(), v.into())).collect()
}

/// `round(x, digits)`
fn round(x: f64, digits: usize) -> f64 {
    if x.is_finite() { format!("{x:.digits$}").parse().unwrap_or(x) } else { x }
}

/// The bands as the page sends them.
pub(super) fn bands_arg(a: &Value) -> Result<Vec<EqBand>, String> {
    let band = |b: &Value| {
        Ok(EqBand {
            freq: number(b.get("freq"))?,
            gain: number(b.get("gain"))?,
            q: number(b.get("q"))?,
            kind: text(b, "type").into(),
            enabled: b.get("enabled").truthy(),
        })
    };
    a.get("bands").as_list().unwrap_or_default().iter().map(band).collect()
}

pub(super) fn macros_arg(a: &Value) -> Result<[f64; 3], String> {
    let [basses, voix, aigus] = MACROS.map(|k| number(a.get(k)));
    Ok([basses?, voix?, aigus?])
}

/// `{channel}`
fn channel_get(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    Ok(ctx.channel_state(channel(a)?).into())
}

/// `{channel}` -> the list to choose from: own, then the community's, then
/// the others.
fn list(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let presets = ctx.presets(channel(a)?);
    let mut entries: Vec<(&str, &String)> = presets.iter().map(|(name, p)| (p.origin, name)).collect();
    // A stable sort: the others keep their order.
    entries.sort_by_key(|(origin, name)| match *origin {
        "custom" => (0, name.as_str()),
        "community" => (1, name.as_str()),
        _ => (2, ""),
    });
    let view = |(origin, name): (&str, &String)| {
        dict! {"name" => name, "origin" => if origin == "synced" { "builtin" } else { origin }}
    };
    Ok(entries.into_iter().map(view).collect::<Vec<_>>().into())
}

/// `{channel, name}`: deletes a preset of the user's or the community's.
fn delete(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let (channel, name) = named_channel(a)?;
    match ctx.presets(channel).get(name) {
        Some(p) if ["custom", "community"].contains(&p.origin) => match std::fs::remove_file(&p.path) {
            Err(e) if e.kind() != std::io::ErrorKind::NotFound => Err(os_error(&e, &p.path)),
            _ => Ok(true.into()),
        },
        _ => Ok(false.into()),
    }
}

/// `{channel, name}`
fn load(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let (channel, name) = named_channel(a)?;
    Ok(ctx.load_preset(channel, name).unwrap_or_else(|| dict! {"ok" => false}).into())
}

/// `{channel, favs}` -> the favourites as shown.
fn favorites(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let channel = channel(a)?;
    let names = a.get("favs").as_list().unwrap_or_default();
    if names.iter().any(|n| n.as_str().is_none()) {
        return Err("favs: a name must be text".into());
    }
    ctx.save_favorites(channel, names.into())
}

/// `{channel, name}`: adds a favourite.
fn star(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let (channel, name) = named_channel(a)?;
    let mut names = ctx.favorites(channel);
    if name.is_empty() || names.iter().any(|n| n.as_str() == Some(name)) {
        return Ok(ctx.favorites_view(channel, names).into());
    }
    names.push(name.into());
    ctx.save_favorites(channel, names)
}

/// `{channel, name}` -> `{favs, active}`: deletes a preset of the user's,
/// also as a favourite.
fn delete_own(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let (channel, name) = named_channel(a)?;
    let _ = std::fs::remove_file(ctx.own_preset(channel, name));
    let mut names = ctx.favorites(channel);
    names.retain(|n| n.as_str() != Some(name));
    let favorites = ctx.save_favorites(channel, names)?;
    if ctx.active_preset(channel) == name {
        ctx.set_active_preset(channel, "Flat");
    }
    Ok(dict! {"favs" => favorites, "active" => ctx.active_preset(channel)}.into())
}

/// `{channel, basses, voix, aigus}`
fn save_macros(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let channel = channel(a)?;
    let values = macros_arg(a)?;
    ctx.try_save(&format!("sonar_macro_{channel}.json"), &Value::from(macros(values)).dumps())?;
    Ok(true.into())
}

/// `{channel, name, bands, macros, quick}` -> `{saved, name, favs}`. `quick`
/// overwrites the active preset, if it is the user's.
fn save(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let (channel, mut name) = named_channel(a)?;
    let active = ctx.active_preset(channel);
    if a.get("quick").truthy() {
        // `name` is the one shown: another may have become active meanwhile,
        // which must not get its bands.
        let same = name.is_empty() || name == active;
        if active.is_empty() || !same || !ctx.is_own_preset(channel, &active) {
            return Ok(dict! {"saved" => false}.into());
        }
        name = &active;
    }
    let [basses, voix, aigus] = a.get("macros").as_list().unwrap_or_default() else {
        return Err("macros: want 3 values".into());
    };
    let macros = [number(basses)?, number(voix)?, number(aigus)?];
    ctx.save_own_preset(channel, name, &bands_arg(a)?, macros, ctx.preset_settings(channel))?;
    ctx.set_active_preset(channel, name);
    let favorites = ctx.favorites_view(channel, ctx.favorites(channel));
    Ok(dict! {"saved" => true, "name" => name, "favs" => favorites}.into())
}

pub(crate) const CALLS: &[Call] = &[
    Call::with_args("equalizer.sonar.channel", channel_get),
    Call::with_args("equalizer.sonar.presets", list),
    Call::with_args("equalizer.sonar.preset_delete", delete),
    Call::with_args("equalizer.sonar.load", load),
    Call::with_args("equalizer.sonar.favorites", favorites),
    Call::with_args("equalizer.sonar.star", star),
    Call::with_args("equalizer.sonar.delete_custom", delete_own),
    Call::with_args("equalizer.sonar.macro", save_macros),
    Call::with_args("equalizer.sonar.save", save),
];

#[cfg(test)]
mod tests {
    use super::*;
    use crate::testing::{self, parity, sorted};

    #[test]
    fn parse_parity() {
        for (i, c) in parity("equalizer").get("parse").as_list().unwrap().iter().enumerate() {
            let bands = Value::from(bands_view(&bands_of(c.get("in"))));
            assert_eq!(sorted(&bands), sorted(c.get("out")), "case {i}");
        }
    }

    #[test]
    fn save_parity() {
        let t = testing::ctx();
        let want = parity("equalizer");
        let want = want.get("save_custom");
        let band = |freq, gain, q, kind: &str, enabled| EqBand { freq, gain, q, kind: kind.into(), enabled };
        let bands = [
            band(100.123456, 3.333333, 0.70711111, "peakingEQ", true),
            band(12000.0, -4.5, 1.0, "highShelving", false),
        ];
        let settings = dict! {"boost" => dict! {"enabled" => true, "db" => 3.0}};
        t.ctx.save_own_preset("chat", "My/Préset", &bands, [1.234, 0.0, -2.0], settings).unwrap();
        let file = want.get("file").as_str().unwrap();
        assert_eq!(t.config(&format!("sonar_presets/{file}")), want.get("text").as_str().unwrap());
    }

    #[test]
    fn state_files_parity() {
        let t = testing::ctx();
        t.call("equalizer.sonar.favorites", dict! {"channel" => "game", "favs" => vec!["Flat", "Ünï"]}).unwrap();
        let macros = dict! {"channel" => "game", "basses" => 1.5, "voix" => 0, "aigus" => -12};
        t.call("equalizer.sonar.macro", macros).unwrap();
        for (name, want) in parity("equalizer").get("files").as_dict().unwrap() {
            assert_eq!(t.config(name), want.as_str().unwrap(), "{name}");
        }
        assert!(t.call("equalizer.sonar.favorites", dict! {"channel" => "../x"}).is_err());
        assert!(t.call("equalizer.sonar.macro", dict! {"channel" => "game", "basses" => "x"}).is_err());
    }

    #[test]
    fn own_presets() {
        let t = testing::ctx();
        let band = dict! {"freq" => 90, "gain" => 4, "q" => 1, "type" => "peakingEQ", "enabled" => true};
        let args = |name: &str, quick| {
            dict! {
                "channel" => "chat", "name" => name, "quick" => quick,
                "bands" => vec![band.clone()], "macros" => vec![1, 0, 0],
            }
        };
        // Nothing of the user's is active.
        assert_eq!(t.call("equalizer.sonar.save", args("", true)), Ok(dict! {"saved" => false}.into()));
        t.call("equalizer.sonar.star", dict! {"channel" => "chat", "name" => "Mine"}).unwrap();
        let saved = t.call("equalizer.sonar.save", args("Mine", false)).unwrap();
        let favorites = vec![dict! {"custom" => true, "name" => "Mine"}];
        assert_eq!(saved, dict! {"saved" => true, "name" => "Mine", "favs" => favorites}.into());
        assert_eq!(t.call("equalizer.sonar.save", args("Other", true)), Ok(dict! {"saved" => false}.into()));
        assert_eq!(t.call("equalizer.sonar.save", args("Mine", true)).unwrap().get("saved"), &true.into());
        let first = t.call("equalizer.sonar.presets", dict! {"channel" => "chat"}).unwrap();
        assert_eq!(first.as_list().unwrap()[0], dict! {"name" => "Mine", "origin" => "custom"}.into());

        let loaded = t.call("equalizer.sonar.load", dict! {"channel" => "chat", "name" => "Mine"}).unwrap();
        assert_eq!(loaded.get("macros"), &macros([1.0, 0.0, 0.0]).into());
        assert_eq!(loaded.get("boost").get("enabled"), &false.into());
        assert_eq!(loaded.as_dict().unwrap().get("spatial"), None);
        let state = t.call("equalizer.sonar.channel", dict! {"channel" => "chat"}).unwrap();
        assert_eq!((state.get("active").as_str(), state.get("bands")), (Some("Mine"), loaded.get("bands")));

        let gone = t.call("equalizer.sonar.delete_custom", dict! {"channel" => "chat", "name" => "Mine"});
        assert_eq!(gone, Ok(dict! {"favs" => Value::List(vec![]), "active" => "Flat"}.into()));
        assert_eq!(
            t.call("equalizer.sonar.load", dict! {"channel" => "chat", "name" => "Mine"}),
            Ok(dict! {"ok" => false}.into())
        );
        // The bundled ones stay.
        let bundled = dict! {"channel" => "game", "name" => "Flat"};
        assert_eq!(t.call("equalizer.sonar.preset_delete", bundled), Ok(false.into()));
    }

    #[test]
    fn microphone_presets() {
        let t = testing::ctx();
        t.write_config(
            "sonar_presets/Voice [Mic].json",
            r#"{"data": {"parametricEQ": {},
            "noiseCancelingState": {"enabled": true, "value": 3}, "noiseReductionState": {"enabled": true},
            "noiseGateState": {"enabled": false, "value": "x"}, "automaticNoiseGateState": {"enabled": true}}}"#,
        );
        let r = t.call("equalizer.sonar.load", dict! {"channel" => "micro", "name" => "Voice"}).unwrap();
        let p = r.get("processing");
        assert_eq!(p.get("noiseCanceling"), &dict! {"enabled" => true, "value" => 1.0, "engine" => "rnnoise"}.into());
        assert_eq!(p.get("bgReduction"), &dict! {"enabled" => false, "value" => 0.0}.into());
        assert_eq!(p.get("noiseGate"), &dict! {"enabled" => false, "value" => -60.0, "auto" => true}.into());
        assert_eq!(&Value::loads(&t.config("sonar_micro_processing.json")).unwrap(), p);
    }
}
