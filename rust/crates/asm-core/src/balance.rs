//! Separate left and right levels on the headset's outputs.

use asm_base::{Value, pyfmt};
use asm_general::Settings;
use asm_pw::{Result, Sink, Tools};

const TOLERANCE: f64 = 0.01;

/// The (left, right) factors the settings ask for.
pub fn levels(general: &Settings) -> [f64; 2] {
    if !general.get_bool("output_balance_enabled") {
        return [1.0, 1.0];
    }
    ["output_volume_left", "output_volume_right"].map(|name| {
        let percent = match general.get(name) {
            Value::Null => 100,
            v => pyfmt::int_of(&v).unwrap_or(100),
        };
        percent.clamp(0, 100) as f64 / 100.0
    })
}

/// 0 for a left channel, 1 for a right one.
fn side(channel: &str) -> Option<usize> {
    let name = channel.to_lowercase();
    ["left", "right"].iter().position(|s| name.contains(s))
}

/// The sink's channel names; volumes without names have no side.
fn channels(s: &Sink) -> Vec<&str> {
    if s.channels.is_empty() { vec!["mono"; s.volume.len()] } else { s.channels.iter().map(String::as_str).collect() }
}

fn volumes(channels: &[&str], main: f64, factors: [f64; 2]) -> Vec<f64> {
    channels.iter().map(|c| side(c).map_or(main, |i| main * factors[i])).collect()
}

fn max(values: impl IntoIterator<Item = f64>) -> Option<f64> {
    values.into_iter().reduce(f64::max)
}

/// The volume the user set, read off a sink carrying `factors`.
fn main_volume(s: &Sink, factors: [f64; 2]) -> f64 {
    let loudest = max(s.volume.iter().copied()).unwrap_or(0.0);
    let lead = factors[0].max(factors[1]);
    if lead <= 0.0 {
        return loudest;
    }
    let names = channels(s);
    let leading = names.iter().zip(&s.volume).filter(|(c, _)| side(c).is_some_and(|i| factors[i] == lead));
    max(leading.map(|(_, v)| *v)).map_or(loudest, |v| (v / lead).min(1.0))
}

fn is_balanced(s: &Sink, factors: [f64; 2]) -> bool {
    let want = volumes(&channels(s), main_volume(s, factors), factors);
    want.len() == s.volume.len() && want.iter().zip(&s.volume).all(|(w, v)| (w - v).abs() <= TOLERANCE)
}

/// Brings the sinks called `names` to `factors`. They are read with the
/// `current` ones: a changed factor is no changed volume.
pub fn apply(tools: &Tools, names: &[String], factors: [f64; 2], current: Option<[f64; 2]>) -> Result<bool> {
    let ours = |s: &&Sink| names.iter().any(|n| *n == s.name || n == s.prop("node.name"));
    let mut changed = false;
    for s in tools.pulse_sinks()?.iter().filter(ours).filter(|s| !is_balanced(s, factors)) {
        let main = main_volume(s, current.unwrap_or(factors)).clamp(0.0, 1.0);
        tools.set_sink_volumes(s, &volumes(&channels(s), main, factors))?;
        let [left, right] = factors.map(|f| pyfmt::round_even(f * 100.0));
        log::info!("Output balance: {} → left {left}%, right {right}%", s.name);
        changed = true;
    }
    Ok(changed)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn close(a: &[f64], b: &[f64]) -> bool {
        a.len() == b.len() && a.iter().zip(b).all(|(a, b)| (a - b).abs() < 1e-9)
    }

    /// The volume is read with the levels that are on the sink, so swapping
    /// or removing the balance keeps it.
    #[test]
    fn a_changed_balance_keeps_the_volume() {
        let s = Sink {
            volume: vec![0.6, 0.3],
            channels: vec!["front-left".into(), "front-right".into()],
            ..Sink::default()
        };
        let main = main_volume(&s, [1.0, 0.5]);
        assert!(close(&[main], &[0.6]));
        assert!(is_balanced(&s, [1.0, 0.5]) && !is_balanced(&s, [1.0, 1.0]));
        assert!(close(&volumes(&channels(&s), main, [0.5, 1.0]), &[0.3, 0.6]));
        assert!(close(&volumes(&channels(&s), main, [1.0, 1.0]), &[0.6, 0.6]));
    }

    #[test]
    fn channels_without_a_side_carry_the_volume() {
        let s = Sink { volume: vec![0.4], ..Sink::default() };
        assert!(close(&[main_volume(&s, [0.5, 1.0])], &[0.4]));
        assert!(is_balanced(&s, [0.5, 1.0]));
        assert!(close(&[main_volume(&Sink::default(), [1.0, 1.0])], &[0.0]));
    }
}
