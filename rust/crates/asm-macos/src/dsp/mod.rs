//! The Sonar chains as plain signal processing. macOS has no filter-chain,
//! so the soft EQ runs the same stages itself: the bands, macros and preamp
//! of a channel, Smart Volume, Spatial Audio, and the microphone's stages.
//!
//! Sound moves in blocks of [`BLOCK`] frames, one [`Block`] per channel. A
//! chain is built whole when the settings change and handed to the audio
//! thread, where it takes over what the previous one was hearing
//! ([`OutputChain::carry`]); nothing there allocates.

mod biquad;
mod convolver;
mod dynamics;
mod spatial;
mod wav;

pub use biquad::{Cascade, Section, design};
pub use convolver::{Convolver, Impulses};
pub use dynamics::{Compressor, Gate};
pub use spatial::{Levels, Renderer, SPEAKERS, Spatializer, downmix, hesuvi_impulses, plate};
pub use wav::{Wav, load_wav, parse_wav};

use asm_base::{Dict, Value, pyfmt};
use asm_pwconf::{CompressorParams, EqBand, EqState, MACROS, MicroState, active, headroom_db, smart_volume};

pub const SAMPLE_RATE: f64 = 48000.0;
pub const BLOCK: usize = 256;

/// One channel's samples.
pub type Block = [f32; BLOCK];
pub const SILENCE: Block = [0.0; BLOCK];

pub fn from_db(db: f64) -> f64 {
    10f64.powf(db / 20.0)
}

/// Multiplies by a gain that goes from `from` to `to` across the block, so
/// that it never steps.
fn ramp(channels: &mut [Block], from: f64, to: f64) {
    let step = (to - from) / BLOCK as f64;
    for channel in channels {
        for (i, s) in channel.iter_mut().enumerate() {
            *s *= (from + step * i as f64) as f32;
        }
    }
}

fn peak(channels: &[Block]) -> f64 {
    channels.iter().flatten().fold(0f32, |m, s| m.max(s.abs())).into()
}

fn finite(v: f64, lo: f64, hi: f64, default: f64) -> f64 {
    if v.is_finite() { v.clamp(lo, hi) } else { default }
}

/// The band with its numbers in range, as the filter-chain gets them, and
/// below Nyquist, where the formulas stop making sense.
fn clamped(b: &EqBand) -> EqBand {
    EqBand {
        freq: finite(b.freq, 20.0, 20000.0, 1000.0),
        gain: finite(b.gain, -12.0, 12.0, 0.0),
        q: finite(b.q, 0.1, 10.0, 0.7071),
        kind: b.kind.clone(),
        enabled: true,
    }
}

fn band(kind: &str, freq: f64, gain: f64, q: f64) -> EqBand {
    EqBand { freq, gain, q, kind: kind.into(), enabled: true }
}

/// The filters and gain of a playback channel. A flat one has none: a plain
/// copy, as on Linux. Otherwise the gain takes the largest boost off, so
/// that no band clips a full-scale source, and adds the user's Boost.
pub fn playback_filters(state: &EqState) -> (Vec<Section>, f64) {
    let bands: Vec<_> = active(&state.bands).iter().map(clamped).collect();
    let macros = [state.basses_db, state.voix_db, state.aigus_db].map(|db| finite(db, -12.0, 12.0, 0.0));
    let boost = finite(state.boost_db, 0.0, 12.0, 0.0);
    if bands.is_empty() && macros.iter().all(|m| m.abs() < 0.01) && boost < 0.01 {
        return (Vec::new(), 1.0);
    }
    let gain = from_db(boost - headroom_db(&bands, macros));
    let macros = MACROS.into_iter().zip(macros).map(|((_, freq, q), db)| band("peakingEQ", freq, db, q));
    (bands.into_iter().chain(macros).filter_map(|b| design(&b)).collect(), gain)
}

/// What the microphone goes through.
#[derive(Clone, Debug, Default, PartialEq)]
pub struct MicStages {
    pub sections: Vec<Section>,
    pub gain: f64,
    /// The gate's threshold.
    pub gate: Option<f64>,
    pub compressor: Option<CompressorParams>,
}

