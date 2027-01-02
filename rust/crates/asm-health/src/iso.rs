//! UTC times as `2026-05-04T12:00:00.123456+00:00`.

use asm_base::pyfmt;

/// The time `ts` (seconds since 1970); the fraction is left out when it is 0.
pub fn iso_utc(ts: f64) -> String {
    let micros = pyfmt::round_even(ts.fract() * 1e6) as i64;
    let total = (ts.trunc() as i64).saturating_mul(1_000_000).saturating_add(micros);
    let (secs, micros) = (total.div_euclid(1_000_000), total.rem_euclid(1_000_000));
    let (days, s) = (secs.div_euclid(86400), secs.rem_euclid(86400));
    let (y, m, d) = civil(days);
    let fraction = if micros == 0 { String::new() } else { format!(".{micros:06}") };
    format!("{y:04}-{m:02}-{d:02}T{:02}:{:02}:{:02}{fraction}+00:00", s / 3600, s / 60 % 60, s % 60)
}

/// The inverse of [`iso_utc`]; also reads other offsets, and none as UTC.
pub fn parse_iso(s: &str) -> Option<f64> {
    let (date, time) = s.split_once('T')?;
    let (time, offset) = match time.find(['+', '-']) {
        Some(i) => {
            let [h, m] = numbers(&time[i + 1..], ':')?;
            let offset = (h * 60 + m) * 60;
            (&time[..i], if time[i..].starts_with('-') { -offset } else { offset })
        }
        None => (time, 0),
    };
    let (time, fraction) = time.split_once('.').unwrap_or((time, "0"));
    let [y, m, d] = numbers(date, '-')?;
    let [h, min, sec] = numbers(time, ':')?;
    if !(1..=9999).contains(&y) || !(1..=12).contains(&m) || !(1..=31).contains(&d) || h > 23 || min > 59 || sec > 59 {
        return None;
    }
    if !fraction.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    let fraction: f64 = format!("0.{fraction}").parse().ok()?;
    Some((days(y, m, d) * 86400 + h * 3600 + min * 60 + sec - offset) as f64 + fraction)
}

/// Exactly N numbers of at most four digits.
fn numbers<const N: usize>(s: &str, separator: char) -> Option<[i64; N]> {
    let one = |p: &str| {
        let ok = (1..=4).contains(&p.len()) && p.bytes().all(|b| b.is_ascii_digit());
        ok.then(|| p.parse().ok()).flatten()
    };
    s.split(separator).map(one).collect::<Option<Vec<_>>>()?.try_into().ok()
}

// Howard Hinnant's algorithms; years start in March, eras have 400 years.

fn civil(days: i64) -> (i64, i64, i64) {
    let z = days + 719_468;
    let (era, doe) = (z.div_euclid(146_097), z.rem_euclid(146_097));
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let m = if mp < 10 { mp + 3 } else { mp - 9 };
    (yoe + era * 400 + i64::from(m <= 2), m, doy - (153 * mp + 2) / 5 + 1)
}

fn days(y: i64, m: i64, d: i64) -> i64 {
    let y = if m <= 2 { y - 1 } else { y };
    let (era, yoe) = (y.div_euclid(400), y.rem_euclid(400));
    let doy = (153 * (if m > 2 { m - 3 } else { m + 9 }) + 2) / 5 + d - 1;
    era * 146_097 + yoe * 365 + yoe / 4 - yoe / 100 + doy - 719_468
}
