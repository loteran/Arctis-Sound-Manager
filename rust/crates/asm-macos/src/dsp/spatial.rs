//! Spatial Audio: the source's speakers as virtual ones around the head.

use super::convolver::{Convolver, Impulses};
use super::{BLOCK, Block, SAMPLE_RATE, SILENCE, Wav, from_db, peak};
use asm_pwconf::HESUVI_CHANNELS;
use realfft::RealFftPlanner;
use realfft::num_complex::Complex64;
use std::array::from_fn;
use std::f64::consts::PI;
use std::sync::{Arc, OnceLock};

/// How many a 7.1 source has, in the order of [`HESUVI_CHANNELS`]; a stereo
/// one has the first two.
pub const SPEAKERS: usize = HESUVI_CHANNELS.len();

/// The WAV channel of each speaker's impulse to the left and right ear, in
/// HeSuVi's 14-channel layout. LFE has none of its own and takes FC's.
const HESUVI_14: [[usize; 2]; SPEAKERS] =
    [[0, 1], [8, 7], [6, 13], [6, 13], [4, 5], [12, 11], [2, 3], [10, 9]];
/// The 7-channel files are the left half: the right side mirrors it.
const HESUVI_7: [[usize; 2]; SPEAKERS] = [[0, 1], [1, 0], [6, 6], [6, 6], [4, 5], [5, 4], [2, 3], [3, 2]];

/// The impulses of the first `speakers` speakers to the two ears.
pub fn hesuvi_impulses(hrir: &Wav, speakers: usize) -> Result<Impulses, String> {
    let layout = match hrir.channels.len() {
        14.. => HESUVI_14,
        7.. => HESUVI_7,
        n => return Err(format!("a HeSuVi HRIR has 7 or 14 channels, not {n}")),
    };
    if f64::from(hrir.rate) != SAMPLE_RATE {
        return Err(format!("{} Hz, the engine runs at {SAMPLE_RATE}", hrir.rate));
    }
    Ok(Impulses::new(speakers, 2, |i, ear| Some(&hrir.channels[layout[i][ear]])))
}

/// Each speaker's share of the left and right side: ITU-R BS.775 as on
/// Linux, without LFE, scaled by the speakers' levels in dB.
pub fn downmix(speakers: usize, levels_db: &[f64; SPEAKERS]) -> Vec<[f32; 2]> {
    const SIDE: f64 = 0.7071;
    let shares: [[f64; 2]; SPEAKERS] =
        [[1.0, 0.0], [0.0, 1.0], [SIDE; 2], [0.0; 2], [SIDE, 0.0], [0.0, SIDE], [SIDE, 0.0], [0.0, SIDE]];
    let scaled = shares.iter().zip(levels_db).map(|(s, db)| s.map(|s| (s * from_db(*db)) as f32));
    scaled.take(speakers).collect()
}

const PLATE_S: f64 = 2.5;

/// A plate reverb of 2.5 s, damping 0.5, as SWH's on Linux: decaying noise
/// of its own for each ear, higher bands dying out sooner, fading in after a
/// short pre-delay, as loud as the dry sound. Made once.
pub fn plate() -> Arc<Impulses> {
    static PLATE: OnceLock<Arc<Impulses>> = OnceLock::new();
    PLATE
        .get_or_init(|| {
            let ears = [plate_impulse(0x9E37_79B9_7F4A_7C15), plate_impulse(0xD1B5_4A32_D192_ED03)];
            Arc::new(Impulses::new(2, 2, |i, o| (i == o).then_some(&ears[i][..])))
        })
        .clone()
}

