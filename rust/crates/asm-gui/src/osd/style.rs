//! What the OSD says: its labels and colours, and where the bar sits.

use asm_base::{Dict, dict};
use std::collections::HashMap;

/// The active theme's colours by key (`BG_CARD` → `#1C2026`).
pub type Palette = HashMap<String, String>;

#[derive(Clone, Debug, Default, PartialEq)]
pub struct Style {
    pub left_label: String,
    pub right_label: String,
    pub left_colors: Vec<String>,
    pub chat_color: String,
    pub text_color: String,
    pub bg_color: String,
    pub border_color: String,
    pub cap_color: String,
    /// The DAC wheel: a level filled from the left, without a centre tick.
    pub fill: bool,
}

/// The channels ChatMix may move, with the colour each has on the bar.
const CHATMIX_COLORS: [(&str, &str); 3] =
    [("game", "COLOR_GAME"), ("media", "COLOR_AUX"), ("aux", "COLOR_AUX2")];

fn color(theme: &Palette, key: &str) -> String {
    theme.get(key).cloned().unwrap_or_else(|| "#000000".into())
}

impl Style {
    /// The ChatMix bar: `channels` against Chat.
    pub fn chatmix(channels: &[String], theme: &Palette, tr: impl Fn(&str) -> String) -> Style {
        let mut shown: Vec<_> =
            CHATMIX_COLORS.iter().filter(|(c, _)| channels.iter().any(|x| x == c)).collect();
        if shown.is_empty() {
            shown.push(&CHATMIX_COLORS[0]);
        }
        Style {
            left_label: shown.iter().map(|(c, _)| tr(c)).collect::<Vec<_>>().join(", "),
            right_label: tr("chat"),
            left_colors: shown.iter().map(|(_, k)| color(theme, k)).collect(),
            chat_color: color(theme, "COLOR_CHAT"),
            text_color: color(theme, "TEXT_SECONDARY"),
            bg_color: color(theme, "BG_CARD"),
            border_color: color(theme, "BORDER"),
            cap_color: color(theme, "TEXT_PRIMARY"),
            fill: false,
        }
    }

    /// The DAC wheel's level in the same frame.
    pub fn master(percent: i64, theme: &Palette, tr: impl Fn(&str) -> String) -> Style {
        Style {
            left_label: tr("dac_wheel"),
            right_label: format!("{percent}%"),
            left_colors: vec![color(theme, "COLOR_MASTER")],
            chat_color: color(theme, "BG_BUTTON"),
            fill: true,
            ..Style::chatmix(&[], theme, tr)
        }
    }

    /// The fields as the GNOME extension takes them.
    pub fn to_dict(&self) -> Dict {
        let mut d = dict! {
            "left_label" => &self.left_label, "right_label" => &self.right_label,
            "left_colors" => self.left_colors.clone(), "chat_color" => &self.chat_color,
            "text_color" => &self.text_color, "bg_color" => &self.bg_color,
            "border_color" => &self.border_color, "cap_color" => &self.cap_color,
        };
        if self.fill {
            d.insert("fill".into(), true.into());
        }
        d
    }
}

/// `#rrggbb` as 0..1 components, black for anything else.
pub fn rgb(hex: &str) -> (f64, f64, f64) {
    let x = hex
        .strip_prefix('#')
        .filter(|h| h.len() == 6)
        .and_then(|h| u32::from_str_radix(h, 16).ok())
        .unwrap_or(0);
    let c = |shift: u32| f64::from(x >> shift & 0xff) / 255.0;
    (c(16), c(8), c(0))
}

/// Python's `round`: half to even.
fn round(f: f64) -> i64 {
    f.round_ties_even() as i64
}

/// Each mix channel's level (0-100); absent while its stream is not running.
pub type Levels = HashMap<&'static str, i64>;

/// The balance between Chat and the channels ChatMix moves.
#[derive(Clone, Debug, PartialEq)]
pub struct Mix {
    /// Those that are there.
    pub channels: Vec<String>,
    /// Their mean level.
    pub level: i64,
    pub chat: i64,
}

impl Mix {
    /// None when either side is missing.
    pub fn of(levels: &Levels, channels: &[String]) -> Option<Mix> {
        let there: Vec<_> =
            channels.iter().filter_map(|c| Some((c.clone(), *levels.get(c.as_str())?))).collect();
        if there.is_empty() {
            return None;
        }
        let mean = there.iter().map(|(_, l)| l).sum::<i64>() as f64 / there.len() as f64;
        let chat = *levels.get("chat")?;
        Some(Mix { channels: there.into_iter().map(|(c, _)| c).collect(), level: round(mean), chat })
    }

    /// 0 is all Game, 100 all Chat.
    pub fn bar_position(&self) -> i64 {
        let (level, chat) = (self.level.clamp(0, 100), self.chat.clamp(0, 100));
        if chat <= level { round(chat as f64 / 2.0) } else { round(100.0 - level as f64 / 2.0) }
    }
}

/// The ChatMix level (0-100) that a stream volume of `volume` stands for.
pub fn volume_to_mix(volume: f64) -> i64 {
    let g = volume.clamp(0.0, 1.0).powi(3);
    round(200.0 * g / (1.0 + g))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn colours() {
        assert_eq!(rgb("#ff0033"), (1.0, 0.0, 0.2));
        assert_eq!(rgb("red"), (0.0, 0.0, 0.0));
        assert_eq!(rgb("#ééé"), (0.0, 0.0, 0.0));
    }
}
