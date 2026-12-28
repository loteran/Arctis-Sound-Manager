//! The DualSense as a sound card: speaker (or its headphone jack) on the
//! first two channels, the vibration motors on the other two.

use crate::{Result, Sink, Tools, is_device, volume_flat};
use asm_base::{Dict, Value, dict, pyfmt};
use std::ops::Range;
use std::path::PathBuf;

const SONY: i64 = 0x054c;
/// DualSense, DualSense Edge.
const PRODUCTS: [i64; 2] = [0x0ce6, 0x0df2];

/// What of the controller has a level of its own.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum GamepadPart {
    /// The speaker, or the jack once something is plugged in.
    Speaker,
    Haptics,
    /// Under a card profile that does not show the four channels.
    All,
}

impl GamepadPart {
    pub fn name(self) -> &'static str {
        match self {
            GamepadPart::Speaker => "speaker",
            GamepadPart::Haptics => "haptics",
            GamepadPart::All => "all",
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct GamepadLevel {
    pub part: GamepadPart,
    pub percent: i64,
    pub muted: bool,
}

/// By its USB id: DS5Dongle and WirePlumber's rules rename the node.
pub fn is_gamepad(s: &Sink) -> bool {
    is_device(s, SONY, Some(&PRODUCTS))
}

/// The controller's sink, the one with all four channels first.
pub fn gamepad_sink(sinks: &[Sink]) -> Option<&Sink> {
    let mut pads = sinks.iter().filter(|s| is_gamepad(s));
    let first = pads.next()?;
    Some([first].into_iter().chain(pads).find(|s| s.volume.len() == 4).unwrap_or(first))
}

/// The name of the controller's sink, when the stream itself asks for it. A
/// game does for the sounds of the controller; its others go elsewhere.
pub fn asks_for_gamepad<'a>(props: &Dict, sinks: &'a [Sink]) -> Option<&'a str> {
    let target = ["target.object", "node.target"].iter().filter_map(|k| props.get(*k)).find(|v| v.truthy())?;
    let target = pyfmt::str(target);
    // PulseAudio clients may name it by its number.
    let is_target = |s: &&Sink| s.name == target || s.prop("node.name") == target || s.index.to_string() == target;
    sinks.iter().filter(|s| is_gamepad(s)).find(is_target).map(|s| s.name.as_str())
}

fn parts(s: &Sink) -> Vec<(GamepadPart, Range<usize>)> {
    match s.volume.len() {
        4 => vec![(GamepadPart::Speaker, 0..2), (GamepadPart::Haptics, 2..4)],
        n => vec![(GamepadPart::All, 0..n)],
    }
}

fn percent(v: f64) -> i64 {
    pyfmt::round_even(v * 100.0) as i64
}

fn saved_level(saved: &Dict, part: GamepadPart) -> Option<(i64, bool)> {
    let level = saved.get(part.name())?;
    Some((pyfmt::int_of(level.get("volume"))?.clamp(0, 100), level.get("muted").truthy()))
}

/// The levels on the sink. A muted part is silent there and has its volume in
/// `saved`; one that is heard again was changed by somebody else.
pub fn gamepad_levels(s: &Sink, saved: &Dict) -> Vec<GamepadLevel> {
    let level = |(part, channels): (GamepadPart, Range<usize>)| {
        let now = percent(volume_flat(&s.volume[channels]));
        match saved_level(saved, part) {
            Some((percent, true)) if now == 0 => GamepadLevel { part, percent, muted: true },
            _ => GamepadLevel { part, percent: now, muted: false },
        }
    };
    parts(s).into_iter().map(level).collect()
}

/// The sink's channel volumes with `levels` put in; the others stay.
pub fn gamepad_volumes(s: &Sink, levels: &[GamepadLevel]) -> Vec<f64> {
    let mut volumes = s.volume.clone();
    for (part, channels) in parts(s) {
        if let Some(l) = levels.iter().find(|l| l.part == part) {
            volumes[channels].fill(if l.muted { 0.0 } else { l.percent as f64 / 100.0 });
        }
    }
    volumes
}

impl Tools {
    pub fn gamepad_file(&self) -> PathBuf {
        self.config_dir.join("gamepad_volumes.json")
    }

    /// Part -> `{volume, muted}` as last set in ASM.
    pub fn saved_gamepad_levels(&self) -> Dict {
        let text = std::fs::read_to_string(self.gamepad_file()).unwrap_or_default();
        match Value::loads(&text) {
            Ok(Value::Dict(d)) => d,
            _ => Dict::new(),
        }
    }

