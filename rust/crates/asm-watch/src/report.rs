//! What bug reports say about ASM's own activity.

use crate::judge::{describe, sample, while_idle};
use crate::store::{format_summary, scrub};
use crate::{Store, enabled};
use asm_base::activity::{self, Kind};
use asm_base::{Dict, Value, dict};

const LINES: usize = 10;
const PROCESSES: [(&str, &str); 5] = [
    ("asm-daemon", "daemon"),
    ("asm-router", "router"),
    ("asm-video-router", "router"),
    ("asm-stream-guard", "guard"),
    ("asm-gui", "gui"),
];

/// `{role, window_s, counts: {kind: {key: n}}, suspects}` of this process.
fn spot(role: &str, now: f64) -> Value {
    let entries = activity::lately(now);
    let observed = activity::KEPT.min(now - activity::started());
    let mut counts = Dict::new();
    for kind in [Kind::Spawn, Kind::DbusOpen, Kind::PulseOpen, Kind::User, Kind::Asm, Kind::Event] {
        let mut of = Dict::new();
        for e in entries.iter().filter(|e| e.kind == kind) {
            let n = of.get(&e.key).and_then(Value::as_i64).unwrap_or(0);
            of.insert(e.key.clone(), (n + 1).into());
        }
        if !of.is_empty() {
            counts.insert(kind.as_str().into(), of.into());
        }
    }
    let suspects = while_idle(&entries, observed);
    dict! {"role" => role, "window_s" => observed as i64, "counts" => counts, "suspects" => suspects}.into()
}

/// The daemon's answer to D-Bus GetWatchSummary.
pub fn summary_json() -> String {
    let now = activity::now();
    Value::from(dict! {
        "enabled" => enabled(), "findings" => Store::default().summary(now), "spot" => spot("daemon", now),
    })
    .dumps()
}

fn spot_lines(spot: &Value) -> Vec<String> {
    let of = |kind: &str| {
        let counts = spot.get("counts").get(kind).as_dict().into_iter().flatten();
        let mut counts: Vec<_> = counts.map(|(k, n)| (k.as_str(), n.as_i64().unwrap_or(0))).collect();
        counts.sort_by_key(|(_, n)| -n);
        counts
    };
    let total = |kind: &str| of(kind).iter().map(|(_, n)| n).sum::<i64>();
    let most: Vec<_> = of("spawn").iter().take(4).map(|(k, n)| format!("{k} x{n}")).collect();
    let most = if most.is_empty() { "none".into() } else { most.join(", ") };
    let mut lines = vec![format!(
        "{} (last {} min): spawns {} [{most}], D-Bus connections {}, pulse connections {}, user/ASM actions {}/{}",
        spot.get("role").as_str().unwrap_or("?"),
        (spot.get("window_s").as_i64().unwrap_or(0) / 60).max(1),
        total("spawn"), total("dbus-open"), total("pulse-open"), total("user"), total("asm"),
    )];
    let suspects = spot.get("suspects").as_list().unwrap_or_default().iter().take(3);
    lines.extend(suspects.map(|f| format!("  suspect: {}", describe(f))));
    lines
}

/// ASM's running programs: the pid and which.
#[cfg(target_os = "macos")]
fn running() -> Option<Vec<(u32, &'static str)>> {
    let role = |exe: &std::path::Path| PROCESSES.iter().find(|(name, _)| exe.file_name() == Some(name.as_ref()));
    let all = asm_macos::processes::running().into_iter();
    Some(all.filter_map(|(pid, exe)| Some((u32::try_from(pid).ok()?, role(&exe)?.1))).collect())
}

/// ASM's running programs: the pid and which.
#[cfg(not(target_os = "macos"))]
fn running() -> Option<Vec<(u32, &'static str)>> {
    let entries = std::fs::read_dir("/proc").ok()?.flatten();
    let mut pids: Vec<u32> = entries.filter_map(|e| e.file_name().to_str()?.parse().ok()).collect();
    pids.sort_unstable();
    let role = |pid: u32| {
        let args = std::fs::read(format!("/proc/{pid}/cmdline")).ok()?;
        // The Python version's first is its interpreter.
        let names = args.split(|b| *b == 0).take(2).map(|a| a.rsplit(|b| *b == b'/').next().unwrap_or(a));
        Some((pid, names.filter_map(|n| PROCESSES.iter().find(|(name, _)| name.as_bytes() == n)).next()?.1))
    };
    Some(pids.into_iter().filter_map(role).collect())
}

