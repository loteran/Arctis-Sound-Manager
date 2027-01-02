//! What a plain scalar means.

use asm_base::Value;

/// Resolves an untagged plain scalar.
pub fn resolve(s: &str) -> Value {
    match s {
        "" | "~" | "null" | "Null" | "NULL" => return Value::Null,
        "true" | "True" | "TRUE" => return Value::Bool(true),
        "false" | "False" | "FALSE" => return Value::Bool(false),
        ".nan" | ".NaN" | ".NAN" => return Value::Float(f64::NAN),
        ".inf" | ".Inf" | ".INF" | "+.inf" | "+.Inf" | "+.INF" => {
            return Value::Float(f64::INFINITY);
        }
        "-.inf" | "-.Inf" | "-.INF" => return Value::Float(f64::NEG_INFINITY),
        _ => {}
    }
    let text = || Value::Str(s.to_string());
    if !s.starts_with(|c: char| c.is_ascii_digit() || matches!(c, '+' | '-' | '.')) || is_timestamp(s) {
        return text();
    }
    if s.starts_with('.') {
        return float(s).map_or_else(text, Value::Float);
    }
    let plain = s.replace('_', "");
    int(&plain).or_else(|| float(&plain).map(Value::Float)).unwrap_or_else(text)
}

/// Decimal, 0x, 0b, 0o and 1.1's 0777 octals.
fn int(s: &str) -> Option<Value> {
    let (neg, body) = match s.as_bytes().first()? {
        b'-' => (true, &s[1..]),
        b'+' => (false, &s[1..]),
        _ => (false, s),
    };
    let (radix, digits) = match body.as_bytes() {
        [b'0', b'x' | b'X', ..] => (16, &body[2..]),
        [b'0', b'b' | b'B', ..] => (2, &body[2..]),
        [b'0', b'o' | b'O', ..] => (8, &body[2..]),
        [b'0', _, ..] => (8, &body[1..]),
        _ => (10, body),
    };
    if !digits.starts_with(|c: char| c.is_ascii_alphanumeric()) {
        return None;
    }
    let n = i128::from(u64::from_str_radix(digits, radix).ok()?);
    let n = if neg { -n } else { n };
    match i64::try_from(n) {
        Ok(i) => Some(Value::Int(i)),
        // Go reads up to uint64, and nothing below int64.
        Err(_) if !s.starts_with(['-', '+']) => Some(Value::BigInt(n.to_string())),
        Err(_) => None,
    }
}

/// `[-+]?(\.[0-9]+|[0-9]+(\.[0-9]*)?)([eE][-+]?[0-9]+)?`, in f64's range.
fn float(s: &str) -> Option<f64> {
    let ok = s.bytes().all(|c| c.is_ascii_digit() || matches!(c, b'.' | b'e' | b'E' | b'+' | b'-'));
    s.parse().ok().filter(|f: &f64| ok && f.is_finite())
}

/// The forms yaml.v3 takes for a date: `2006-1-2`, and that with a time.
/// They stay text here, but have to be quoted when written.
pub fn is_timestamp(s: &str) -> bool {
    parse_timestamp(s).is_some()
}

fn parse_timestamp(s: &str) -> Option<()> {
    let (year, rest) = (s.get(..4)?, s.get(4..)?.strip_prefix('-')?);
    let year: u32 = year.bytes().all(|c| c.is_ascii_digit()).then(|| year.parse().ok())??;
    let (month, rest) = number(rest, 1, 2)?;
    let (day, rest) = number(rest.strip_prefix('-')?, 1, 2)?;
    let leap = year.is_multiple_of(4) && (!year.is_multiple_of(100) || year.is_multiple_of(400));
    let days = match month {
        2 => 28 + u32::from(leap),
        4 | 6 | 9 | 11 => 30,
        1..=12 => 31,
        _ => return None,
    };
    if !(1..=days).contains(&day) {
        return None;
    }
    if rest.is_empty() {
        return Some(());
    }
    let zoned = rest.starts_with(['T', 't']);
    // time.Parse lets any run of spaces stand for one.
    let rest = if zoned { &rest[1..] } else { rest.strip_prefix(' ')?.trim_start_matches(' ') };
    let (hour, rest) = number(rest, 1, 2)?;
    let (min, rest) = number(rest.strip_prefix(':')?, 1, 2)?;
    let (sec, mut rest) = number(rest.strip_prefix(':')?, 1, 2)?;
    if hour > 23 || min > 59 || sec > 59 {
        return None;
    }
    if let Some(f) = rest.strip_prefix(['.', ',']) {
        rest = f.trim_start_matches(|c: char| c.is_ascii_digit());
        if rest.len() == f.len() {
            return None;
        }
    }
    if !zoned {
        return rest.is_empty().then_some(());
    }
    if rest == "Z" {
        return Some(());
    }
    let (h, rest) = number(rest.strip_prefix(['+', '-'])?, 2, 2)?;
    let (m, rest) = number(rest.strip_prefix(':')?, 2, 2)?;
    (h <= 24 && m <= 60 && rest.is_empty()).then_some(())
}

fn number(s: &str, min: usize, max: usize) -> Option<(u32, &str)> {
    let n = s.bytes().take(max).take_while(u8::is_ascii_digit).count();
    if n < min { None } else { Some((s[..n].parse().ok()?, &s[n..])) }
}
