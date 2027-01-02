//! What a card says, the export rate choices, the fader taper. Words that
//! need translating are left to the page: these return their keys.

use crate::export::EXPORT_FPS_CHOICES;
use crate::library::round;
use crate::paths::stem;
use asm_base::{Dict, dict, pyfmt};
use regex::Regex;
use std::path::Path;
use std::sync::LazyLock;

/// The card's title; None when the page should write its word for "Clip".
pub fn clip_title(path: &Path) -> Option<String> {
    static OURS: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(r"^clip_\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}(?:_(.+))?$").expect("valid pattern")
    });
    let stem = stem(path);
    let Some(m) = OURS.captures(&stem) else { return Some(stem) };
    let game = m.get(1)?.as_str().replace('_', " ");
    Some(pyfmt::strip(&game).to_string()).filter(|g| !g.is_empty())
}

pub fn clip_size(bytes: u64) -> String {
    let mb = bytes as f64 / (1024.0 * 1024.0);
    match mb {
        ..1.0 => format!("{:.0} KB", bytes as f64 / 1024.0),
        ..10.0 => format!("{mb:.1} MB"),
        _ => format!("{mb:.0} MB"),
    }
}

/// strftime in local time, now or at a Unix time.
pub(crate) fn local_time(format: &str, at: Option<i64>) -> String {
    let format = std::ffi::CString::new(format).unwrap_or_default();
    let mut out = [0u8; 64];
    // SAFETY: plain libc calls on values we own; strftime is told the
    // buffer's size and returns how much of it is text.
    let n = unsafe {
        let secs = at.unwrap_or_else(|| libc::time(std::ptr::null_mut()));
        let mut tm: libc::tm = std::mem::zeroed();
        libc::localtime_r(&secs, &mut tm);
        libc::strftime(out.as_mut_ptr().cast(), out.len(), format.as_ptr(), &tm)
    };
    String::from_utf8_lossy(&out[..n]).into_owned()
}

/// The second line of a card.
pub fn clip_caption(mtime: f64, size: u64) -> String {
    let when = local_time("%Y-%m-%d %H:%M", Some(mtime.floor() as i64));
    format!("{when}   ·   {}", clip_size(size))
}

/// One export frame-rate choice.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum FpsOption {
    /// Leave the rate alone; it is not known.
    AsRecorded,
    /// Leave the rate alone: this many.
    Original(i64),
    Fps(u32),
}

impl FpsOption {
    /// What the page gets: a literal label, or a key to translate.
    pub fn to_dict(&self) -> Dict {
        match self {
            FpsOption::AsRecorded => dict! {"label" => "", "key" => "clip_fps_source", "value" => 0},
            FpsOption::Original(n) => {
                dict! {"label" => "", "key" => "clip_fps_original", "n" => n.to_string(), "value" => 0}
            }
            FpsOption::Fps(n) => dict! {"label" => format!("{n} fps"), "value" => *n},
        }
    }
}

/// The export rates to offer for a clip recorded at `recorded`, slowest first.
pub fn fps_options(recorded: Option<f64>) -> Vec<FpsOption> {
    let Some(rate) = recorded else {
        let fixed = EXPORT_FPS_CHOICES.map(FpsOption::Fps);
        return std::iter::once(FpsOption::AsRecorded).chain(fixed).collect();
    };
    let n = pyfmt::round_even(rate) as i64;
    let mut out = vec![(rate, FpsOption::Original(n))];
    let others = EXPORT_FPS_CHOICES.iter().filter(|c| **c as i64 != n);
    out.extend(others.map(|c| (*c as f64, FpsOption::Fps(*c))));
    out.sort_by(|a, b| a.0.total_cmp(&b.0));
    out.into_iter().map(|(_, o)| o).collect()
}

/// The linear gain for a fader position 0–100.
pub fn slider_gain(position: i64) -> f64 {
    let p = position.clamp(0, 100) as f64 / 100.0;
    round(p * p, 4)
}

/// The fader position for a gain (inverse of [`slider_gain`]).
pub fn slider_position(gain: f64) -> i64 {
    pyfmt::round_even(100.0 * gain.clamp(0.0, 1.0).sqrt()) as i64
}

/// The right-click menu for `selected` clips: `{name, key, n?, enabled}`;
/// an empty name is a separator.
pub fn context_actions(selected: usize) -> Vec<Dict> {
    let entry = |name: &str, key: &str, enabled: bool| dict! {"name" => name, "key" => key, "enabled" => enabled};
    let folder = entry("folder", "clips_open_folder", true);
    if selected == 0 {
        return vec![folder];
    }
    let one = selected == 1;
    let delete = if one {
        entry("delete", "clips_delete_one_menu", true)
    } else {
        dict! {"name" => "delete", "key" => "clips_delete_many_menu", "n" => selected, "enabled" => true}
    };
    vec![
        entry("open", "clips_open", one),
        entry("rename", "clips_rename_menu", one),
        entry("", "", true),
        delete,
        entry("", "", true),
        folder,
    ]
}
