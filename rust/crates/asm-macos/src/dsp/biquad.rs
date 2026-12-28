//! Biquad filters.

use super::{Block, SAMPLE_RATE};
use asm_pwconf::EqBand;
use std::f64::consts::PI;

/// A normalised filter: b0, b1, b2, a1, a2.
pub type Section = [f64; 5];

/// The Audio EQ Cookbook filter of a band, as PipeWire computes it from its
/// labels. None for a type that is no filter.
pub fn design(band: &EqBand) -> Option<Section> {
    let EqBand { freq, gain, q, kind, .. } = band;
    let a = 10f64.powf(gain / 40.0);
    let (sin, cos) = (2.0 * PI * freq / SAMPLE_RATE).sin_cos();
    let alpha = sin / (2.0 * q);
    let plain = [1.0 + alpha, -2.0 * cos, 1.0 - alpha];
    // A shelf; the high one is the low one mirrored.
    let shelf = |s: f64| {
        let (up, down, root) = (a + 1.0, a - 1.0, 2.0 * a.sqrt() * alpha);
        let b = [
            a * (up - s * down * cos + root), s * 2.0 * a * (down - s * up * cos), a * (up - s * down * cos - root),
        ];
        (b, [up + s * down * cos + root, -s * 2.0 * (down + s * up * cos), up + s * down * cos - root])
    };
    let (b, a) = match kind.as_str() {
        "peakingEQ" => (
            [1.0 + alpha * a, -2.0 * cos, 1.0 - alpha * a],
            [1.0 + alpha / a, -2.0 * cos, 1.0 - alpha / a],
        ),
        "lowPass" => ([(1.0 - cos) / 2.0, 1.0 - cos, (1.0 - cos) / 2.0], plain),
        "highPass" => ([(1.0 + cos) / 2.0, -(1.0 + cos), (1.0 + cos) / 2.0], plain),
        "lowShelving" => shelf(1.0),
        "highShelving" => shelf(-1.0),
        "bandPassPeak0dB" => ([alpha, 0.0, -alpha], plain),
        "bandPassPeakQ" => ([sin / 2.0, 0.0, -sin / 2.0], plain),
        "notchFilter" => ([1.0, -2.0 * cos, 1.0], plain),
        "allPass" => ([1.0 - alpha, -2.0 * cos, 1.0 + alpha], plain),
        _ => return None,
    };
    Some([b[0] / a[0], b[1] / a[0], b[2] / a[0], a[1] / a[0], a[2] / a[0]])
}

/// Filters in a row, on several channels.
pub struct Cascade {
    sections: Vec<Section>,
    /// Two delays per section, channel after channel.
    delays: Vec<[f64; 2]>,
}

impl Cascade {
    pub fn new(sections: Vec<Section>, channels: usize) -> Self {
        Cascade { delays: vec![[0.0; 2]; sections.len() * channels], sections }
    }

    /// Keeps the delays of a cascade of the same shape: its curve changed,
    /// the sound goes on.
    pub fn carry(&mut self, old: &Cascade) {
        if self.sections.len() == old.sections.len() && self.delays.len() == old.delays.len() {
            self.delays.copy_from_slice(&old.delays);
        }
    }

    pub fn process(&mut self, channels: &mut [Block]) {
        if self.sections.is_empty() {
            return;
        }
        for (channel, delays) in channels.iter_mut().zip(self.delays.chunks_exact_mut(self.sections.len())) {
            for ([b0, b1, b2, a1, a2], [z1, z2]) in self.sections.iter().zip(delays) {
                for s in channel.iter_mut() {
                    let x = f64::from(*s);
                    let y = b0 * x + *z1;
                    *z1 = b1 * x - a1 * y + *z2;
                    *z2 = b2 * x - a2 * y;
                    *s = y as f32;
                }
            }
        }
    }
}