pub(super) fn plate_impulse(seed: u64) -> Vec<f32> {
    let taps = (PLATE_S * SAMPLE_RATE) as usize;
    let mut planner = RealFftPlanner::<f64>::new();
    let (forward, inverse) = (planner.plan_fft_forward(taps), planner.plan_fft_inverse(taps));
    let mut random = seed;
    let mut uniform = || {
        random ^= random << 13;
        random ^= random >> 7;
        random ^= random << 17;
        (random >> 11) as f64 / (1u64 << 53) as f64
    };
    // Gaussian noise, by Box and Muller.
    let mut noise: Vec<f64> =
        (0..taps).map(|_| (-2.0 * (1.0 - uniform()).ln()).sqrt() * (2.0 * PI * uniform()).cos()).collect();
    let mut spectrum = forward.make_output_vec();
    let _ = forward.process(&mut noise, &mut spectrum);

    let mut impulse = vec![0.0; taps];
    let mut low = 0.0;
    // Up to which frequency, and how much of the reverb time that lasts at
    // full damping.
    for (high, share) in [(500.0, 1.0), (2000.0, 0.7), (6000.0, 0.4), (SAMPLE_RATE, 0.15)] {
        let mut band: Vec<Complex64> = spectrum.clone();
        for (k, bin) in band.iter_mut().enumerate() {
            let freq = k as f64 * SAMPLE_RATE / taps as f64;
            if !(low..high).contains(&freq) {
                *bin = Complex64::default();
            }
        }
        (band[0].im, band[taps / 2].im) = (0.0, 0.0);
        let mut time = inverse.make_output_vec();
        let _ = inverse.process(&mut band, &mut time);
        let rt60 = PLATE_S * (1.0 - 0.5 * (1.0 - share));
        for (n, (out, s)) in impulse.iter_mut().zip(time).enumerate() {
            let t = n as f64 / SAMPLE_RATE;
            *out += s * (-6.91 * t / rt60).exp();
        }
        low = high;
    }
    for (n, s) in impulse.iter_mut().enumerate() {
        *s *= ((n as f64 / SAMPLE_RATE - 0.008) / 0.012).clamp(0.0, 1.0);
    }
    let energy = impulse.iter().map(|s| s * s).sum::<f64>().sqrt();
    impulse.into_iter().map(|s| (s / energy) as f32).collect()
}

/// How the virtual speakers sound.
#[derive(Clone, Copy, Debug)]
pub struct Levels {
    /// 0 to 100 %: up to 12 dB into the convolution.
    pub immersion: f64,
    /// 0 to 100 %: how much of the reverb replaces the dry sound.
    pub distance: f64,
    pub speakers_db: [f64; SPEAKERS],
    /// The channel's Boost, which the limiter lets through.
    pub boost_db: f64,
}

/// Convolves each speaker with its impulse to each ear, adds the reverb and
/// limits the result to -1 dBFS. The limiter looks one block ahead, so that
/// its gain glides into a peak: a block of latency.
pub struct Spatializer {
    hrir: Convolver,
    gains: [f32; SPEAKERS],
    plate: Option<Convolver>,
    wet: f32,
    limit: f64,
    limiter: f64,
    pending: [Block; 2],
    pending_needed: f64,
}

impl Spatializer {
    pub fn new(impulses: Arc<Impulses>, levels: &Levels) -> Self {
        let immersion = levels.immersion.clamp(0.0, 100.0) / 100.0 * 12.0;
        let wet = levels.distance.clamp(0.0, 100.0) / 100.0;
        Spatializer {
            hrir: Convolver::new(impulses),
            gains: levels.speakers_db.map(|db| from_db(immersion + db) as f32),
            plate: (wet > 0.0).then(|| Convolver::new(plate())),
            wet: wet as f32,
            limit: from_db(-1.0 + levels.boost_db.max(0.0)),
            limiter: 1.0,
            pending: [SILENCE; 2],
            pending_needed: 1.0,
        }
    }

    /// Goes on with the tails `old` was playing, unless the HRIR changed.
    fn carry(&mut self, old: &mut Spatializer) {
        if !self.hrir.carry(&mut old.hrir) {
            return;
        }
        if let (Some(new), Some(old)) = (&mut self.plate, &mut old.plate) {
            new.carry(old);
        }
        (self.limiter, self.pending, self.pending_needed) = (old.limiter, old.pending, old.pending_needed);
    }

    fn process(&mut self, source: &[Block], ears: &mut [Block; 2]) {
        let mut out = [SILENCE; 2];
        self.hrir.process(source, |i| self.gains[i], &mut out);
        if let Some(plate) = &mut self.plate {
            let mut reverb = [SILENCE; 2];
            plate.process(&out, |_| 1.0, &mut reverb);
            for (dry, wet) in out.iter_mut().flatten().zip(reverb.iter().flatten()) {
                *dry += (wet - *dry) * self.wet;
            }
        }
        // The gain at the end of the block played now must suit it and the
        // next one, and rises no faster than the 0.1 s release.
        let peak = peak(&out);
        let needed = if peak > self.limit { self.limit / peak } else { 1.0 };
        let release = (-(BLOCK as f64) / (0.1 * SAMPLE_RATE)).exp();
        let recovered = 1.0 - (1.0 - self.limiter) * release;
        let end = self.pending_needed.min(needed).min(recovered);
        *ears = std::mem::replace(&mut self.pending, out);
        super::ramp(ears, self.limiter, end);
        (self.limiter, self.pending_needed) = (end, needed);
    }
}

