//! Reading generated files back, to see whether they still say what they
//! would say if written now.

use crate::eq::{Layout, is_parked, kind_of};
use crate::files::{read_text, write_conf};
use crate::hesuvi::{Gains, gains_segment};
use crate::text::CONF_VERSION;
use crate::{EqBand, EqState, Env};
use asm_base::Value;
use regex::Regex;
use std::path::Path;
use std::sync::LazyLock;

macro_rules! re {
    ($name:ident, $re:literal) => {
        static $name: LazyLock<Regex> = LazyLock::new(|| Regex::new($re).expect("a valid regex"));
    };
}
re!(PLUGIN, r"plugin\s*=\s*(\S+)");
re!(VERSION, r"(?m)^\s*#\s*ASM-CONF-VERSION:\s*([0-9]+)\s*$");
re!(SPATIAL, r"Immersion:\s*([0-9]+)%\s*\|\s*Distance:\s*([0-9]+)%");
re!(BOOST, r"Boost:\s*([0-9.]+)\s*dB");
re!(GAINS, r"(?m)Gains:\s*([^\n|]*?)\s*(?:\||$)");
re!(PLAYBACK, r"(?s)playback\.props\s*=\s*\{(.*?)\n\s*\}");
re!(PASSIVE, r"(?m)^(\s*)node\.passive(\s*)=");
re!(TARGET, r#"(?m)^\s*(?:node\.target|target\.object)\s*=\s*"([^"]+)""#);
re!(BIQUAD, r"\{\s*type\s*=\s*builtin\s+name\s*=\s*(\S+)\s+label\s*=\s*(bq_\w+)\s+control\s*=\s*\{\s*Freq\s*=\s*(-?[0-9.]+)\s+Q\s*=\s*(-?[0-9.]+)\s+Gain\s*=\s*(-?[0-9.]+)\s*\}");
re!(CHANNELS, r"audio\.channels\s*=\s*([0-9]+)");
re!(POSITION, r"audio\.position\s*=\s*\[\s*([^\]]+?)\s*\]");

pub fn target_lines(target: &str) -> String {
    format!(
        "        node.target         = \"{target}\"\n        target.object       = \"{target}\"\n"
    )
}

/// The output a file names.
pub fn written_target(path: &Path) -> Option<String> {
    Some(TARGET.captures(&read_text(path).ok()?)?[1].to_string())
}

pub fn written_layout(path: &Path) -> Option<Layout> {
    let text = read_text(path).ok()?;
    let position: Vec<_> = POSITION.captures(&text)?.get(1)?.as_str().split_whitespace().collect();
    Some(Layout::new(CHANNELS.captures(&text)?[1].parse().ok()?, &position.join(" ")))
}

/// A LADSPA plugin named without its path (#100).
pub fn has_bare_ladspa(text: &str) -> bool {
    text.lines()
        .filter(|l| !l.trim_start().starts_with('#'))
        .filter_map(|l| PLUGIN.captures(l))
        .any(|c| !c[1].starts_with('/'))
}

pub fn has_version(text: &str) -> bool {
    VERSION.is_match(text)
}

pub fn is_outdated(text: &str) -> bool {
    VERSION.captures(text).is_none_or(|c| c[1].parse() != Ok(CONF_VERSION))
}

pub fn gain_drift(text: &str, gains: &Gains) -> bool {
    let now = gains_segment(gains);
    match GAINS.captures(text) {
        None => !now.is_empty(),
        Some(c) => now != format!("  |  Gains: {}", &c[1]),
    }
}

pub fn spatial_drift(text: &str, immersion: i64, distance: i64) -> bool {
    SPATIAL
        .captures(text)
        .is_none_or(|c| c[1].parse() != Ok(immersion) || c[2].parse() != Ok(distance))
}

pub fn boost_drift(text: &str, boost: f64) -> bool {
    let written = BOOST.captures(text).map_or(Ok(0.0), |c| c[1].parse::<f64>());
    !written.is_ok_and(|w| (w - boost).abs() <= 0.01)
}

/// A file that passes the sound through without a filter.
pub fn is_flat_bypass(text: &str) -> bool {
    text.contains("label = copy") && !text.contains("label = bq_")
}

/// The curve a file was made for, from its filters; None without any. The
/// boost is not among them: its filter includes the headroom.
pub fn recover_eq(text: &str) -> Option<EqState> {
    if !text.contains("filter.graph") {
        return None;
    }
    let (mut bands, mut macros, mut any) = (Vec::new(), [0.0; 3], false);
    for c in BIQUAD.captures_iter(text) {
        let number = |i: usize| c[i].parse::<f64>().ok();
        let (name, freq, q, gain) = (&c[1], number(3)?, number(4)?, number(5)?);
        if let Some(which) = name.strip_prefix("macro_") {
            any = true;
            if let Some(i) = ["basses", "voix", "aigus"].iter().position(|m| *m == which) {
                macros[i] = gain;
            }
        } else if name.strip_prefix("bq").is_some_and(|n| n.parse::<u32>().is_ok()) {
            any = true;
            let band = EqBand { freq, gain, q, kind: kind_of(&c[2]).into(), enabled: true };
            if !is_parked(&band) {
                bands.push(band);
            }
        }
    }
    let [basses_db, voix_db, aigus_db] = macros;
    any.then_some(EqState { bands, basses_db, voix_db, aigus_db, boost_db: 0.0, smart_volume: Value::Null })
}

/// Puts the target lines back into an otherwise current file written while
/// the output was not known. None when they are not what is missing.
pub fn restore_target(text: &str, channel: &str, target: &str) -> Option<String> {
    let anchor = format!("        node.name           = \"effect_output.sonar-{channel}-eq\"\n");
    if target.is_empty() || text.contains("node.target") || !text.contains(&anchor) {
        return None;
    }
    Some(text.replacen(&anchor, &format!("{anchor}{}", target_lines(target)), 1))
}

impl Env {
    /// Whether the speakers / levels modes the file was made for changed.
    pub(crate) fn speakers_drift(&self, text: &str, channel: &str) -> bool {
        let header = text.lines().find(|l| l.starts_with("# HeSuVi 7.1 Virtual Surround"));
        let has = |name| header.unwrap_or_default().split('|').any(|s| s.trim() == name);
        has("Speakers") != self.speaker_mode_gains(channel).is_some()
            || has("Levels") != self.passthrough_level_gains(channel).is_some()
    }
}

/// The files that must keep their output running while silent (#223).
pub const PAUSE_ON_IDLE: [&str; 5] = [
    "sonar-game-eq.conf",
    "sonar-media-eq.conf",
    "sonar-chat-eq.conf",
    "sink-virtual-surround-7.1-hesuvi.conf",
    "sink-virtual-surround-7.1-hesuvi-media.conf",
];

/// Adds `node.pause-on-idle = false` under `node.passive` to a file written
/// before it was there; true when the file was changed.
pub fn ensure_pause_on_idle(path: &Path) -> bool {
    let known = path.file_name().and_then(|n| n.to_str()).is_some_and(|n| PAUSE_ON_IDLE.contains(&n));
    let Some(text) = known.then(|| read_text(path).ok()).flatten() else { return false };
    match with_pause_on_idle(&text) {
        Some(new) => write_conf(path, &new)
            .inspect_err(|e| log::warn!("Could not repair {}: {e}", path.display()))
            .is_ok(),
        None => false,
    }
}

fn with_pause_on_idle(text: &str) -> Option<String> {
    const KEY: &str = "node.pause-on-idle";
    let block = PLAYBACK.captures(text)?.get(1)?;
    if block.as_str().contains(KEY) {
        return None;
    }
    let passive = PASSIVE.captures(block.as_str())?;
    let (indent, gap) = (passive.get(1)?.as_str(), passive.get(2)?.as_str());
    // Keep the = signs in one column.
    let width = ("node.passive".len() + gap.chars().count()).max(KEY.len());
    let pad = if width == KEY.len() && "node.passive".len() + gap.chars().count() < width { " " } else { "" };
    let line = format!("{indent}{KEY:width$}{pad}= false\n");
    let from = block.start() + passive.get(0)?.start();
    let at = from + text[from..].find('\n')? + 1;
    Some(format!("{}{line}{}", &text[..at], &text[at..]))
}