/// The stages of the Micro channel, mapped from its settings as in its
/// filter-chain, without noise cancelling. Boost is a plain gain: the
/// microphone gets no headroom.
pub fn mic_stages(state: &MicroState) -> MicStages {
    let stage = |key: &str, default: f64, lo: f64, hi: f64| {
        let s: &Dict = state.noise_reduction.get(key).and_then(Value::as_dict)?;
        let on = s.get("enabled").is_some_and(Value::truthy);
        let value = s.get("value").and_then(pyfmt::float_of).unwrap_or(default);
        on.then(|| finite(value, lo, hi, default))
    };
    let mut bands: Vec<_> = active(&state.bands).iter().map(clamped).collect();
    for ((_, freq, q), db) in MACROS.into_iter().zip([state.basses_db, state.voix_db, state.aigus_db]) {
        let db = finite(db, -12.0, 12.0, 0.0);
        if db.abs() >= 0.01 {
            bands.push(band("peakingEQ", freq, db, q));
        }
    }
    if let Some(v) = stage("bgReduction", 0.0, 0.0, 1.0) {
        bands.push(band("highPass", 30.0 + v * 320.0, 0.0, 0.7071));
    }
    if let Some(v) = stage("impactReduction", 0.0, 0.0, 1.0)
        && v * 12.0 >= 0.01
    {
        bands.push(band("highShelving", 4000.0, -v * 12.0, 0.7071));
    }
    MicStages {
        sections: bands.iter().filter_map(design).collect(),
        gain: from_db(finite(state.boost_db, -12.0, 12.0, 0.0)),
        gate: stage("noiseGate", -40.0, -60.0, -10.0),
        compressor: stage("compressor", 0.0, 0.0, 1.0).map(|v| CompressorParams {
            threshold: -10.0 - v * 20.0,
            ratio: 2.0 + v * 6.0,
            makeup: v * 10.0,
            attack: 10.0,
            release: 150.0,
            knee: 6.0,
        }),
    }
}

/// What the Mac plays, on its way to the headset.
pub struct OutputChain {
    cascade: Cascade,
    gain: f64,
    compressor: Option<Compressor>,
    renderer: Renderer,
}

impl OutputChain {
    /// `state` None is no EQ at all.
    pub fn new(state: Option<&EqState>, renderer: Renderer) -> Self {
        let (sections, gain) = state.map_or((Vec::new(), 1.0), playback_filters);
        OutputChain {
            cascade: Cascade::new(sections, renderer.inputs()),
            gain,
            compressor: state.and_then(|s| smart_volume(&s.smart_volume)).filter(|c| c.makeup > 0.0).map(Compressor::new),
            renderer,
        }
    }

    /// The source channels it takes: 2, or [`SPEAKERS`].
    pub fn inputs(&self) -> usize {
        self.renderer.inputs()
    }

    /// Goes on where `old` was.
    pub fn carry(&mut self, old: &mut OutputChain) {
        self.cascade.carry(&old.cascade);
        if let (Some(new), Some(old)) = (&mut self.compressor, &old.compressor) {
            new.carry(old);
        }
        self.renderer.carry(&mut old.renderer);
    }

    /// Filters `source` in place and writes what the headset plays.
    pub fn process(&mut self, source: &mut [Block], ears: &mut [Block; 2]) {
        if source.len() != self.inputs() {
            *ears = [SILENCE; 2]; // a reload between two stream shapes
            return;
        }
        self.cascade.process(source);
        if self.gain != 1.0 {
            ramp(source, self.gain, self.gain);
        }
        if let Some(c) = &mut self.compressor {
            c.process(source);
        }
        self.renderer.process(source, ears);
    }
}

/// The microphone, on its way to the apps.
pub struct MicChain {
    cascade: Cascade,
    gain: f64,
    gate: Option<Gate>,
    compressor: Option<Compressor>,
}

impl MicChain {
    pub fn new(state: Option<&MicroState>) -> Self {
        let stages = state.map_or(MicStages { gain: 1.0, ..Default::default() }, mic_stages);
        MicChain {
            cascade: Cascade::new(stages.sections, 1),
            gain: stages.gain,
            gate: stages.gate.map(Gate::new),
            compressor: stages.compressor.map(Compressor::new),
        }
    }

    pub fn carry(&mut self, old: &MicChain) {
        self.cascade.carry(&old.cascade);
        if let (Some(new), Some(old)) = (&mut self.gate, &old.gate) {
            new.carry(old);
        }
        if let (Some(new), Some(old)) = (&mut self.compressor, &old.compressor) {
            new.carry(old);
        }
    }

    pub fn process(&mut self, voice: &mut Block) {
        let voice = std::slice::from_mut(voice);
        self.cascade.process(voice);
        if self.gain != 1.0 {
            ramp(voice, self.gain, self.gain);
        }
        if let Some(g) = &mut self.gate {
            g.process(voice);
        }
        if let Some(c) = &mut self.compressor {
            c.process(voice);
        }
    }
}

#[cfg(test)]
mod tests;
