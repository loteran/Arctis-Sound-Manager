//! A JSON value as Python's `json` module sees it: dicts keep key order and
//! integers stay distinct from floats, so files round-trip byte for byte.

use crate::pyfmt;
use indexmap::IndexMap;
use std::fmt::Write;

pub type Dict = IndexMap<String, Value>;

#[derive(Clone, Debug, Default, PartialEq)]
pub enum Value {
    #[default]
    Null,
    Bool(bool),
    Int(i64),
    /// An integer outside i64, as its decimal digits.
    BigInt(String),
    Float(f64),
    Str(String),
    List(Vec<Value>),
    Dict(Dict),
}

/// Why `Value::loads` refused a text (Python's JSONDecodeError wording).
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct JsonError {
    pub msg: &'static str,
    /// Byte offset in the text.
    pub pos: usize,
}

impl std::fmt::Display for JsonError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "{} (char {})", self.msg, self.pos)
    }
}
impl std::error::Error for JsonError {}

static NULL: Value = Value::Null;

impl Value {
    pub fn as_str(&self) -> Option<&str> {
        if let Value::Str(s) = self { Some(s) } else { None }
    }
    /// `isinstance(v, int)` without bool, within i64.
    pub fn as_i64(&self) -> Option<i64> {
        if let Value::Int(i) = self { Some(*i) } else { None }
    }
    /// Any number (bool excluded) as f64.
    pub fn as_f64(&self) -> Option<f64> {
        match self {
            Value::Int(i) => Some(*i as f64),
            Value::BigInt(s) => s.parse().ok(),
            Value::Float(f) => Some(*f),
            _ => None,
        }
    }
    pub fn as_bool(&self) -> Option<bool> {
        if let Value::Bool(b) = self { Some(*b) } else { None }
    }
    pub fn as_list(&self) -> Option<&[Value]> {
        if let Value::List(l) = self { Some(l) } else { None }
    }
    pub fn as_dict(&self) -> Option<&Dict> {
        if let Value::Dict(d) = self { Some(d) } else { None }
    }
    pub fn as_dict_mut(&mut self) -> Option<&mut Dict> {
        if let Value::Dict(d) = self { Some(d) } else { None }
    }
    pub fn is_null(&self) -> bool {
        matches!(self, Value::Null)
    }
    /// `v.get(key)`: Null when absent or when v is not a dict.
    pub fn get(&self, key: &str) -> &Value {
        self.as_dict().and_then(|d| d.get(key)).unwrap_or(&NULL)
    }
    /// `bool(v)`.
    pub fn truthy(&self) -> bool {
        match self {
            Value::Null => false,
            Value::Bool(b) => *b,
            Value::Int(i) => *i != 0,
            Value::BigInt(_) => true,
            Value::Float(f) => *f != 0.0,
            Value::Str(s) => !s.is_empty(),
            Value::List(l) => !l.is_empty(),
            Value::Dict(d) => !d.is_empty(),
        }
    }

    /// `json.loads(text)`: NaN / Infinity accepted, strict strings.
    pub fn loads(text: &str) -> Result<Value, JsonError> {
        let mut p = Parser { s: text.as_bytes(), text, i: 0, depth: 0 };
        p.ws();
        let v = p.value()?;
        p.ws();
        if p.i != p.s.len() {
            return Err(p.err("Extra data"));
        }
        Ok(v)
    }

    /// `JSONDecoder().raw_decode`: one document at the start of `text`
    /// (leading whitespace skipped) and the offset just after it.
    pub fn loads_prefix(text: &str) -> Result<(Value, usize), JsonError> {
        let mut p = Parser { s: text.as_bytes(), text, i: 0, depth: 0 };
        p.ws();
        let v = p.value()?;
        Ok((v, p.i))
    }

    /// `json.dumps(v)`: ", " and ": " separators, ensure_ascii.
    pub fn dumps(&self) -> String {
        let mut b = String::new();
        self.dump(&mut b, ", ", ": ");
        b
    }

    /// Compact UTF-8 JSON for JavaScript (NaN and infinities become null).
    pub fn dumps_js(&self) -> String {
        let mut b = String::new();
        self.dump_js(&mut b);
        b
    }

    /// `json.dumps(v, indent=2)`.
    pub fn dumps_indent2(&self) -> String {
        let mut b = String::new();
        self.dump_indent(&mut b, 0);
        b
    }

