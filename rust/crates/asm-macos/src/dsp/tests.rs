use super::*;
use asm_base::dict;
use std::array::from_fn;
use std::sync::Arc;

fn state(bands: Vec<EqBand>, macros: [f64; 3], boost_db: f64) -> EqState {
    let [basses_db, voix_db, aigus_db] = macros;
    EqState { bands, basses_db, voix_db, aigus_db, boost_db, smart_volume: Value::Null }
}

/// Runs `blocks` blocks of a sine through `f` and returns the last one's level.
fn level(freq: f64, blocks: usize, mut f: impl FnMut(&mut Block)) -> f64 {
    let mut rms = 0.0;
    for b in 0..blocks {
        let mut x: Block =
            from_fn(|i| (2.0 * std::f64::consts::PI * freq * (b * BLOCK + i) as f64 / SAMPLE_RATE).sin() as f32 * 0.5);
        f(&mut x);
        if b >= blocks / 2 {
            rms += x.iter().map(|s| f64::from(*s).powi(2)).sum::<f64>();
        }
    }
    let n = (blocks - blocks / 2) * BLOCK;
    20.0 * ((rms / n as f64).sqrt() / (0.5 / 2f64.sqrt())).log10()
}

#[test]
fn filters_do_what_their_band_says() {
    let gain = |kind: &str, freq, gain, q, at| {
        let mut c = Cascade::new(vec![design(&band(kind, freq, gain, q)).unwrap()], 1);
        level(at, 400, |x| c.process(std::slice::from_mut(x)))
    };
    let near = |a: f64, b: f64| assert!((a - b).abs() < 0.1, "{a} is not {b}");
    near(gain("peakingEQ", 1000.0, 6.0, 1.0, 1000.0), 6.0);
    near(gain("peakingEQ", 1000.0, 6.0, 4.0, 60.0), 0.0);
    near(gain("lowShelving", 1000.0, -8.0, 0.7071, 50.0), -8.0);
    near(gain("lowShelving", 1000.0, -8.0, 0.7071, 15000.0), 0.0);
    near(gain("highShelving", 1000.0, 5.0, 0.7071, 15000.0), 5.0);
    near(gain("highShelving", 1000.0, 5.0, 0.7071, 50.0), 0.0);
    near(gain("lowPass", 1000.0, 0.0, 0.7071, 1000.0), -3.01);
    near(gain("highPass", 1000.0, 0.0, 0.7071, 1000.0), -3.01);
    near(gain("bandPassPeakQ", 1000.0, 0.0, 2.0, 1000.0), 6.02);
    near(gain("bandPassPeak0dB", 1000.0, 0.0, 2.0, 1000.0), 0.0);
    near(gain("allPass", 1000.0, 0.0, 2.0, 300.0), 0.0);
    assert!(gain("notchFilter", 1000.0, 0.0, 1.0, 1000.0) < -40.0);
    assert_eq!(design(&band("byPass", 1000.0, 0.0, 1.0)), None);
}

#[test]
fn a_playback_channel_keeps_headroom() {
    assert_eq!(playback_filters(&state(vec![], [0.0; 3], 0.0)), (vec![], 1.0));
    let off = EqBand { enabled: false, ..band("peakingEQ", 100.0, 9.0, 1.0) };
    assert_eq!(playback_filters(&state(vec![off], [0.0; 3], 0.0)).0.len(), 0);
    let (sections, gain) = playback_filters(&state(vec![band("peakingEQ", 100.0, 4.0, 1.0)], [0.0, 6.0, 0.0], 2.0));
    assert_eq!(sections.len(), 4);
    assert!((20.0 * gain.log10() - -4.0).abs() < 1e-9, "Boost less the largest gain");
    // What is out of range or no number is brought back.
    let (sections, _) = playback_filters(&state(vec![band("peakingEQ", f64::NAN, 99.0, 0.0)], [0.0; 3], 0.0));
    assert!(sections[0].iter().all(|c| c.is_finite()));
}

