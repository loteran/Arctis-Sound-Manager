//! The block style of yaml.v3's encoder with an indent of 2.

use crate::resolve::{is_timestamp, resolve};
use asm_base::Value;
use std::cmp::Ordering;
use std::fmt::Write;

/// `v` as a document, ending in a newline. Dicts are written with their keys
/// sorted (numbers inside names in numeric order), as the settings files are.
pub fn dump(v: &Value) -> String {
    let mut out = String::new();
    match v {
        Value::List(l) if !l.is_empty() => list(&mut out, l, 0, true),
        Value::Dict(d) if !d.is_empty() => dict(&mut out, d, 0, true),
        _ => out.push_str(&scalar(v, 2)),
    }
    if !out.ends_with('\n') {
        out.push('\n');
    }
    out
}

fn new_line(out: &mut String, indent: usize) {
    if !out.is_empty() && !out.ends_with('\n') {
        out.push('\n');
    }
    out.extend(std::iter::repeat_n(' ', indent));
}

/// `inline`: the first entry continues the current line.
fn list(out: &mut String, l: &[Value], indent: usize, inline: bool) {
    for (i, v) in l.iter().enumerate() {
        if i > 0 || !inline {
            new_line(out, indent);
        }
        out.push('-');
        value(out, v, indent, true);
    }
}

fn dict(out: &mut String, d: &asm_base::Dict, indent: usize, inline: bool) {
    let mut entries: Vec<_> = d.iter().collect();
    sort_keys(&mut entries);
    for (i, (k, v)) in entries.into_iter().enumerate() {
        if i > 0 || !inline {
            new_line(out, indent);
        }
        let simple = k.len() <= 128 && !k.contains('\n');
        if simple {
            out.push_str(&string(k, 0, true));
        } else {
            out.push_str("? ");
            out.push_str(&string(k, indent + 2, false));
            new_line(out, indent);
        }
        out.push(':');
        value(out, v, indent, !simple);
    }
}

/// What follows a "-" or "key:" at `indent`; `inline` as in [`list`].
fn value(out: &mut String, v: &Value, indent: usize, inline: bool) {
    match v {
        Value::List(l) if !l.is_empty() => {
            if inline {
                out.push(' ');
            }
            list(out, l, indent + 2, inline);
        }
        Value::Dict(d) if !d.is_empty() => {
            if inline {
                out.push(' ');
            }
            dict(out, d, indent + 2, inline);
        }
        _ => {
            out.push(' ');
            out.push_str(&scalar(v, indent + 2));
        }
    }
}

fn scalar(v: &Value, indent: usize) -> String {
    match v {
        Value::Null => "null".into(),
        Value::Bool(b) => b.to_string(),
        Value::Int(i) => i.to_string(),
        Value::BigInt(s) => s.clone(),
        Value::Float(f) => float(*f),
        Value::Str(s) => string(s, indent, false),
        Value::List(_) => "[]".into(),
        Value::Dict(_) => "{}".into(),
    }
}

/// JavaScript's spelling, always with a point or an exponent.
fn float(f: f64) -> String {
    if f.is_nan() {
        return ".nan".into();
    }
    if f.is_infinite() {
        return if f > 0.0 { ".inf" } else { "-.inf" }.into();
    }
    let a = f.abs();
    if a != 0.0 && !(1e-6..1e21).contains(&a) {
        let s = format!("{f:e}");
        return match s.split_once('e') {
            Some((m, e)) if !e.starts_with('-') => format!("{m}e+{e}"),
            _ => s,
        };
    }
    let s = f.to_string();
    if s.contains('.') { s } else { s + ".0" }
}

fn string(s: &str, indent: usize, key: bool) -> String {
    let special = s.chars().any(|c| c != '\n' && c != '\t' && !printable(c));
    let blank = |c: Option<char>| c.is_none_or(|c| matches!(c, ' ' | '\t'));
    if s.contains('\n') {
        // A leading break would be lost in a block.
        let block = !special && !key && !s.ends_with(' ') && !s.contains(" \n") && !s.starts_with('\n');
        return if block { literal(s, indent) } else { double_quoted(s) };
    }
    if !matches!(resolve(s), Value::Str(_)) || is_timestamp(s) || is_yaml11(s) || special || s.contains('\t') {
        return double_quoted(s);
    }
    let first = s.chars().next();
    let next = s.chars().nth(1);
    let indicator = match first {
        Some(
            '#' | ',' | '[' | ']' | '{' | '}' | '&' | '*' | '!' | '|' | '>' | '\'' | '"' | '%' | '@' | '`',
        ) => true,
        Some('?' | ':' | '-') => blank(next),
        _ => false,
    };
    let quoted = indicator
        || s.starts_with("---")
        || s.starts_with("...")
        || s.starts_with(' ')
        || s.ends_with([' ', ':'])
        || s.contains(": ")
        || s.contains(" #");
    if quoted { format!("'{}'", s.replace('\'', "''")) } else { s.to_string() }
}

