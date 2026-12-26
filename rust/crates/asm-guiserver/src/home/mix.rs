//! Volumes: the ChatMix bar, and the headset's own volume under the left /
//! right balance.

use asm_base::{Value, pyfmt};
use asm_pw::{Sink, volume_flat};

fn round(x: f64) -> i64 {
    pyfmt::round_even(x) as i64
}

pub(crate) fn percent(volume: f64) -> i64 {
    round(volume * 100.0)
}

/// The levels (the channels', the chat's) at a position of the bar, 0 to 100.
pub(crate) fn bar_to_percentages(position: i64) -> (i64, i64) {
    match position.clamp(0, 100) {
        p @ 0..=50 => (100, p * 2),
        p => ((100 - p) * 2, 100),
    }
}

/// Where the bar stands for two levels.
pub(crate) fn percentages_to_bar(channels: i64, chat: i64) -> i64 {
    let (channels, chat) = (channels.clamp(0, 100), chat.clamp(0, 100));
    if chat <= channels { round(chat as f64 / 2.0) } else { round(100.0 - channels as f64 / 2.0) }
}

/// The bar's position for the levels of the channels it moves; None when
/// they or the chat are not running.
pub(crate) fn bar_position(levels: impl Iterator<Item = Option<i64>>, chat: Option<i64>) -> Option<i64> {
    let levels: Vec<i64> = levels.flatten().collect();
    if levels.is_empty() {
        return None;
    }
    let mean = levels.iter().sum::<i64>() as f64 / levels.len() as f64;
    Some(percentages_to_bar(round(mean), chat?))
}

/// The part of the volume that each side gets.
#[derive(Clone, Copy, Debug, PartialEq)]
pub(crate) struct Balance {
    left: f64,
    right: f64,
}

impl Default for Balance {
    fn default() -> Self {
        Balance { left: 1.0, right: 1.0 }
    }
}

impl Balance {
    /// From the general settings.
    pub fn of(general: &Value) -> Balance {
        if general.get("output_balance_enabled").as_bool() != Some(true) {
            return Balance::default();
        }
        let part = |key| {
            pyfmt::int_of(general.get(key)).map_or(1.0, |v| v.clamp(0, 100) as f64 / 100.0)
        };
        Balance { left: part("output_volume_left"), right: part("output_volume_right") }
    }

    /// None for a channel in the middle.
    fn part(&self, channel: &str) -> Option<f64> {
        let channel = channel.to_lowercase();
        if channel.contains("left") {
            Some(self.left)
        } else {
            channel.contains("right").then_some(self.right)
        }
    }

    /// The volume of every channel for a volume of the whole.
    pub fn volumes(&self, sink: &Sink, volume: f64) -> Vec<f64> {
        let one = |i: usize| volume * sink.channels.get(i).and_then(|c| self.part(c)).unwrap_or(1.0);
        (0..sink.volume.len()).map(one).collect()
    }

    /// The volume of the whole: that of the louder side.
    pub fn volume_of(&self, sink: &Sink) -> f64 {
        let lead = self.left.max(self.right);
        let loudest = |v: &mut dyn Iterator<Item = f64>| v.reduce(f64::max);
        let leading = sink.channels.iter().zip(&sink.volume).filter(|(c, _)| self.part(c) == Some(lead));
        match loudest(&mut leading.map(|(_, v)| *v)) {
            Some(v) if lead > 0.0 => (v / lead).min(1.0),
            _ => loudest(&mut sink.volume.iter().copied()).unwrap_or(volume_flat(&[])),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::testing::parity;

    fn ints(v: &Value) -> Vec<i64> {
        v.as_list().unwrap().iter().map(|v| v.as_i64().unwrap()).collect()
    }

    #[test]
    fn chatmix_parity() {
        let parity = parity("home");
        for c in parity.get("to_pct").as_list().unwrap() {
            let [position, channels, chat] = ints(c)[..] else { panic!() };
            assert_eq!(bar_to_percentages(position), (channels, chat), "{position}");
        }
        for c in parity.get("to_pos").as_list().unwrap() {
            let [channels, chat, position] = ints(c)[..] else { panic!() };
            assert_eq!(percentages_to_bar(channels, chat), position, "{channels} {chat}");
        }
        for c in parity.get("bar_pos").as_list().unwrap() {
            let channels = c.get("channels").as_list().unwrap().iter();
            let levels = channels.map(|ch| c.get("levels").get(ch.as_str().unwrap()).as_i64());
            assert_eq!(bar_position(levels, c.get("chat").as_i64()), c.get("pos").as_i64(), "{c:?}");
        }
    }

    #[test]
    fn balance_parity() {
        let near = |a: f64, b: &Value| (a - b.as_f64().unwrap()).abs() < 1e-12;
        for c in parity("home").get("balance").as_list().unwrap() {
            let balance = Balance::of(c.get("general"));
            let factors = c.get("factors").as_list().unwrap();
            assert!(near(balance.left, &factors[0]) && near(balance.right, &factors[1]), "{c:?}");
            for r in c.get("rows").as_list().unwrap() {
                let list = |k| r.get(k).as_list().unwrap().iter();
                let sink = Sink {
                    channels: list("names").map(|n| n.as_str().unwrap().into()).collect(),
                    volume: list("values").map(|v| v.as_f64().unwrap()).collect(),
                    ..Default::default()
                };
                assert!(near(balance.volume_of(&sink), r.get("main")), "{balance:?} {r:?}");
                let volumes = balance.volumes(&sink, 0.6);
                assert_eq!(volumes.len(), list("channels").len());
                assert!(volumes.iter().zip(list("channels")).all(|(a, b)| near(*a, b)), "{balance:?} {r:?}");
            }
        }
    }
}
