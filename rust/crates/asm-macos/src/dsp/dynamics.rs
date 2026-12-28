//! The noise gate and the compressor. Both follow the level once per block
//! and ramp their gain across it.

use super::{BLOCK, Block, SAMPLE_RATE, from_db, peak, ramp};
use asm_pwconf::CompressorParams;

const SECONDS: f64 = BLOCK as f64 / SAMPLE_RATE;

/// The microphone's noise gate, as SWH's in the Linux chain: open while the
/// level is over the threshold and for a while after.
pub struct Gate {
    threshold: f64,
    gain: f64,
    hold_left: f64,
}

impl Gate {
    const ATTACK_S: f64 = 0.005;
    const HOLD_S: f64 = 0.05;
    const DECAY_S: f64 = 0.1;
    /// -90 dB.
    const FLOOR: f64 = 3.162_277_660_168_379e-5;

    pub fn new(threshold_db: f64) -> Self {
        Gate { threshold: from_db(threshold_db), gain: Self::FLOOR, hold_left: 0.0 }
    }

    pub fn carry(&mut self, old: &Gate) {
        (self.gain, self.hold_left) = (old.gain, old.hold_left);
    }

    pub fn process(&mut self, channels: &mut [Block]) {
        self.hold_left =
            if peak(channels) >= self.threshold { Self::HOLD_S } else { (self.hold_left - SECONDS).max(0.0) };
        let target = if self.hold_left > 0.0 {
            (self.gain + SECONDS / Self::ATTACK_S).min(1.0)
        } else {
            (self.gain - SECONDS / Self::DECAY_S).max(Self::FLOOR)
        };
        ramp(channels, self.gain, target);
        self.gain = target;
    }
}

/// An RMS compressor with a soft knee, like SWH's sc4m. The channels share
/// one detector, so that the stereo image holds.
pub struct Compressor {
    params: CompressorParams,
    /// The level followed, linear.
    envelope: f64,
    gain: f64,
}

impl Compressor {
    pub fn new(params: CompressorParams) -> Self {
        Compressor { params, envelope: 0.0, gain: from_db(params.makeup) }
    }

    /// The same sound goes in: keeps the level, and ramps from the gain.
    pub fn carry(&mut self, old: &Compressor) {
        (self.envelope, self.gain) = (old.envelope, old.gain);
    }

    /// The gain for a level: the knee's curve, then the makeup.
    pub fn gain_db(&self, level_db: f64) -> f64 {
        let CompressorParams { threshold, ratio, makeup, knee, .. } = self.params;
        let over = level_db - threshold;
        let slope = 1.0 / ratio.max(1.0) - 1.0;
        let reduction = if 2.0 * over < -knee {
            0.0
        } else if knee > 0.0 && 2.0 * over.abs() <= knee {
            slope * (over + knee / 2.0).powi(2) / (2.0 * knee)
        } else {
            slope * over
        };
        reduction + makeup
    }

    pub fn process(&mut self, channels: &mut [Block]) {
        // The level of the loudest pair: a stereo source reads as loud on a
        // 7.1 route, whose other speakers are silent, as on a stereo one.
        let frames = BLOCK * channels.len().clamp(1, 2);
        let sum: f64 = channels.iter().flatten().map(|s| f64::from(*s) * f64::from(*s)).sum();
        let rms = (sum / frames as f64).sqrt();
        let tau = if rms > self.envelope { self.params.attack } else { self.params.release };
        self.envelope = rms + (-SECONDS / (tau / 1000.0).max(1e-4)).exp() * (self.envelope - rms);
        let target = from_db(self.gain_db(20.0 * self.envelope.max(1e-9).log10()));
        ramp(channels, self.gain, target);
        self.gain = target;
    }
}