/// What each running program of ASM holds.
fn processes() -> Option<String> {
    let line = |(pid, role): (u32, &str)| {
        let s = sample(&pid.to_string(), 0.0)?;
        Some(format!("{role} {} fds/{} thr/{} MiB", s.files, s.threads, s.memory_kb / 1024))
    };
    let lines: Vec<_> = running()?.into_iter().filter_map(line).collect();
    (!lines.is_empty()).then(|| format!("processes: {}", lines.join("; ")))
}

/// The section of a bug report. `daemon`: its GetWatchSummary, if it
/// answered; `role`: which process asks, if it has been running for a while.
pub fn behaviour_check(daemon: Option<&Value>, role: Option<&str>) -> Vec<String> {
    let now = activity::now();
    let mut lines = Vec::new();
    let (on, findings) = match daemon {
        Some(d) => {
            lines.extend(spot_lines(d.get("spot")));
            (d.get("enabled").truthy(), d.get("findings").clone())
        }
        None => {
            lines.push("daemon counters: not available (daemon not running or too old)".into());
            (enabled(), Store::default().summary(now))
        }
    };
    lines.extend(role.into_iter().flat_map(|r| spot_lines(&spot(r, now))));
    lines.push(format!("behaviour watch: {}", if on { "on" } else { "off" }));
    if !on {
        lines.push("router/guard counters: not available (enable Behaviour watch for router/guard details)".into());
    }
    lines.extend(processes());
    let mut found = format_summary(&findings);
    found.retain(|l| !l.contains("nothing flagged"));
    if found.is_empty() && (on || findings.get("roles").truthy()) {
        found.push("watch findings: none recorded".into());
    }
    lines.extend(found);
    lines.iter().take(LINES).map(|l| scrub(l)).collect()
}

/// What `asm-cli watch status` says. `daemon`: its GetWatchSummary, if it
/// answered.
pub fn status_lines(daemon: Option<&Value>, store: &Store) -> Vec<String> {
    let (on, findings, how) = match daemon {
        Some(d) => (d.get("enabled").truthy(), d.get("findings").clone(), ""),
        None => (enabled(), store.summary(activity::now()), " (daemon not answering; reading the files)"),
    };
    let mut lines = vec![
        format!("behaviour watch: {}{how}", if on { "on" } else { "off" }),
        format!("findings are in {}", store.0.display()),
    ];
    let found = format_summary(&findings);
    if found.is_empty() {
        lines.push(if on { "nothing noted yet" } else { "turn it on with: asm-cli watch on" }.into());
    }
    lines.extend(found);
    lines
}

/// A finding as `asm-cli watch live` prints it.
pub fn live_line(role: &str, finding: &Value) -> String {
    scrub(&format!("{role}: {}", describe(finding)))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_section_of_a_report() {
        let daemon = Value::loads(
            r#"{"enabled": true, "findings": {"roles": {"guard": {"findings": []}}},
                "spot": {"role": "daemon", "window_s": 900,
                         "counts": {"spawn": {"pactl": 2, "pw-dump": 5}, "user": {"x": 1}},
                         "suspects": [{"rule": "S1", "kind": "spawn", "key": "pw-dump", "count": 5, "per_min": 0.33}]}}"#,
        )
        .unwrap();
        let mut lines = behaviour_check(Some(&daemon), None);
        lines.retain(|l| !l.starts_with("processes:"));
        assert_eq!(lines, [
            "daemon (last 15 min): spawns 7 [pw-dump x5, pactl x2], D-Bus connections 0, pulse connections 0, \
             user/ASM actions 1/0",
            "  suspect: S1 spawn while idle: pw-dump x5 (0.33/min)",
            "behaviour watch: on",
            "watch findings: none recorded",
        ]);
        assert!(Value::loads(&summary_json()).unwrap().get("spot").get("window_s").as_i64().is_some());
    }
}
