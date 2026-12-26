//! The last EQ and microphone settings applied, from which a lost or
//! outdated file is written again.

use crate::{EqBand, EqParams, Env, MicroParams, files};
use asm_base::{Dict, Value, dict, pyfmt};

#[derive(Clone, Debug, PartialEq)]
pub struct EqState {
    pub bands: Vec<EqBand>,
    pub basses_db: f64,
    pub voix_db: f64,
    pub aigus_db: f64,
    pub boost_db: f64,
    /// A dict, or Null.
    pub smart_volume: Value,
}

#[derive(Clone, Debug, PartialEq)]
pub struct MicroState {
    pub bands: Vec<EqBand>,
    pub basses_db: f64,
    pub voix_db: f64,
    pub aigus_db: f64,
    pub boost_db: f64,
    pub noise_canceling: Dict,
    pub noise_reduction: Dict,
}

/// `float(d.get(key, default))`; None when it is no number.
fn number(d: &Dict, key: &str, default: f64) -> Option<f64> {
    d.get(key).map_or(Some(default), pyfmt::float_of)
}

fn flag(d: &Dict, key: &str, default: bool) -> bool {
    d.get(key).map_or(default, Value::truthy)
}

fn text(d: &Dict, key: &str, default: &str) -> String {
    d.get(key).map_or_else(|| default.into(), pyfmt::str)
}

pub fn bands_to_json(bands: &[EqBand]) -> Vec<Dict> {
    let band = |b: &EqBand| {
        dict! {"freq" => b.freq, "gain" => b.gain, "q" => b.q, "type" => &b.kind, "enabled" => b.enabled}
    };
    bands.iter().map(band).collect()
}

fn load_bands(d: &Dict) -> Option<Vec<EqBand>> {
    let band = |b: &Value| {
        let b = b.as_dict()?;
        Some(EqBand {
            freq: number(b, "freq", 1000.0)?,
            gain: number(b, "gain", 0.0)?,
            q: number(b, "q", 0.7071)?,
            kind: text(b, "type", "peakingEQ"),
            enabled: flag(b, "enabled", true),
        })
    };
    d.get("bands")?.as_list()?.iter().map(band).collect()
}

/// Null where Python's `x or {}` would take the empty dict.
fn or_empty(v: &Value) -> Value {
    if v.truthy() { v.clone() } else { Dict::new().into() }
}

impl Env {
    pub(crate) fn save_eq_state(&self, channel: &str, p: &EqParams) {
        let state = dict! {
            "bands" => bands_to_json(&p.bands),
            "basses_db" => p.basses_db,
            "voix_db" => p.voix_db,
            "aigus_db" => p.aigus_db,
            "boost_db" => p.boost_db,
            "smart_volume" => p.smart_volume.clone(),
        };
        if let Err(e) = files::write_json(&self.cfg(&format!("sonar_eq_state_{channel}.json")), state) {
            log::warn!("Could not save EQ state of {channel}: {e}");
        }
    }

    /// None when there is none or it is damaged.
    pub fn load_eq_state(&self, channel: &str) -> Option<EqState> {
        let d = files::read_dict(&self.cfg(&format!("sonar_eq_state_{channel}.json")))?;
        Some(EqState {
            bands: load_bands(&d)?,
            basses_db: number(&d, "basses_db", 0.0)?,
            voix_db: number(&d, "voix_db", 0.0)?,
            aigus_db: number(&d, "aigus_db", 0.0)?,
            boost_db: number(&d, "boost_db", 0.0)?,
            smart_volume: d.get("smart_volume").filter(|v| v.as_dict().is_some()).cloned().unwrap_or_default(),
        })
    }

    pub(crate) fn save_micro_state(&self, p: &MicroParams) {
        let state = dict! {
            "bands" => bands_to_json(&p.bands),
            "basses_db" => p.basses_db,
            "voix_db" => p.voix_db,
            "aigus_db" => p.aigus_db,
            "boost_db" => p.boost_db,
            "noise_canceling" => or_empty(&p.noise_canceling),
            "noise_reduction" => or_empty(&p.noise_reduction),
        };
        if let Err(e) = files::write_json(&self.cfg("sonar_micro_state.json"), state) {
            log::warn!("Could not save micro EQ state: {e}");
        }
    }

    /// None when there is none or it is damaged.
    pub fn load_micro_state(&self) -> Option<MicroState> {
        let d = files::read_dict(&self.cfg("sonar_micro_state.json"))?;
        // Absent and null are the same; anything but a dict is damage.
        let sub = |d: &Dict, key: &str| match d.get(key) {
            None | Some(Value::Null) => Some(None),
            Some(Value::Dict(s)) => Some(Some(s.clone())),
            Some(_) => None,
        };
        let noise_canceling = match sub(&d, "noise_canceling")? {
            None => Dict::new(),
            Some(nc) => dict! {
                "enabled" => flag(&nc, "enabled", false),
                "value" => number(&nc, "value", 0.9)?,
                "engine" => text(&nc, "engine", "rnnoise"),
            },
        };
        let saved = sub(&d, "noise_reduction")?.unwrap_or_default();
        let mut noise_reduction = Dict::new();
        for (key, default) in
            [("bgReduction", 0.0), ("impactReduction", 0.0), ("noiseGate", -40.0), ("compressor", 0.0)]
        {
            let s = sub(&saved, key)?.unwrap_or_default();
            let s = dict! {"enabled" => flag(&s, "enabled", false), "value" => number(&s, "value", default)?};
            noise_reduction.insert(key.into(), s.into());
        }
        Some(MicroState {
            bands: load_bands(&d)?,
            basses_db: number(&d, "basses_db", 0.0)?,
            voix_db: number(&d, "voix_db", 0.0)?,
            aigus_db: number(&d, "aigus_db", 0.0)?,
            boost_db: number(&d, "boost_db", 0.0)?,
            noise_canceling,
            noise_reduction,
        })
    }
}