#[test]
fn a_changed_curve_does_not_restart_the_sound() {
    let chain = |gain| {
        let s = state(vec![band("lowShelving", 200.0, gain, 0.7)], [0.0; 3], 0.0);
        OutputChain::new(Some(&s), Renderer::plain(downmix(2, &[0.0; SPEAKERS])))
    };
    let mut a = chain(3.0);
    let mut ears = [SILENCE; 2];
    for _ in 0..50 {
        a.process(&mut [[0.5; BLOCK]; 2], &mut ears);
    }
    let before = ears[0][BLOCK - 1];
    let mut b = chain(3.0);
    b.carry(&mut a);
    b.process(&mut [[0.5; BLOCK]; 2], &mut ears);
    assert!((ears[0][0] - before).abs() < 1e-4);
    // Another stream shape is silence, not a wrong mix.
    b.process(&mut [[0.5; BLOCK]; 8], &mut ears);
    assert_eq!(ears, [SILENCE; 2]);
}

#[test]
fn the_compressor_evens_out_levels() {
    let sv = |level: i64| dict! {"enabled" => true, "level" => level, "loudness" => "balanced"}.into();
    assert_eq!(smart_volume(&Value::Null), None);
    let p = smart_volume(&sv(50)).unwrap();
    assert_eq!((p.threshold, p.ratio, p.makeup), (-18.0, 2.5, 4.0));
    let c = Compressor::new(smart_volume(&sv(100)).unwrap());
    assert_eq!((c.gain_db(-60.0), c.gain_db(0.0)), (8.0, 8.0 - 13.5));
    assert!((c.gain_db(-21.0) - c.gain_db(-21.0001)).abs() < 1e-3, "the knee joins up");
    let mut c = Compressor::new(CompressorParams { threshold: -20.0, ratio: 4.0, makeup: 0.0, ..p });
    // -9 dBFS RMS, 11 over: 8.25 come off.
    let out = level(1000.0, 1000, |x| c.process(std::slice::from_mut(x)));
    assert!((out - -8.2).abs() < 0.3, "{out}");
}

#[test]
fn the_gate_closes_on_silence() {
    let mut g = Gate::new(-40.0);
    let mut run = |v: f32, n: usize| {
        let mut x = [v; BLOCK];
        for _ in 0..n {
            x = [v; BLOCK];
            g.process(std::slice::from_mut(&mut x));
        }
        x[BLOCK - 1] / v
    };
    assert!(run(0.001, 5) < 0.001);
    assert!(run(0.1, 3) > 0.95);
    assert!(run(0.001, 5) > 0.95, "held");
    assert!(run(0.001, 40) < 0.001);
}

fn reversed_noise(n: usize, seed: u32) -> Vec<f32> {
    let mut r = seed;
    (0..n)
        .map(|_| {
            r = r.wrapping_mul(1_664_525).wrapping_add(1_013_904_223);
            (r >> 16) as f32 / 65536.0 - 0.5
        })
        .collect()
}

#[test]
fn convolves_as_the_definition_does() {
    let taps = [reversed_noise(700, 1), reversed_noise(300, 2)];
    let input = [reversed_noise(6 * BLOCK, 3), reversed_noise(6 * BLOCK, 4)];
    // Both inputs to the first output, only the second to the other.
    let impulses = Arc::new(Impulses::new(2, 2, |i, o| (o == 0 || i == 1).then_some(&taps[i][..])));
    let mut c = Convolver::new(impulses.clone());
    let mut got = [Vec::new(), Vec::new()];
    for b in 0..6 {
        if b == 3 {
            // A reload in the middle of the sound.
            let mut next = Convolver::new(impulses.clone());
            assert!(next.carry(&mut c));
            c = next;
        }
        let x: [Block; 2] = from_fn(|i| input[i][b * BLOCK..][..BLOCK].try_into().unwrap());
        let mut y = [SILENCE; 2];
        c.process(&x, |i| [1.0, 0.5][i], &mut y);
        for (g, y) in got.iter_mut().zip(y) {
            g.extend(y);
        }
    }
    let plain = |i: usize, n: usize| -> f32 { (0..=n).filter_map(|k| Some(taps[i].get(k)? * input[i][n - k])).sum() };
    for n in 0..6 * BLOCK {
        assert!((got[0][n] - plain(0, n) - 0.5 * plain(1, n)).abs() < 1e-3, "{n}");
        assert!((got[1][n] - 0.5 * plain(1, n)).abs() < 1e-3, "{n}");
    }
    assert!(!Convolver::new(impulses).carry(&mut Convolver::new(Arc::new(Impulses::new(2, 2, |_, _| None)))));
}

/// Each speaker an impulse on its own ears: 14 channels, channel n at tap n.
fn hrir() -> Wav {
    let channel = |n: usize| (0..600).map(|t| if t == n { 0.5 } else { 0.0 }).collect();
    Wav { rate: 48000, channels: (0..14).map(channel).collect() }
}