    fn scalar(&self, b: &mut String) {
        match self {
            Value::Null => b.push_str("null"),
            Value::Bool(true) => b.push_str("true"),
            Value::Bool(false) => b.push_str("false"),
            Value::Int(i) => {
                let _ = write!(b, "{i}");
            }
            Value::BigInt(s) => b.push_str(s),
            Value::Float(f) if f.is_nan() => b.push_str("NaN"),
            Value::Float(f) if f.is_infinite() => {
                b.push_str(if *f > 0.0 { "Infinity" } else { "-Infinity" })
            }
            Value::Float(f) => b.push_str(&pyfmt::float(*f)),
            Value::Str(s) => pyfmt::json_string_into(b, s),
            Value::List(_) | Value::Dict(_) => unreachable!(),
        }
    }

    fn dump(&self, b: &mut String, comma: &str, colon: &str) {
        match self {
            Value::List(l) => {
                b.push('[');
                for (i, e) in l.iter().enumerate() {
                    if i > 0 {
                        b.push_str(comma);
                    }
                    e.dump(b, comma, colon);
                }
                b.push(']');
            }
            Value::Dict(d) => {
                b.push('{');
                for (i, (k, v)) in d.iter().enumerate() {
                    if i > 0 {
                        b.push_str(comma);
                    }
                    pyfmt::json_string_into(b, k);
                    b.push_str(colon);
                    v.dump(b, comma, colon);
                }
                b.push('}');
            }
            _ => self.scalar(b),
        }
    }

    fn dump_js(&self, b: &mut String) {
        match self {
            Value::Float(f) if !f.is_finite() => b.push_str("null"),
            Value::Str(s) => js_string(b, s),
            Value::List(l) => {
                b.push('[');
                for (i, e) in l.iter().enumerate() {
                    if i > 0 {
                        b.push(',');
                    }
                    e.dump_js(b);
                }
                b.push(']');
            }
            Value::Dict(d) => {
                b.push('{');
                for (i, (k, v)) in d.iter().enumerate() {
                    if i > 0 {
                        b.push(',');
                    }
                    js_string(b, k);
                    b.push(':');
                    v.dump_js(b);
                }
                b.push('}');
            }
            _ => self.scalar(b),
        }
    }

    fn dump_indent(&self, b: &mut String, level: usize) {
        let nl = |b: &mut String, l: usize| {
            b.push('\n');
            for _ in 0..l {
                b.push_str("  ");
            }
        };
        match self {
            Value::List(l) if l.is_empty() => b.push_str("[]"),
            Value::Dict(d) if d.is_empty() => b.push_str("{}"),
            Value::List(l) => {
                b.push('[');
                for (i, e) in l.iter().enumerate() {
                    if i > 0 {
                        b.push(',');
                    }
                    nl(b, level + 1);
                    e.dump_indent(b, level + 1);
                }
                nl(b, level);
                b.push(']');
            }
            Value::Dict(d) => {
                b.push('{');
                for (i, (k, v)) in d.iter().enumerate() {
                    if i > 0 {
                        b.push(',');
                    }
                    nl(b, level + 1);
                    pyfmt::json_string_into(b, k);
                    b.push_str(": ");
                    v.dump_indent(b, level + 1);
                }
                nl(b, level);
                b.push('}');
            }
            _ => self.scalar(b),
        }
    }
}

/// A JSON string safe inside a <script> as well.
fn js_string(b: &mut String, s: &str) {
    b.push('"');
    for c in s.chars() {
        match c {
            '"' => b.push_str("\\\""),
            '\\' => b.push_str("\\\\"),
            '\n' => b.push_str("\\n"),
            '\r' => b.push_str("\\r"),
            '\t' => b.push_str("\\t"),
            c if (c as u32) < 0x20 || matches!(c, '<' | '>' | '&' | '\u{2028}' | '\u{2029}') => {
                let _ = write!(b, "\\u{:04x}", c as u32);
            }
            c => b.push(c),
        }
    }
    b.push('"');
}

macro_rules! from_int {
    ($($t:ty),*) => {$(impl From<$t> for Value { fn from(v: $t) -> Self { Value::Int(v as i64) } })*};
}
from_int!(i8, i16, i32, i64, u8, u16, u32, usize, isize);

impl From<bool> for Value {
    fn from(v: bool) -> Self {
        Value::Bool(v)
    }
}
impl From<f64> for Value {
    fn from(v: f64) -> Self {
        Value::Float(v)
    }
}
impl From<&str> for Value {
    fn from(v: &str) -> Self {
        Value::Str(v.to_string())
    }
}
impl From<String> for Value {
    fn from(v: String) -> Self {
        Value::Str(v)
    }
}
impl From<&String> for Value {
    fn from(v: &String) -> Self {
        Value::Str(v.clone())
    }
}
impl From<Dict> for Value {
    fn from(v: Dict) -> Self {
        Value::Dict(v)
    }
}
impl<T: Into<Value>> From<Option<T>> for Value {
    fn from(v: Option<T>) -> Self {
        v.map_or(Value::Null, Into::into)
    }
}
impl<T: Into<Value>> From<Vec<T>> for Value {
    fn from(v: Vec<T>) -> Self {
        Value::List(v.into_iter().map(Into::into).collect())
    }
}