fn literal(s: &str, indent: usize) -> String {
    let mut out = String::from("|");
    if s.starts_with(' ') {
        out.push('2');
    }
    if !s.ends_with('\n') {
        out.push('-');
    } else if s.ends_with("\n\n") {
        out.push('+');
    }
    out.push('\n');
    for line in s.split_inclusive('\n') {
        if line != "\n" {
            out.extend(std::iter::repeat_n(' ', indent));
        }
        out.push_str(line);
    }
    out
}

/// Characters that may stand unescaped (the BMP's printable ones).
fn printable(c: char) -> bool {
    matches!(c, ' '..='~' | '\u{a0}'..='\u{2027}' | '\u{202a}'..='\u{fefe}' | '\u{ff00}'..='\u{fffd}')
}

fn double_quoted(s: &str) -> String {
    let mut b = String::from("\"");
    for c in s.chars() {
        let short = match c {
            '\0' => '0',
            '\x07' => 'a',
            '\x08' => 'b',
            '\t' => 't',
            '\n' => 'n',
            '\x0b' => 'v',
            '\x0c' => 'f',
            '\r' => 'r',
            '\x1b' => 'e',
            '"' | '\\' => c,
            '\u{85}' => 'N',
            '\u{2028}' => 'L',
            '\u{2029}' => 'P',
            c if printable(c) => {
                b.push(c);
                continue;
            }
            c => {
                let n = c as u32;
                let _ = match n {
                    0..=0xff => write!(b, "\\x{n:02X}"),
                    0x100..=0xffff => write!(b, "\\u{n:04X}"),
                    _ => write!(b, "\\U{n:08X}"),
                };
                continue;
            }
        };
        b.push('\\');
        b.push(short);
    }
    b.push('"');
    b
}

/// The merge key, and text a YAML 1.1 reader takes for a boolean or a base
/// 60 number.
fn is_yaml11(s: &str) -> bool {
    matches!(
        s,
        "<<" | "y" | "Y" | "yes" | "Yes" | "YES" | "on" | "On" | "ON" | "n" | "N" | "no" | "No" | "NO" | "off" | "Off"
            | "OFF"
    ) || is_base60(s)
}

/// `[-+]?[0-9][0-9_]*(:[0-5]?[0-9])+(\.[0-9_]*)?`
fn is_base60(s: &str) -> bool {
    let s = s.strip_prefix(['-', '+']).unwrap_or(s);
    let digits = |p: &str| p.bytes().all(|c| c.is_ascii_digit() || c == b'_');
    let (whole, frac) = s.split_once('.').unwrap_or((s, ""));
    let mut parts = whole.split(':');
    let head = parts.next().unwrap_or("");
    let mut n = 0;
    head.starts_with(|c: char| c.is_ascii_digit())
        && digits(head)
        && digits(frac)
        && parts.all(|p| {
            n += 1;
            matches!(p.as_bytes(), [b'0'..=b'9'] | [b'0'..=b'5', b'0'..=b'9'])
        })
        && n > 0
}

/// An insertion sort: `key_order` is not a total order for every input, which
/// `sort_by` may answer with a panic.
fn sort_keys(l: &mut [(&String, &Value)]) {
    for i in 1..l.len() {
        let mut j = i;
        while j > 0 && key_order(l[j].0, l[j - 1].0) == Ordering::Less {
            l.swap(j, j - 1);
            j -= 1;
        }
    }
}

/// yaml.v3's natural order: digit runs compare as numbers, and letters come
/// after other characters.
fn key_order(a: &str, b: &str) -> Ordering {
    let (a, b): (Vec<char>, Vec<char>) = (a.chars().collect(), b.chars().collect());
    let digit = |l: &[char], i: usize| l.get(i).and_then(|c| c.to_digit(10));
    let mut digits = false;
    for i in 0..a.len().min(b.len()) {
        if a[i] == b[i] {
            digits = a[i].is_ascii_digit();
            continue;
        }
        match (a[i].is_alphabetic(), b[i].is_alphabetic()) {
            (true, true) => return a[i].cmp(&b[i]),
            (false, false) => {}
            (al, _) => return if al == digits { Ordering::Less } else { Ordering::Greater },
        }
        let mut start = 0u64;
        if a[i] == '0' || b[i] == '0' {
            let run = a[..i].iter().rev().take_while(|c| c.is_ascii_digit());
            start = u64::from(run.into_iter().any(|c| *c != '0'));
        }
        let run = |l: &[char]| {
            let (mut j, mut n) = (i, start);
            while let Some(d) = digit(l, j) {
                n = n.wrapping_mul(10).wrapping_add(d.into());
                j += 1;
            }
            (n, j)
        };
        return run(&a).cmp(&run(&b)).then(a[i].cmp(&b[i]));
    }
    a.len().cmp(&b.len())
}
