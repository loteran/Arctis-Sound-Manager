//! Convolution with long impulse responses, a block at a time.

use super::{BLOCK, Block};
use realfft::num_complex::Complex32;
use realfft::{ComplexToReal, RealFftPlanner, RealToComplex};
use std::sync::Arc;

const WINDOW: usize = 2 * BLOCK;
const BINS: usize = BLOCK + 1;

type Spectrum = [Complex32; BINS];
const ZERO: Spectrum = [Complex32 { re: 0.0, im: 0.0 }; BINS];

/// Impulse responses from each input to each output, cut into blocks and
/// transformed. Costly to make, shared by the convolvers that use them.
pub struct Impulses {
    inputs: usize,
    outputs: usize,
    partitions: usize,
    /// By input, output, partition; None for a pair without impulse.
    filters: Vec<Option<Vec<Spectrum>>>,
}

impl Impulses {
    /// `taps(input, output)` is the impulse of that pair, None for silence.
    pub fn new<'a>(inputs: usize, outputs: usize, taps: impl Fn(usize, usize) -> Option<&'a [f32]>) -> Self {
        let fft = RealFftPlanner::<f32>::new().plan_fft_forward(WINDOW);
        let transform = |taps: &[f32]| {
            let part = |part: &[f32]| {
                let (mut time, mut spectrum) = ([0.0; WINDOW], ZERO);
                time[..part.len()].copy_from_slice(part);
                // Only fails on lengths, which are right here.
                let _ = fft.process(&mut time, &mut spectrum);
                spectrum
            };
            taps.chunks(BLOCK).map(part).collect::<Vec<_>>()
        };
        let pairs = (0..inputs).flat_map(|i| (0..outputs).map(move |o| (i, o)));
        let filters: Vec<_> = pairs.map(|(i, o)| taps(i, o).map(transform)).collect();
        let partitions = filters.iter().flatten().map(Vec::len).max().unwrap_or(0).max(1);
        Impulses { inputs, outputs, partitions, filters }
    }
}

/// Uniformly partitioned overlap-save: per block, one transform for each
/// input and output and a multiply-add over the partitions, whatever the
/// length of the impulses.
pub struct Convolver {
    impulses: Arc<Impulses>,
    /// The spectra of the last inputs, a ring per input.
    history: Vec<Spectrum>,
    head: usize,
    previous: Vec<Block>,
    forward: Arc<dyn RealToComplex<f32>>,
    inverse: Arc<dyn ComplexToReal<f32>>,
    scratch: Vec<Complex32>,
}

impl Convolver {
    pub fn new(impulses: Arc<Impulses>) -> Self {
        let mut planner = RealFftPlanner::new();
        let (forward, inverse) = (planner.plan_fft_forward(WINDOW), planner.plan_fft_inverse(WINDOW));
        let scratch = vec![Complex32::default(); forward.get_scratch_len().max(inverse.get_scratch_len())];
        Convolver {
            history: vec![ZERO; impulses.inputs * impulses.partitions],
            head: 0,
            previous: vec![[0.0; BLOCK]; impulses.inputs],
            impulses,
            forward,
            inverse,
            scratch,
        }
    }

    /// Takes over the sound `old` still has to play, when it convolves with
    /// the same impulses.
    pub fn carry(&mut self, old: &mut Convolver) -> bool {
        let same = Arc::ptr_eq(&self.impulses, &old.impulses);
        if same {
            std::mem::swap(self, old);
        }
        same
    }

    /// The next block of each input, scaled by its gain, to the next block
    /// of each output.
    pub fn process(&mut self, inputs: &[Block], gains: impl Fn(usize) -> f32, outputs: &mut [Block]) {
        let imp = &*self.impulses;
        let n = imp.partitions;
        self.head = (self.head + n - 1) % n;
        for (i, (input, previous)) in inputs.iter().zip(&mut self.previous).enumerate() {
            let mut time = [0.0; WINDOW];
            time[..BLOCK].copy_from_slice(previous);
            let gain = gains(i);
            for (p, s) in previous.iter_mut().zip(input) {
                *p = s * gain;
            }
            time[BLOCK..].copy_from_slice(previous);
            let slot = &mut self.history[i * n + self.head];
            let len = self.forward.get_scratch_len();
            let _ = self.forward.process_with_scratch(&mut time, slot, &mut self.scratch[..len]);
        }
        for (o, output) in outputs.iter_mut().enumerate().take(imp.outputs) {
            let mut sum = ZERO;
            for i in 0..imp.inputs.min(inputs.len()) {
                let Some(filter) = &imp.filters[i * imp.outputs + o] else { continue };
                let ring = &self.history[i * n..(i + 1) * n];
                // The newest block first, once around.
                for (x, h) in ring[self.head..].iter().chain(&ring[..self.head]).zip(filter) {
                    for ((s, x), h) in sum.iter_mut().zip(x).zip(h) {
                        s.re += x.re * h.re - x.im * h.im;
                        s.im += x.re * h.im + x.im * h.re;
                    }
                }
            }
            // A real signal has none there, which the transform insists on.
            (sum[0].im, sum[BLOCK].im) = (0.0, 0.0);
            let mut time = [0.0; WINDOW];
            let len = self.inverse.get_scratch_len();
            let _ = self.inverse.process_with_scratch(&mut sum, &mut time, &mut self.scratch[..len]);
            for (y, t) in output.iter_mut().zip(&time[BLOCK..]) {
                *y = t / WINDOW as f32;
            }
        }
    }
}