const LEVELS: Levels = Levels { immersion: 0.0, distance: 0.0, speakers_db: [0.0; SPEAKERS], boost_db: 0.0 };

#[test]
fn speakers_reach_the_right_ears() {
    let impulses = Arc::new(hesuvi_impulses(&hrir(), SPEAKERS).unwrap());
    let at: Vec<[usize; 2]> = (0..SPEAKERS)
        .map(|speaker| {
            let s = Spatializer::new(impulses.clone(), &LEVELS);
            let mut r = Renderer::spatial(downmix(SPEAKERS, &[0.0; SPEAKERS]), s, false);
            let mut x = [SILENCE; SPEAKERS];
            x[speaker][0] = 1.0;
            let mut ears = [SILENCE; 2];
            r.process(&x, &mut ears);
            assert!(peak(&ears) < 1e-6, "a block of latency");
            r.process(&[SILENCE; SPEAKERS], &mut ears);
            ears.map(|e| e.iter().position(|s| (s - 0.5).abs() < 1e-4).unwrap())
        })
        .collect();
    // FL FR FC LFE RL RR SL SR.
    assert_eq!(at, [[0, 1], [8, 7], [6, 13], [6, 13], [4, 5], [12, 11], [2, 3], [10, 9]]);
    assert!(hesuvi_impulses(&Wav { rate: 44100, ..hrir() }, 2).is_err());
    assert!(hesuvi_impulses(&Wav { rate: 48000, channels: vec![vec![]; 2] }, 2).is_err());
}

#[test]
fn the_limiter_holds_its_ceiling() {
    let impulses = Arc::new(hesuvi_impulses(&hrir(), 2).unwrap());
    let s = Spatializer::new(impulses, &Levels { immersion: 100.0, distance: 30.0, ..LEVELS });
    let mut r = Renderer::spatial(downmix(2, &[0.0; SPEAKERS]), s, false);
    let mut ears = [SILENCE; 2];
    let mut top = 0f64;
    for b in 0..200 {
        let v = if b % 20 < 3 { 1.0 } else { 0.05 };
        let x: Block = from_fn(|i| if i % 40 < 20 { v } else { -v });
        r.process(&[x; 2], &mut ears);
        top = top.max(peak(&ears));
    }
    assert!(top <= from_db(-1.0) + 1e-4 && top > 0.5, "{top}");
}

#[test]
fn auto_waits_for_a_real_surround_source() {
    let impulses = Arc::new(hesuvi_impulses(&hrir(), SPEAKERS).unwrap());
    let auto = || Renderer::spatial(downmix(SPEAKERS, &[0.0; SPEAKERS]), Spatializer::new(impulses.clone(), &LEVELS), true);
    let mut r = auto();
    let run = |r: &mut Renderer, seconds: f64, rear: f32| {
        let mut x = [SILENCE; SPEAKERS];
        x[0] = [0.25; BLOCK];
        x[4] = [rear; BLOCK];
        let mut ears = [SILENCE; 2];
        for _ in 0..(seconds * SAMPLE_RATE / BLOCK as f64) as usize {
            r.process(&x, &mut ears);
        }
        // Dry, FL does not reach the right ear.
        ears[1][BLOCK - 1] > 0.05
    };
    assert!(!run(&mut r, 1.0, 0.0));
    assert!(!run(&mut r, 5.0, 0.1), "a short stream");
    assert!(!run(&mut r, 3.0, 0.0) && !run(&mut r, 6.0, 0.1), "starts over after a gap");
    assert!(run(&mut r, 6.0, 0.1));
    assert!(run(&mut r, 8.0, 0.0), "held");
    let mut next = auto();
    next.carry(&mut r);
    assert!(run(&mut next, 0.1, 0.0), "across a reload");
    assert!(!run(&mut next, 4.0, 0.0));
}

#[test]
fn the_downmix_folds_the_surrounds() {
    let m = downmix(8, &[0.0; SPEAKERS]);
    assert_eq!((m[0], m[2], m[3], m[7]), ([1.0, 0.0], [0.7071; 2], [0.0; 2], [0.0, 0.7071]));
    assert_eq!(downmix(2, &[-6.0; SPEAKERS])[0][0], from_db(-6.0) as f32);
}

