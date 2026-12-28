//! The strip that says how the audio system is.

use asm_base::{Dict, Value, dict, pyfmt};
use regex::Regex;
use std::sync::LazyLock;

/// How long a repair is mentioned.
const RECENT_S: f64 = 600.0;

/// Days since 1970 of a date of the Gregorian calendar.
fn days(year: i64, month: i64, day: i64) -> i64 {
    let year = if month <= 2 { year - 1 } else { year };
    let of_year = (153 * ((month + 9) % 12) + 2) / 5 + day - 1;
    365 * year + year.div_euclid(4) - year.div_euclid(100) + year.div_euclid(400) + of_year - 719_468
}

/// The seconds since 1970 and the "HH:MM" of an ISO 8601 time; without a
/// zone it is local.
fn parse_iso(text: &str) -> Option<(f64, String)> {
    static ISO: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(
            r"^(\d{4})-(\d\d)-(\d\d)(?:[T ](\d\d):(\d\d)(?::(\d\d)(\.\d+)?)?(?:(Z)|([+-])(\d\d):(\d\d))?)?$",
        )
        .expect("a valid regex")
    });
    let c = ISO.captures(text)?;
    let n = |i: usize| c.get(i).map_or(Some(0), |m| m.as_str().parse::<i64>().ok());
    let [year, month, day, hour, minute, second] = [n(1)?, n(2)?, n(3)?, n(4)?, n(5)?, n(6)?];
    if !(1..=12).contains(&month) || !(1..=31).contains(&day) || hour > 23 || minute > 59 || second > 59 {
        return None;
    }
    let utc = days(year, month, day) * 86_400 + hour * 3600 + minute * 60 + second;
    let seconds = if c.get(8).is_some() {
        utc
    } else if let Some(sign) = c.get(9) {
        let offset = n(10)? * 3600 + n(11)? * 60;
        if sign.as_str() == "-" { utc + offset } else { utc - offset }
    } else {
        // SAFETY: all zeroes is a valid tm.
        let mut tm: libc::tm = unsafe { std::mem::zeroed() };
        tm.tm_year = year as i32 - 1900;
        tm.tm_mon = month as i32 - 1;
        tm.tm_mday = day as i32;
        (tm.tm_hour, tm.tm_min, tm.tm_sec) = (hour as i32, minute as i32, second as i32);
        tm.tm_isdst = -1;
        // SAFETY: `tm` is ours and set.
        unsafe { libc::mktime(&mut tm) }
    };
    let fraction = c.get(7).and_then(|f| f.as_str().parse().ok()).unwrap_or(0.0);
    Some((seconds as f64 + fraction, format!("{hour:02}:{minute:02}")))
}

/// What the page shows of a GetHealth; `now` in seconds since 1970.
pub(crate) fn view(health: &Value, now: f64) -> Dict {
    let text = |k| health.get(k).as_str().unwrap_or_default();
    let (pipewire, transport) = (text("pipewire"), text("transport"));
    let failures = health.get("consecutive_failures").as_f64().unwrap_or(0.0);
    let item = |key, state, detail| dict! {"key" => key, "state" => state, "detail" => detail};
    let items = vec![
        item("pipewire", match pipewire {
            "ok" => "ok",
            "stalled" => "bad",
            "repairing" => "warn",
            _ => "unknown",
        }, ""),
        item("filter_chain", match text("filter_chain") {
            "ok" => "ok",
            "down" => "bad",
            _ => "unknown",
        }, ""),
        item("usb", match transport {
            "hidraw" if failures > 0.0 => "warn",
            "hidraw" => "ok",
            _ => "unknown",
        }, transport),
        item("headset", match text("headset") {
            "online" => "ok",
            "offline" => "warn",
            _ => "unknown",
        }, ""),
    ];
    let findings = health.get("settings_findings").as_list().unwrap_or_default().iter();
    let repair = health.get("last_repair");
    let repaired = (repair.get("auto").truthy() && repair.get("ok").truthy())
        .then(|| parse_iso(repair.get("at").as_str()?))
        .flatten()
        .filter(|(at, _)| (0.0..RECENT_S).contains(&(now - at)));
    dict! {
        "items" => items,
        "stalled" => pipewire == "stalled",
        "repairing" => pipewire == "repairing",
        "auto_repaired_at" => repaired.map(|(_, time)| time),
        "findings" => findings.filter(|f| f.truthy()).map(pyfmt::str).collect::<Vec<_>>(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::testing::{parity, sorted};

    #[test]
    fn python_parity() {
        let local = parse_iso("2026-12-07T12:00:00").unwrap().0;
        let utc = parse_iso("2026-12-07T12:00:00Z").unwrap().0;
        assert_eq!(utc, 1_796_644_800.0);
        for (i, c) in parity("home").get("health").as_list().unwrap().iter().enumerate() {
            let now = if c.get("aware").truthy() { utc } else { local };
            // Only the Python version can also use libusb.
            let [health, want] = ["health", "view"].map(|k| {
                Value::loads(&c.get(k).dumps().replace("\"libusb\"", "\"hidraw\"")).unwrap()
            });
            assert_eq!(sorted(&view(&health, now).into()), sorted(&want), "case {i}");
        }
    }

    #[test]
    fn times() {
        let at = |s| parse_iso(s).map(|(t, _)| t);
        assert_eq!(at("1970-01-01T00:00:01.5+00:00"), Some(1.5));
        assert_eq!(at("2000-03-01 00:00Z"), at("2000-02-29T22:30:00-01:30"));
        for bad in ["", "2026-13-01", "2026-12-07T25:00Z", "yesterday", "2026-12-07T12:00:00Zx"] {
            assert_eq!(at(bad), None, "{bad}");
        }
    }
}
