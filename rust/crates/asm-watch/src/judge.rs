//! What is not as it should be: work while nothing happens (S1), growth (S2)
//! and a flooded log (S3).

use asm_base::activity::{Entry, Kind};
use asm_base::{Value, dict, pyfmt};
use std::collections::{BTreeSet, HashMap};

/// Nothing explains what comes later than this after a marker.
const EXPLAINED_S: f64 = 30.0;
/// A burst is one event; what comes back over several minutes is a loop.
const LOOP_COUNT: usize = 3;
const LOOP_MINUTES: usize = 3;

const GROWTH_WINDOW_S: f64 = 3600.0;
const GROWTH_SPAN_S: f64 = 1800.0;
const GROWTH_SAMPLES: usize = 6;
const MORE_FILES: f64 = 4.0;
const MORE_THREADS: f64 = 2.0;
const MORE_MEMORY_KB: f64 = 10240.0;
const MORE_MEMORY_RATIO: f64 = 0.05;

const LINES_PER_MINUTE: f64 = 30.0;

fn round(x: f64, digits: i32) -> f64 {
    let p = 10f64.powi(digits);
    pyfmt::round_even(x * p) / p
}

/// What was done with nothing to explain it, the most frequent first.
/// `observed`: how many seconds `entries` are about.
pub fn while_idle(entries: &[Entry], observed: f64) -> Vec<Value> {
    let markers: Vec<f64> = entries.iter().filter(|e| e.kind.explains()).map(|e| e.at).collect();
    let mut seen: HashMap<(Kind, &str), (usize, BTreeSet<i64>)> = HashMap::new();
    for e in entries.iter().filter(|e| !e.kind.explains()) {
        if !markers.iter().any(|m| (e.at - EXPLAINED_S..=e.at).contains(m)) {
            let (count, minutes) = seen.entry((e.kind, &e.key)).or_default();
            *count += 1;
            minutes.insert((e.at / 60.0) as i64);
        }
    }
    let mut loops: Vec<_> = seen
        .into_iter()
        .filter(|(_, (count, minutes))| *count >= LOOP_COUNT && minutes.len() >= LOOP_MINUTES)
        .map(|((kind, key), (count, _))| (count, kind.as_str(), key))
        .collect();
    loops.sort_by(|a, b| b.0.cmp(&a.0).then(a.cmp(b)));
    let minutes = observed.max(60.0) / 60.0;
    let finding = |(count, kind, key): (usize, &str, &str)| {
        let per_minute = round(count as f64 / minutes, 2);
        dict! {"rule" => "S1", "kind" => kind, "key" => key, "count" => count as i64, "per_min" => per_minute}.into()
    };
    loops.into_iter().map(finding).collect()
}

/// What this process holds at one moment.
#[derive(Clone, Copy, Debug)]
pub struct Sample {
    pub at: f64,
    pub memory_kb: i64,
    pub threads: i64,
    pub files: i64,
}

/// The process `pid` ("self" for this one); None when it is not ours or gone.
#[cfg(target_os = "macos")]
pub fn sample(pid: &str, at: f64) -> Option<Sample> {
    let pid = if pid == "self" { std::process::id().to_string() } else { pid.into() };
    let u = asm_macos::processes::usage(pid.parse().ok()?)?;
    Some(Sample { at, memory_kb: u.memory_kb, threads: u.threads, files: u.files })
}

/// The process `pid` ("self" for this one); None when it is not ours or gone.
#[cfg(not(target_os = "macos"))]
pub fn sample(pid: &str, at: f64) -> Option<Sample> {
    let status = std::fs::read_to_string(format!("/proc/{pid}/status")).ok()?;
    let field = |name: &str| {
        let value = status.lines().find_map(|l| l.strip_prefix(name))?;
        value.split_whitespace().next()?.parse().ok()
    };
    let files = std::fs::read_dir(format!("/proc/{pid}/fd")).ok()?.count() as i64;
    // Listing them takes one.
    let files = files - i64::from(pid == "self");
    Some(Sample { at, memory_kb: field("VmRSS:")?, threads: field("Threads:")?, files })
}

fn mean(values: &[f64]) -> f64 {
    values.iter().sum::<f64>() / values.len().max(1) as f64
}