/// From the source's speakers to the two ears: Spatial Audio when there is a
/// [`Spatializer`], else the downmix.
///
/// With `auto`, Spatial Audio is for surround sources only. macOS does not
/// say what an app plays, so a source is surround while the speakers beyond
/// the front pair play, and for a while after. It takes some seconds of it:
/// a page that opens a short 8-channel stream to check the browser must not
/// flip the sound (#397). Both run all the time then, so that the
/// convolution has the sound's past when it fades in.
pub struct Renderer {
    downmix: Vec<[f32; 2]>,
    spatializer: Option<Spatializer>,
    auto: Option<Auto>,
}

struct Auto {
    /// Blocks of surround left to wait out.
    hold: u32,
    /// For how many blocks the surround has played.
    run: Option<u32>,
    /// Blocks since it last did.
    quiet: u32,
    /// 0 is the downmix, 1 Spatial Audio.
    weight: f64,
    /// The downmix of the last block: the spatializer is one behind.
    dry: [Block; 2],
}

const fn blocks(seconds: f64) -> u32 {
    (seconds * SAMPLE_RATE / BLOCK as f64) as u32
}

impl Auto {
    const HOLD: u32 = blocks(10.0);
    const ENGAGE: u32 = blocks(10.0);
    const GAP: u32 = blocks(2.0);
    const STEP: f64 = BLOCK as f64 / (0.1 * SAMPLE_RATE);

    /// Follows the surround speakers; the weight at the block's start and end.
    fn follow(&mut self, playing: bool) -> (f64, f64) {
        if playing {
            (self.run, self.quiet) = (Some(self.run.map_or(1, |r| r.saturating_add(1))), 0);
        } else if let Some(run) = self.run {
            self.quiet += 1;
            self.run = (self.quiet <= Self::GAP).then_some(run.saturating_add(1));
        }
        if playing && (self.hold > 0 || self.run >= Some(Self::ENGAGE)) {
            self.hold = Self::HOLD;
        } else {
            self.hold = self.hold.saturating_sub(1);
        }
        let start = self.weight;
        self.weight = if self.hold > 0 { (start + Self::STEP).min(1.0) } else { (start - Self::STEP).max(0.0) };
        (start, self.weight)
    }
}

impl Renderer {
    /// The downmix alone.
    pub fn plain(downmix: Vec<[f32; 2]>) -> Self {
        Renderer { downmix, spatializer: None, auto: None }
    }

    /// Spatial Audio; `auto`: for surround sources only.
    pub fn spatial(downmix: Vec<[f32; 2]>, spatializer: Spatializer, auto: bool) -> Self {
        let auto = auto.then_some(Auto { hold: 0, run: None, quiet: 0, weight: 0.0, dry: [SILENCE; 2] });
        Renderer { downmix, spatializer: Some(spatializer), auto }
    }

    pub fn inputs(&self) -> usize {
        self.downmix.len()
    }

    pub(super) fn carry(&mut self, old: &mut Renderer) {
        if self.inputs() != old.inputs() {
            return;
        }
        if let (Some(new), Some(old)) = (&mut self.spatializer, &mut old.spatializer) {
            new.carry(old);
        }
        if self.auto.is_some() && old.auto.is_some() {
            std::mem::swap(&mut self.auto, &mut old.auto);
        }
    }

    fn mixed(&self, source: &[Block]) -> [Block; 2] {
        from_fn(|side| {
            let mut out = SILENCE;
            for (channel, share) in source.iter().zip(&self.downmix).filter(|(_, s)| s[side] != 0.0) {
                for (o, s) in out.iter_mut().zip(channel) {
                    *o += s * share[side];
                }
            }
            out
        })
    }

    pub(super) fn process(&mut self, source: &[Block], ears: &mut [Block; 2]) {
        let mixed = if self.spatializer.is_none() || self.auto.is_some() { self.mixed(source) } else { [SILENCE; 2] };
        let Some(spatializer) = &mut self.spatializer else {
            *ears = mixed;
            return;
        };
        spatializer.process(source, ears);
        let Some(auto) = &mut self.auto else { return };
        let dry = std::mem::replace(&mut auto.dry, mixed);
        let playing = source.get(2..).is_some_and(|surround| peak(surround) > 1e-5);
        let (start, end) = auto.follow(playing);
        for (wet, dry) in ears.iter_mut().zip(dry) {
            for (i, (wet, dry)) in wet.iter_mut().zip(dry).enumerate() {
                let weight = start + (end - start) * i as f64 / BLOCK as f64;
                *wet = dry + (*wet - dry) * weight as f32;
            }
        }
    }
}
