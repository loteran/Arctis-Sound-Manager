//! What changed between two versions of a generated file, when it is only
//! values the running chain can be given.

use asm_base::pyfmt;
use indexmap::IndexMap;
use regex::{Captures, Regex};
use std::sync::LazyLock;

/// Control name -> new value.
pub type Controls = IndexMap<String, f64>;

macro_rules! re {
    ($name:ident, $re:expr) => {
        static $name: LazyLock<Regex> = LazyLock::new(|| Regex::new($re).expect("a valid regex"));
    };
}

re!(BQ_HEADER, r"^\s*\{\s*type\s*=\s*builtin\s+name\s*=\s*(\S+)\s+label\s*=\s*(\S+)\s*$");
re!(
    BQ_CONTROL,
    r"^\s*control\s*=\s*\{\s*Freq\s*=\s*([-0-9.eE]+)\s+Q\s*=\s*([-0-9.eE]+)\s+Gain\s*=\s*([-0-9.eE]+)\s*\}\s*\}\s*$"
);
re!(LADSPA_HEADER, r"^\s*\{\s*type\s*=\s*ladspa\s+name\s*=\s*(\S+)(?:\s|$)");
re!(
    LADSPA_INLINE,
    r"^(\s*\{\s*type\s*=\s*ladspa\s+name\s*=\s*(\S+)\s.*?control\s*=\s*\{)(.*)(\}\s*\}\s*)$"
);
re!(LADSPA_CONTROL, r"^(\s*control\s*=\s*\{)(.*)(\}\s*\}\s*)$");
re!(LADSPA_VALUE, r#""([^"]+)"\s*=\s*([-0-9.eE]+)"#);

re!(
    HESUVI_GAIN,
    r"^(\s*\{ type = builtin  name = ((?:gain|lvl)[0-9A-Za-z_]+)  label = bq_highshelf  control = \{ Freq = \S+  Q = \S+  Gain = )([-0-9.]+)( \} \})$"
);
re!(HESUVI_PLATE, r#"^(\s*\{ type = ladspa  name = (plate_[LR])  .*"Dry/wet mix" = )([-0-9.]+)( \} \})$"#);
re!(
    DOWNMIX_MIXER,
    r"^(\s*\{ type = builtin  label = mixer  name = (dmix[LR])  control = \{ )(.*)( \} \})$"
);
re!(MIXER_GAIN, r#""Gain ([0-9]+)" = ([-0-9.]+)"#);

/// Pairs of lines, None when one text has more.
fn lines<'a>(old: &'a str, new: &'a str) -> Option<impl Iterator<Item = (&'a str, &'a str)>> {
    let (old, new) = (pyfmt::splitlines(old), pyfmt::splitlines(new));
    (old.len() == new.len()).then(|| old.into_iter().zip(new))
}

/// Both lines, when both match.
fn both<'a>(re: &Regex, old: &'a str, new: &'a str) -> Option<(Captures<'a>, Captures<'a>)> {
    Some((re.captures(old)?, re.captures(new)?))
}

/// The changed values of two LADSPA control lists; None when anything else
/// differs.
fn ladspa_diff(old: &str, new: &str) -> Option<Controls> {
    let values = |s| LADSPA_VALUE.captures_iter(s).map(|c| c.extract::<2>().1).collect::<Vec<_>>();
    let rest = |s| LADSPA_VALUE.replace_all(s, "").split_whitespace().map(String::from).collect::<Vec<_>>();
    let (old_values, new_values) = (values(old), values(new));
    if old_values.len() != new_values.len() || rest(old) != rest(new) {
        return None;
    }
    let mut changed = Controls::new();
    for ([name, old], [new_name, new]) in old_values.into_iter().zip(new_values) {
        let (old, new) = (pyfmt::parse_float(old)?, pyfmt::parse_float(new)?);
        if name != new_name {
            return None;
        }
        if old != new {
            changed.insert(name.into(), new);
        }
    }
    Some(changed)
}

/// The changed controls of each filter between two generated EQ files; None
/// when filter-chain must be restarted. `ladspa` includes the controls of
/// LADSPA plugins, and lets comments differ.
pub fn diff_filter_conf(old: &str, new: &str, ladspa: bool) -> Option<IndexMap<String, Controls>> {
    let mut changed: IndexMap<String, Controls> = IndexMap::new();
    // The filter whose controls are on the next line.
    let mut filter: Option<&str> = None;
    let mut plugin: Option<&str> = None;
    for (old, new) in lines(old, new)? {
        let header = BQ_HEADER.captures(old).and_then(|c| c.get(1)).map(|m| m.as_str());
        if old == new {
            if header.is_some() {
                filter = header;
            }
            if let Some(c) = LADSPA_HEADER.captures(old) {
                plugin = c.get(1).map(|m| m.as_str()).filter(|_| !old.contains("control"));
            } else if header.is_some() || LADSPA_CONTROL.is_match(old) || BQ_CONTROL.is_match(old) {
                plugin = None;
            }
            continue;
        }
        if ladspa {
            let comment = |l: &str| l.trim_start().starts_with('#');
            if comment(old) && comment(new) {
                continue;
            }
            if let Some((o, n)) = both(&LADSPA_INLINE, old, new) {
                if o[1] != n[1] || o[4] != n[4] {
                    return None;
                }
                let controls = ladspa_diff(&o[3], &n[3])?;
                if !controls.is_empty() {
                    changed.entry(o[2].into()).or_default().extend(controls);
                }
                continue;
            }
            if let Some(name) = plugin
                && let Some((o, n)) = both(&LADSPA_CONTROL, old, new)
                && !BQ_CONTROL.is_match(old)
            {
                let controls = ladspa_diff(&o[2], &n[2])?;
                if !controls.is_empty() {
                    changed.entry(name.into()).or_default().extend(controls);
                }
                plugin = None;
                continue;
            }
        }
        let (o, n) = both(&BQ_CONTROL, old, new)?;
        let name = filter.take()?;
        let mut controls = Controls::new();
        for (i, control) in (1..).zip(["Freq", "Q", "Gain"]) {
            let (old, new) = (pyfmt::parse_float(&o[i])?, pyfmt::parse_float(&n[i])?);
            if old != new {
                controls.insert(control.into(), new);
            }
        }
        if !controls.is_empty() {
            changed.insert(name.into(), controls);
        }
    }
    Some(changed)
}

/// The controls ("gainFC:Gain", "dmixL:Gain 3", …) that turn a running
/// surround chain from `old` into `new`; None when it must be restarted.
pub fn diff_hesuvi_controls(old: &str, new: &str) -> Option<Controls> {
    const HEADER: &str = "# HeSuVi 7.1 Virtual Surround  |";
    let mut changed = Controls::new();
    for (old, new) in lines(old, new)? {
        if old == new || (old.starts_with(HEADER) && new.starts_with(HEADER)) {
            continue;
        }
        if let Some((o, n)) = both(&DOWNMIX_MIXER, old, new) {
            let gains = |s| MIXER_GAIN.captures_iter(s).map(|c| (c[1].to_string(), c[2].to_string())).collect();
            let old_gains: IndexMap<String, String> = gains(&o[3]);
            let new_gains: IndexMap<String, String> = gains(&n[3]);
            if o[2] != n[2] || old_gains.len() != new_gains.len() {
                return None;
            }
            for (input, gain) in &new_gains {
                let gain = pyfmt::parse_float(gain)?;
                if gain != pyfmt::parse_float(old_gains.get(input)?)? {
                    changed.insert(format!("{}:Gain {input}", &n[2]), gain);
                }
            }
            continue;
        }
        let gain = both(&HESUVI_GAIN, old, new).map(|m| (m, "Gain"));
        let ((o, n), control) =
            gain.or_else(|| both(&HESUVI_PLATE, old, new).map(|m| (m, "Dry/wet mix")))?;
        if o[1] != n[1] || o[4] != n[4] {
            return None;
        }
        changed.insert(format!("{}:{control}", &n[2]), pyfmt::parse_float(&n[3])?);
    }
    Some(changed)
}