/// What grew over the last hour: the last quarter of it against the first.
pub fn growth(samples: &[Sample], now: f64) -> Vec<Value> {
    let recent: Vec<_> = samples.iter().filter(|s| s.at >= now - GROWTH_WINDOW_S).collect();
    let (Some(first), Some(last)) = (recent.first(), recent.last()) else { return Vec::new() };
    if recent.len() < GROWTH_SAMPLES || last.at - first.at < GROWTH_SPAN_S {
        return Vec::new();
    }
    let quarter = recent.len() / 4;
    let quarter = quarter.max(1);
    let grown = |of: fn(&Sample) -> i64| {
        let values: Vec<f64> = recent.iter().map(|s| of(s) as f64).collect();
        let before = mean(&values[..quarter]);
        (before, mean(&values[values.len() - quarter..]) - before)
    };
    let mut found = Vec::new();
    let mut add = |kind: &str, key: &str, value: f64, detail: String| {
        found.push(dict! {"rule" => "S2", "kind" => kind, "key" => key, "value" => round(value, 1), "detail" => detail}.into());
    };
    let (_, files) = grown(|s| s.files);
    if files > MORE_FILES {
        add("fd-growth", "fds", files, format!("{} -> {} fds", first.files, last.files));
    }
    let (_, threads) = grown(|s| s.threads);
    if threads > MORE_THREADS {
        add("thread-growth", "threads", threads, format!("{} -> {} threads", first.threads, last.threads));
    }
    let (before, memory) = grown(|s| s.memory_kb);
    if memory > MORE_MEMORY_KB.max(before * MORE_MEMORY_RATIO) {
        let detail = format!("{} -> {} MiB", first.memory_kb / 1024, last.memory_kb / 1024);
        add("rss-growth", "rss", memory / 1024.0, detail);
    }
    found
}

/// The places that logged too much in `elapsed` seconds.
pub fn floods(counts: HashMap<String, u32>, elapsed: f64) -> Vec<Value> {
    let minutes = elapsed.max(1.0) / 60.0;
    let mut counts: Vec<_> = counts.into_iter().filter(|(_, n)| f64::from(*n) / minutes > LINES_PER_MINUTE).collect();
    counts.sort_by(|a, b| b.1.cmp(&a.1).then_with(|| a.0.cmp(&b.0)));
    let finding = |(key, n): (String, u32)| {
        let per_minute = round(f64::from(n) / minutes, 1);
        dict! {"rule" => "S3", "kind" => "log-flood", "key" => key, "count" => i64::from(n), "per_min" => per_minute}.into()
    };
    counts.into_iter().map(finding).collect()
}

/// A finding in a line.
pub fn describe(f: &Value) -> String {
    let text = |key: &str| match f.get(key) {
        Value::Null => "?".into(),
        v => pyfmt::str(v),
    };
    let (rule, kind, key) = (text("rule"), text("kind"), text("key"));
    let detail = if f.get("detail").is_null() { key.clone() } else { text("detail") };
    let often = || format!("x{} ({}/min)", text("count"), text("per_min"));
    match (rule.as_str(), kind.as_str()) {
        ("S1", _) => format!("S1 {kind} while idle: {key} {}", often()),
        ("S3", "log-flood") => format!("S3 log flood: {key} {}", often()),
        ("S2" | "S3", _) => format!("{rule} {kind}: {detail}"),
        _ => format!("{rule} {kind} {key}"),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn entry(at: f64, kind: Kind, key: &str) -> Entry {
        Entry { at, kind, key: key.into() }
    }

    #[test]
    fn a_loop_with_nothing_to_explain_it() {
        let mut all: Vec<_> = (0..10).map(|i| entry(f64::from(i) * 60.0, Kind::Spawn, "pw-dump")).collect();
        // One burst, and what follows a marker.
        all.extend((0..14).map(|_| entry(300.0, Kind::Spawn, "pw-link -d")));
        for i in 0..5 {
            all.push(entry(f64::from(i) * 60.0 + 10.0, Kind::User, "D-Bus"));
            all.push(entry(f64::from(i) * 60.0 + 20.0, Kind::DbusOpen, "session"));
        }
        let found = while_idle(&all, 600.0);
        assert_eq!(found.iter().map(describe).collect::<Vec<_>>(), ["S1 spawn while idle: pw-dump x10 (1.0/min)"]);
        assert!(while_idle(&[], 600.0).is_empty());
    }

    #[test]
    fn what_grows() {
        let samples = |files: fn(i64) -> i64| -> Vec<_> {
            let one = |i: i64| Sample { at: i as f64 * 60.0, memory_kb: 50_000, threads: 5, files: files(i) };
            (0..60).map(one).collect()
        };
        assert!(growth(&samples(|_| 20), 3600.0).is_empty());
        let found = growth(&samples(|i| 20 + i), 3600.0);
        assert_eq!(found.iter().map(describe).collect::<Vec<_>>(), ["S2 fd-growth: 20 -> 79 fds"]);
        assert!(growth(&samples(|i| 20 + i)[..20], 1200.0).is_empty(), "too short to tell");
        assert!(sample("self", 0.0).is_some_and(|s| s.files > 0 && s.threads > 0 && s.memory_kb > 0));
    }

    #[test]
    fn a_flooded_log() {
        let counts = HashMap::from([("asm_pw INFO: line 4".into(), 90), ("asm_pw DEBUG: line 9".into(), 60)]);
        let found = floods(counts, 120.0);
        assert_eq!(found.iter().map(describe).collect::<Vec<_>>(), ["S3 log flood: asm_pw INFO: line 4 x90 (45.0/min)"]);
    }
}