    /// Gives a controller that has just come back the levels it had: nothing
    /// else remembers them. Returns whether they changed.
    pub fn restore_gamepad(&self, s: &Sink) -> Result<bool> {
        let saved = self.saved_gamepad_levels();
        let level = |(part, _)| {
            let (percent, muted) = saved_level(&saved, part)?;
            Some(GamepadLevel { part, percent, muted })
        };
        let levels: Vec<_> = parts(s).into_iter().filter_map(level).collect();
        let volumes = gamepad_volumes(s, &levels);
        if volumes.iter().zip(&s.volume).all(|(a, b)| (a - b).abs() < 0.005) {
            return Ok(false);
        }
        self.set_sink_volumes(s, &volumes)?;
        log::info!("Controller: levels put back on {}", s.name);
        Ok(true)
    }
}

/// `saved` with `levels` in it.
pub fn gamepad_file_with(mut saved: Dict, levels: &[GamepadLevel]) -> Dict {
    for l in levels {
        saved.insert(l.part.name().into(), dict! {"volume" => l.percent.clamp(0, 100), "muted" => l.muted}.into());
    }
    saved
}

#[cfg(test)]
mod tests {
    use super::*;

    fn pad(volume: &[f64]) -> Sink {
        Sink {
            index: 10065,
            name: "ds5_dongle_sink".into(),
            props: dict! {"device.vendor.id" => "0x054c", "device.product.id" => "0x0ce6"},
            volume: volume.into(),
            ..Sink::default()
        }
    }

    #[test]
    fn known_by_its_usb_id() {
        let mut edge = pad(&[1.0; 4]);
        edge.props.insert("device.product.id".into(), "0x0df2".into());
        assert!(is_gamepad(&pad(&[1.0; 4])) && is_gamepad(&edge));
        // A Sony headset is none.
        edge.props.insert("device.product.id".into(), "0x0e53".into());
        assert!(!is_gamepad(&edge) && !is_gamepad(&Sink::default()));
        let sinks = [Sink::default(), pad(&[1.0]), pad(&[1.0; 4])];
        assert_eq!(gamepad_sink(&sinks), Some(&sinks[2]));
        assert_eq!(gamepad_sink(&sinks[..2]), Some(&sinks[1]));
        assert_eq!(gamepad_sink(&sinks[..1]), None);
    }

    #[test]
    fn a_stream_that_asks_for_it() {
        let sinks = [pad(&[1.0; 4]), Sink { index: 7, name: "tv".into(), ..Sink::default() }];
        let asks = |props| asks_for_gamepad(&props, &sinks);
        assert_eq!(asks(dict! {"target.object" => "ds5_dongle_sink"}), Some("ds5_dongle_sink"));
        assert_eq!(asks(dict! {"target.object" => "10065"}), Some("ds5_dongle_sink"));
        assert_eq!(asks(dict! {"node.target" => 10065}), Some("ds5_dongle_sink"));
        assert_eq!(asks(dict! {"target.object" => "tv"}), None);
        assert_eq!(asks(Dict::new()), None);
    }

    #[test]
    fn one_pair_leaves_the_other() {
        let s = pad(&[0.5, 0.7, 0.3, 0.4]);
        let speaker = GamepadLevel { part: GamepadPart::Speaker, percent: 20, muted: false };
        assert_eq!(gamepad_volumes(&s, &[speaker]), [0.2, 0.2, 0.3, 0.4]);
        let haptics = GamepadLevel { part: GamepadPart::Haptics, percent: 20, muted: true };
        assert_eq!(gamepad_volumes(&s, &[haptics]), [0.5, 0.7, 0.0, 0.0]);
        let stereo = pad(&[1.0, 1.0]);
        assert_eq!(gamepad_volumes(&stereo, &[speaker]), [1.0, 1.0]);
        let all = GamepadLevel { part: GamepadPart::All, ..speaker };
        assert_eq!(gamepad_volumes(&stereo, &[all]), [0.2, 0.2]);
    }

    #[test]
    fn a_muted_part_keeps_its_volume() {
        let muted = GamepadLevel { part: GamepadPart::Speaker, percent: 60, muted: true };
        let saved = gamepad_file_with(Dict::new(), &[muted]);
        let levels = gamepad_levels(&pad(&[0.0, 0.0, 1.0, 1.0]), &saved);
        assert_eq!(levels, [muted, GamepadLevel { part: GamepadPart::Haptics, percent: 100, muted: false }]);
        // The desktop turned it up again.
        let levels = gamepad_levels(&pad(&[0.3, 0.3, 1.0, 1.0]), &saved);
        assert_eq!((levels[0].percent, levels[0].muted), (30, false));
    }
}