#[test]
fn the_plate_decays() {
    let p = spatial::plate_impulse(7);
    let energy = |r: std::ops::Range<usize>| p[r].iter().map(|s| f64::from(*s).powi(2)).sum::<f64>();
    assert!((energy(0..p.len()) - 1.0).abs() < 1e-3);
    assert_eq!(energy(0..384), 0.0, "the pre-delay");
    assert!(energy(2400..12000) > 20.0 * energy(60000..69600));
}

#[test]
fn reads_wav_files() {
    let wav = |tag: u16, bits: u16, data: &[u8]| {
        let mut out = b"RIFF\0\0\0\0WAVEjunk\x03\0\0\0abc\0fmt \x10\0\0\0".to_vec();
        for v in [tag, 2] {
            out.extend(v.to_le_bytes());
        }
        out.extend(48000u32.to_le_bytes());
        out.extend([0; 6]);
        out.extend(bits.to_le_bytes());
        out.extend(b"data");
        out.extend((data.len() as u32).to_le_bytes());
        out.extend(data);
        parse_wav(&out)
    };
    let floats: Vec<u8> = [0.5f32, -1.0, 0.25, 0.0].iter().flat_map(|f| f.to_le_bytes()).collect();
    assert_eq!(wav(3, 32, &floats).unwrap().channels, [[0.5, 0.25], [-1.0, 0.0]]);
    assert_eq!(wav(1, 16, &[0, 0x40, 0, 0x80]).unwrap().channels, [[0.5], [-1.0]]);
    assert_eq!(wav(1, 24, &[0, 0, 0x40, 0, 0, 0x80]).unwrap().channels, [[0.5], [-1.0]]);
    assert!(wav(1, 8, &[1, 2]).is_err() && parse_wav(b"RIFF").is_err());
    // The bundled ones.
    for id in ["atmos", "none"] {
        let w = load_wav(&asm_hrir::path(id)).unwrap();
        assert!(hesuvi_impulses(&w, SPEAKERS).is_ok(), "{id}");
    }
}

#[test]
fn the_microphone_stages() {
    let on = |v: f64| Value::from(dict! {"enabled" => true, "value" => v});
    let mut m = MicroState {
        bands: vec![],
        basses_db: 0.0,
        voix_db: 0.0,
        aigus_db: 0.0,
        boost_db: 6.0,
        noise_canceling: Dict::new(),
        noise_reduction: Dict::new(),
    };
    let plain = mic_stages(&m);
    assert_eq!((plain.sections.len(), plain.gate, plain.compressor), (0, None, None));
    assert!((plain.gain - from_db(6.0)).abs() < 1e-12);
    m.noise_reduction = dict! {"bgReduction" => on(0.5), "impactReduction" => on(0.0), "noiseGate" => on(-200.0),
        "compressor" => on(0.5)};
    let all = mic_stages(&m);
    assert_eq!(all.sections, [design(&band("highPass", 190.0, 0.0, 0.7071)).unwrap()]);
    assert_eq!(all.gate, Some(-60.0));
    assert_eq!(all.compressor.map(|c| (c.threshold, c.ratio, c.makeup)), Some((-20.0, 5.0, 5.0)));
    let mut chain = MicChain::new(Some(&m));
    let hum = level(50.0, 300, |x| chain.process(x));
    assert!(hum < -12.0, "{hum}");
}

/// The whole of it, on the largest shape, well within real time.
#[test]
fn is_fast_enough() {
    let impulses = Arc::new(hesuvi_impulses(&load_wav(&asm_hrir::path("atmos")).unwrap(), SPEAKERS).unwrap());
    let s = Spatializer::new(impulses, &Levels { distance: 50.0, ..LEVELS });
    let bands = (0..10).map(|i| band("peakingEQ", 100.0 * f64::from(i + 1), 3.0, 1.0)).collect();
    let r = Renderer::spatial(downmix(SPEAKERS, &[0.0; SPEAKERS]), s, true);
    let mut chain = OutputChain::new(Some(&state(bands, [1.0; 3], 0.0)), r);
    let mut ears = [SILENCE; 2];
    let started = std::time::Instant::now();
    let blocks = 200;
    for _ in 0..blocks {
        chain.process(&mut [[0.1; BLOCK]; SPEAKERS], &mut ears);
    }
    let load = started.elapsed().as_secs_f64() / (f64::from(blocks) * BLOCK as f64 / SAMPLE_RATE);
    println!("{:.1} % of real time", load * 100.0);
    assert!(cfg!(debug_assertions) || load < 0.3, "{load}");
}
