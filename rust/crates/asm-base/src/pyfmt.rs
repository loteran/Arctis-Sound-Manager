//! The Python text conversions whose exact bytes reach a file, a D-Bus
//! payload, a log line or a bug report.

use crate::Value;
use std::fmt::Write;

/// `json.dumps(str)` with ensure_ascii.
pub fn json_string(s: &str) -> String {
    let mut b = String::with_capacity(s.len() + 2);
    json_string_into(&mut b, s);
    b
}

pub fn json_string_into(b: &mut String, s: &str) {
    b.push('"');
    for c in s.chars() {
        match c {
            '"' => b.push_str("\\\""),
            '\\' => b.push_str("\\\\"),
            '\n' => b.push_str("\\n"),
            '\r' => b.push_str("\\r"),
            '\t' => b.push_str("\\t"),
            '\u{8}' => b.push_str("\\b"),
            '\u{c}' => b.push_str("\\f"),
            ' '..='~' => b.push(c),
            _ => {
                for u in c.encode_utf16(&mut [0; 2]) {
                    let _ = write!(b, "\\u{u:04x}");
                }
            }
        }
    }
    b.push('"');
}

/// `repr(float)`, which is also `str(float)`.
pub fn float(f: f64) -> String {
    if f.is_nan() {
        return "nan".into();
    }
    if f.is_infinite() {
        return if f > 0.0 { "inf" } else { "-inf" }.into();
    }
    let a = f.abs();
    if f != 0.0 && !(1e-4..1e16).contains(&a) {
        let s = format!("{f:e}");
        let (mant, exp) = s.split_once('e').unwrap();
        let (sign, exp) = match exp.strip_prefix('-') {
            Some(e) => ('-', e),
            None => ('+', exp),
        };
        return format!("{mant}e{sign}{exp:0>2}");
    }
    let s = format!("{f}");
    if s.contains('.') { s } else { s + ".0" }
}

/// `str(bool)`.
pub fn bool_str(b: bool) -> &'static str {
    if b { "True" } else { "False" }
}

/// `repr(v)`.
pub fn repr(v: &Value) -> String {
    match v {
        Value::Null => "None".into(),
        Value::Bool(b) => bool_str(*b).into(),
        Value::Int(i) => i.to_string(),
        Value::BigInt(s) => s.clone(),
        Value::Float(f) => float(*f),
        Value::Str(s) => repr_str(s),
        Value::List(l) => {
            format!("[{}]", l.iter().map(repr).collect::<Vec<_>>().join(", "))
        }
        Value::Dict(d) => {
            let parts: Vec<_> =
                d.iter().map(|(k, v)| format!("{}: {}", repr_str(k), repr(v))).collect();
            format!("{{{}}}", parts.join(", "))
        }
    }
}

/// `str(v)`.
pub fn str(v: &Value) -> String {
    match v {
        Value::Str(s) => s.clone(),
        _ => repr(v),
    }
}

/// `repr(list_of_str)`.
pub fn repr_strs<S: AsRef<str>>(l: &[S]) -> String {
    format!("[{}]", l.iter().map(|s| repr_str(s.as_ref())).collect::<Vec<_>>().join(", "))
}

/// `repr(str)`.
pub fn repr_str(s: &str) -> String {
    let quote = if s.contains('\'') && !s.contains('"') { '"' } else { '\'' };
    let mut b = String::with_capacity(s.len() + 2);
    b.push(quote);
    for c in s.chars() {
        let n = c as u32;
        match c {
            '\t' => b.push_str("\\t"),
            '\n' => b.push_str("\\n"),
            '\r' => b.push_str("\\r"),
            c if c == quote || c == '\\' => {
                b.push('\\');
                b.push(c);
            }
            ' '..='~' => b.push(c),
            c if is_printable(c) => b.push(c),
            _ if n <= 0xff => {
                let _ = write!(b, "\\x{n:02x}");
            }
            _ if n <= 0xffff => {
                let _ = write!(b, "\\u{n:04x}");
            }
            _ => {
                let _ = write!(b, "\\U{n:08x}");
            }
        }
    }
    b.push(quote);
    b
}

/// `str.isprintable()` for a non-ASCII char. `escape_debug` escapes what is
/// not printable (controls, formats, separators, private use, unassigned)
/// and grapheme extenders, which Python prints.
fn is_printable(c: char) -> bool {
    if (c as u32) < 0xa0 || is_space(c) || c == '\u{ad}' {
        return false;
    }
    let mut e = c.escape_debug();
    if e.len() == 1 {
        return e.next() == Some(c);
    }
    // Combining marks: escaped by escape_debug only for being extenders.
    // Those after a base character are left alone by str::escape_debug.
    let s: String = ['a', c].iter().collect();
    s.escape_debug().nth(1) == Some(c) && !matches!(c as u32, 0x200b..=0x200f | 0x202a..=0x202e | 0x2060..=0x206f)
}