/// `dict!{"a" => 1, "b" => "x"}`: a [`Dict`] in the order written.
#[macro_export]
macro_rules! dict {
    ($($k:expr => $v:expr),* $(,)?) => {{
        #[allow(unused_mut)]
        let mut d = $crate::Dict::new();
        $( d.insert(($k).to_string(), $crate::Value::from($v)); )*
        d
    }};
}

struct Parser<'a> {
    s: &'a [u8],
    text: &'a str,
    i: usize,
    depth: usize,
}

impl Parser<'_> {
    fn err(&self, msg: &'static str) -> JsonError {
        JsonError { msg, pos: self.i }
    }
    fn peek(&self) -> Option<u8> {
        self.s.get(self.i).copied()
    }
    fn ws(&mut self) {
        while matches!(self.peek(), Some(b' ' | b'\t' | b'\n' | b'\r')) {
            self.i += 1;
        }
    }
    fn lit(&mut self, w: &str) -> bool {
        let hit = self.s[self.i..].starts_with(w.as_bytes());
        if hit {
            self.i += w.len();
        }
        hit
    }

    fn value(&mut self) -> Result<Value, JsonError> {
        match self.peek() {
            None => Err(self.err("Expecting value")),
            Some(b'{') => self.nested(Self::object),
            Some(b'[') => self.nested(Self::array),
            Some(b'"') => self.string().map(Value::Str),
            _ if self.lit("null") => Ok(Value::Null),
            _ if self.lit("true") => Ok(Value::Bool(true)),
            _ if self.lit("false") => Ok(Value::Bool(false)),
            _ if self.lit("NaN") => Ok(Value::Float(f64::NAN)),
            _ if self.lit("Infinity") => Ok(Value::Float(f64::INFINITY)),
            _ if self.lit("-Infinity") => Ok(Value::Float(f64::NEG_INFINITY)),
            _ => self.number(),
        }
    }

    fn nested(
        &mut self,
        f: fn(&mut Self) -> Result<Value, JsonError>,
    ) -> Result<Value, JsonError> {
        // Python raises RecursionError long before this; never overflow.
        if self.depth >= 900 {
            return Err(self.err("nested too deeply"));
        }
        self.depth += 1;
        let r = f(self);
        self.depth -= 1;
        r
    }

    fn object(&mut self) -> Result<Value, JsonError> {
        self.i += 1;
        let mut d = Dict::new();
        self.ws();
        if self.lit("}") {
            return Ok(Value::Dict(d));
        }
        loop {
            self.ws();
            if self.peek() != Some(b'"') {
                return Err(self.err("Expecting property name enclosed in double quotes"));
            }
            let k = self.string()?;
            self.ws();
            if !self.lit(":") {
                return Err(self.err("Expecting ':' delimiter"));
            }
            self.ws();
            let v = self.value()?;
            d.insert(k, v);
            self.ws();
            if self.lit(",") {
                continue;
            }
            if self.lit("}") {
                return Ok(Value::Dict(d));
            }
            return Err(self.err("Expecting ',' delimiter"));
        }
    }

    fn array(&mut self) -> Result<Value, JsonError> {
        self.i += 1;
        let mut l = Vec::new();
        self.ws();
        if self.lit("]") {
            return Ok(Value::List(l));
        }
        loop {
            self.ws();
            l.push(self.value()?);
            self.ws();
            if self.lit(",") {
                continue;
            }
            if self.lit("]") {
                return Ok(Value::List(l));
            }
            return Err(self.err("Expecting ',' delimiter"));
        }
    }

    fn digits(&mut self) -> usize {
        let start = self.i;
        while matches!(self.peek(), Some(b'0'..=b'9')) {
            self.i += 1;
        }
        self.i - start
    }

    fn number(&mut self) -> Result<Value, JsonError> {
        let start = self.i;
        if self.peek() == Some(b'-') {
            self.i += 1;
        }
        if self.peek() == Some(b'0') {
            self.i += 1;
        } else if self.digits() == 0 {
            self.i = start;
            return Err(self.err("Expecting value"));
        }
        let mut is_float = false;
        if self.peek() == Some(b'.') && self.s.get(self.i + 1).is_some_and(u8::is_ascii_digit) {
            is_float = true;
            self.i += 1;
            self.digits();
        }
        if matches!(self.peek(), Some(b'e' | b'E')) {
            let save = self.i;
            self.i += 1;
            if matches!(self.peek(), Some(b'+' | b'-')) {
                self.i += 1;
            }
            if self.digits() > 0 {
                is_float = true;
            } else {
                self.i = save;
            }
        }
        let t = &self.text[start..self.i];
        if is_float {
            return t.parse().map(Value::Float).map_err(|_| self.err("Expecting value"));
        }
        Ok(t.parse().map(Value::Int).unwrap_or_else(|_| Value::BigInt(t.to_string())))
    }

    fn string(&mut self) -> Result<String, JsonError> {
        self.i += 1;
        let mut out = String::new();
        loop {
            let run = self.i;
            while matches!(self.peek(), Some(c) if c != b'"' && c != b'\\' && c >= 0x20) {
                self.i += 1;
            }
            // Only ASCII bytes end a run, so both ends are char boundaries.
            out.push_str(&self.text[run..self.i]);
            match self.peek() {
                None => return Err(self.err("Unterminated string")),
                Some(b'"') => {
                    self.i += 1;
                    return Ok(out);
                }
                Some(b'\\') => {
                    let e = self.s.get(self.i + 1).copied();
                    let bad = self.err("Invalid \\escape");
                    self.i += 2;
                    match e {
                        Some(c @ (b'"' | b'\\' | b'/')) => out.push(c as char),
                        Some(b'b') => out.push('\u{8}'),
                        Some(b'f') => out.push('\u{c}'),
                        Some(b'n') => out.push('\n'),
                        Some(b'r') => out.push('\r'),
                        Some(b't') => out.push('\t'),
                        Some(b'u') => {
                            let mut r = self.hex4().ok_or(bad)?;
                            if (0xd800..0xdc00).contains(&r) && self.s[self.i..].starts_with(b"\\u")
                            {
                                let save = self.i;
                                self.i += 2;
                                match self.hex4() {
                                    Some(lo) if (0xdc00..0xe000).contains(&lo) => {
                                        r = 0x10000 + ((r - 0xd800) << 10) + (lo - 0xdc00)
                                    }
                                    _ => self.i = save,
                                }
                            }
                            // A lone surrogate has no UTF-8 form.
                            out.push(char::from_u32(r).unwrap_or('\u{fffd}'));
                        }
                        _ => return Err(bad),
                    }
                }
                Some(_) => return Err(self.err("Invalid control character")),
            }
        }
    }

    fn hex4(&mut self) -> Option<u32> {
        let h = self.s.get(self.i..self.i + 4)?;
        if !h.iter().all(u8::is_ascii_hexdigit) {
            return None;
        }
        self.i += 4;
        u32::from_str_radix(std::str::from_utf8(h).ok()?, 16).ok()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn round_trip() {
        let t = r#"{"b": 1, "a": [1.0, 1e+16, null, true], "c": {"é😀\n": "\u00e9\ud83d\ude00"}, "n": 123456789012345678901234567890}"#;
        let v = Value::loads(t).unwrap();
        let out = v.dumps();
        assert_eq!(
            out,
            r#"{"b": 1, "a": [1.0, 1e+16, null, true], "c": {"\u00e9\ud83d\ude00\n": "\u00e9\ud83d\ude00"}, "n": 123456789012345678901234567890}"#
        );
        assert_eq!(Value::loads(&out).unwrap(), v);
    }

    #[test]
    fn rejects() {
        for t in ["", "[1,]", "{\"a\":}", "01", "\"\u{1}\"", "[1] x", "'a'", "\"\\x\"", "-", "\"abc"] {
            assert!(Value::loads(t).is_err(), "{t:?}");
        }
        assert!(Value::loads(&"[".repeat(100_000)).is_err());
        assert_eq!(Value::loads_prefix(" [1] [2]").unwrap().1, 4);
        assert!(matches!(Value::loads("NaN"), Ok(Value::Float(f)) if f.is_nan()));
    }

    #[test]
    fn indent_and_js() {
        let v = Value::Dict(dict! {"a" => vec![1, 2], "e" => Dict::new(), "s" => "<é>", "f" => f64::NAN});
        assert_eq!(
            v.dumps_indent2(),
            "{\n  \"a\": [\n    1,\n    2\n  ],\n  \"e\": {},\n  \"s\": \"<\\u00e9>\",\n  \"f\": NaN\n}"
        );
        assert_eq!(v.dumps_js(), r#"{"a":[1,2],"e":{},"s":"\u003cé\u003e","f":null}"#);
    }
}
