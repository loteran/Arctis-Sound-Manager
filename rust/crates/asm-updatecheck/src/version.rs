//! Comparing versions such as 1.8.0 and 1.8.1b.

use regex::Regex;
use std::cmp::Ordering;
use std::sync::LazyLock;

/// The numbers and the suffix; a suffix makes a version older.
#[derive(Debug, PartialEq, Eq)]
pub struct Version {
    numbers: [u64; 3],
    suffix: String,
}

impl Version {
    pub fn parse(s: &str) -> Option<Self> {
        static RE: LazyLock<Regex> = LazyLock::new(|| {
            Regex::new(r"^([0-9]+)\.([0-9]+)\.([0-9]+)([a-z]*)$").expect("a valid regex")
        });
        let c = RE.captures(s.trim())?;
        let n = |i: usize| c[i].parse().ok();
        Some(Version { numbers: [n(1)?, n(2)?, n(3)?], suffix: c[4].into() })
    }
}

impl Ord for Version {
    fn cmp(&self, other: &Self) -> Ordering {
        let suffix = || match (self.suffix.is_empty(), other.suffix.is_empty()) {
            (a, b) if a != b => a.cmp(&b),
            _ => self.suffix.cmp(&other.suffix),
        };
        self.numbers.cmp(&other.numbers).then_with(suffix)
    }
}
impl PartialOrd for Version {
    fn partial_cmp(&self, other: &Self) -> Option<Ordering> {
        Some(self.cmp(other))
    }
}

/// Whether `a` is newer than `b`; false when either is no version.
pub fn version_gt(a: &str, b: &str) -> bool {
    matches!((Version::parse(a), Version::parse(b)), (Some(a), Some(b)) if a > b)
}

/// The upstream version in a package's: without epoch and release.
pub fn normalize_pkg_version(raw: &str) -> String {
    let raw = raw.split_once(':').map_or(raw, |(_, v)| v);
    raw.split('-').next().unwrap_or_default().trim().into()
}