/// `str.isspace()` for one char.
pub fn is_space(c: char) -> bool {
    matches!(c, ' ' | '\t'..='\r' | '\u{1c}'..='\u{1f}' | '\u{85}' | '\u{a0}' | '\u{1680}'
        | '\u{2000}'..='\u{200a}' | '\u{2028}' | '\u{2029}' | '\u{202f}' | '\u{205f}' | '\u{3000}')
}

/// `str.strip()`.
pub fn strip(s: &str) -> &str {
    s.trim_matches(is_space)
}

/// `str.splitlines()`.
pub fn splitlines(s: &str) -> Vec<&str> {
    let mut out = Vec::new();
    let mut start = 0;
    let mut it = s.char_indices().peekable();
    while let Some((i, c)) = it.next() {
        let mut end = i + c.len_utf8();
        match c {
            '\r' => {
                if let Some((j, '\n')) = it.peek().copied() {
                    it.next();
                    end = j + 1;
                }
            }
            '\n' | '\u{b}' | '\u{c}' | '\u{1c}'..='\u{1e}' | '\u{85}' | '\u{2028}' | '\u{2029}' => {}
            _ => continue,
        }
        out.push(&s[start..i]);
        start = end;
    }
    if start < s.len() {
        out.push(&s[start..]);
    }
    out
}

fn no_underscores(s: &str) -> Option<String> {
    if s.starts_with('_') || s.ends_with('_') || s.contains("__") {
        return None;
    }
    Some(s.replace('_', ""))
}

/// `int(str)` for a base-10 literal; None is the ValueError (or a value
/// outside i64).
pub fn int(s: &str) -> Option<i64> {
    let s = strip(s);
    let (neg, body) = match s.as_bytes().first()? {
        b'-' => (true, &s[1..]),
        b'+' => (false, &s[1..]),
        _ => (false, s),
    };
    let body = no_underscores(body)?;
    if body.is_empty() || !body.bytes().all(|c| c.is_ascii_digit()) {
        return None;
    }
    if neg { format!("-{body}").parse().ok() } else { body.parse().ok() }
}

/// `float(str)`; None is the ValueError.
pub fn parse_float(s: &str) -> Option<f64> {
    let s = strip(s);
    let s = if s.contains('_') { no_underscores(s)? } else { s.to_string() };
    // Rust's parser takes the same decimal, inf, infinity and nan forms.
    s.parse().ok()
}

/// `float(v)`; None is the TypeError / ValueError.
pub fn float_of(v: &Value) -> Option<f64> {
    match v {
        Value::Bool(b) => Some(*b as i64 as f64),
        Value::Str(s) => parse_float(s),
        _ => v.as_f64(),
    }
}

/// `int(v)`, saturating at half the i64 range so callers can still add;
/// None is the TypeError / ValueError / OverflowError.
pub fn int_of(v: &Value) -> Option<i64> {
    const MAX: i64 = i64::MAX / 2;
    const MIN: i64 = i64::MIN / 2;
    match v {
        Value::Bool(b) => Some(*b as i64),
        Value::Int(i) => Some(*i),
        Value::BigInt(s) => Some(if s.starts_with('-') { MIN } else { MAX }),
        Value::Float(f) if f.is_finite() => Some((f.trunc() as i64).clamp(MIN, MAX)),
        Value::Str(s) => int(s),
        _ => None,
    }
}

/// `round(x)` / `round(x, 0)`: halves to even.
pub fn round_even(x: f64) -> f64 {
    x.round_ties_even()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn floats() {
        for (f, want) in [
            (1.0, "1.0"), (0.25, "0.25"), (1700000000.8, "1700000000.8"), (1e16, "1e+16"),
            (0.0001, "0.0001"), (0.00001, "1e-05"), (-2.5e-7, "-2.5e-07"), (1.5e300, "1.5e+300"), (-0.0, "-0.0"),
            (9999999999999998.0, "9999999999999998.0"),
        ] {
            assert_eq!(float(f), want);
        }
    }

    #[test]
    fn reprs() {
        for (s, want) in [
            ("a", "'a'"), ("it's", "\"it's\""), ("a'\"b", "'a\\'\"b'"),
            ("x\ny\u{1}\u{7f}", "'x\\ny\\x01\\x7f'"), ("é\u{a0}\u{200b}", "'é\\xa0\\u200b'"),
            ("e\u{301}", "'e\u{301}'"), ("😀ş", "'😀ş'"), ("\u{e000}", "'\\ue000'"),
        ] {
            assert_eq!(repr_str(s), want);
        }
    }

    #[test]
    fn numbers() {
        assert_eq!(int(" -1_000\n"), Some(-1000));
        for s in ["", "_1", "1_", "1__0", "0x1", "1.0", "+-1", "é", "1é"] {
            assert_eq!(int(s), None, "{s}");
        }
        assert_eq!(parse_float(" 1_0.5 "), Some(10.5));
        assert_eq!(parse_float("-Infinity"), Some(f64::NEG_INFINITY));
        assert_eq!(parse_float("0x10"), None);
        assert_eq!(splitlines("a\r\nb\rc\n\nd"), ["a", "b", "c", "", "d"]);
        assert_eq!(splitlines("a\n"), ["a"]);
    }
}
