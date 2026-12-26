//! `arctis-asm://<what>?data=<base64 JSON>` links, by which themes and presets
//! are shared.

use crate::http::query_value;
use asm_base::Value;

pub(crate) const SCHEME: &str = "arctis-asm";

pub(crate) struct Link<'a> {
    pub scheme: String,
    /// With the user and port, if any.
    pub host: &'a str,
    query: &'a str,
}

impl<'a> Link<'a> {
    /// None when it cannot be a URL.
    pub fn parse(url: &'a str) -> Option<Link<'a>> {
        if url.contains(|c: char| c.is_ascii_control()) {
            return None;
        }
        let url = url.split('#').next().unwrap_or_default();
        let (url, query) = url.split_once('?').unwrap_or((url, ""));
        let valid = |s: &str| {
            s.starts_with(|c: char| c.is_ascii_alphabetic())
                && s.chars().all(|c| c.is_ascii_alphanumeric() || matches!(c, '+' | '-' | '.'))
        };
        let (scheme, rest) = match url.split_once(':') {
            Some((scheme, rest)) if valid(scheme) => (scheme.to_ascii_lowercase(), rest),
            _ => (String::new(), url),
        };
        let host = rest.strip_prefix("//").and_then(|r| r.split('/').next()).unwrap_or_default();
        Some(Link { scheme, host, query })
    }

    pub fn param(&self, key: &str) -> Option<String> {
        query_value(self.query, key)
    }
}

/// The JSON value in the `data` of a link, to `host` if one is given.
pub(crate) fn payload(url: &str, host: Option<&str>) -> Result<Value, String> {
    let link = Link::parse(url).ok_or("invalid URL: a control character")?;
    if link.scheme != SCHEME {
        return Err(format!("expected scheme '{SCHEME}', got '{}'", link.scheme));
    }
    if let Some(host) = host.filter(|h| *h != link.host) {
        return Err(format!("expected host '{host}', got '{}'", link.host));
    }
    let data = link.param("data").filter(|d| !d.is_empty());
    let data = data.ok_or("missing 'data' query parameter")?;
    decode(&data)
        .ok_or_else(|| "Invalid base64-encoded string".to_string())
        .and_then(|raw| String::from_utf8(raw).map_err(|e| e.to_string()))
        .and_then(|text| Value::loads(&text).map_err(|e| e.to_string()))
        .map_err(|e| format!("could not decode payload: {e}"))
}

pub(crate) fn build(host: &str, payload: &Value) -> String {
    format!("{SCHEME}://{host}?data={}", encode(tight(payload).as_bytes()))
}

/// `json.dumps(v, separators=(",", ":"))`
fn tight(v: &Value) -> String {
    match v {
        Value::List(l) => format!("[{}]", l.iter().map(tight).collect::<Vec<_>>().join(",")),
        Value::Dict(d) => {
            let item = |(k, v): (&String, &Value)| format!("{}:{}", Value::from(k).dumps(), tight(v));
            format!("{{{}}}", d.iter().map(item).collect::<Vec<_>>().join(","))
        }
        v => v.dumps(),
    }
}

const ALPHABET: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_";

/// base64url without padding.
fn encode(data: &[u8]) -> String {
    let mut out = String::with_capacity(data.len().div_ceil(3) * 4);
    for chunk in data.chunks(3) {
        let bits = chunk.iter().fold(0u32, |n, b| n << 8 | u32::from(*b)) << (8 * (3 - chunk.len()));
        for i in 0..=chunk.len() {
            out.push(char::from(ALPHABET[(bits >> (18 - 6 * i)) as usize & 63]));
        }
    }
    out
}

/// The usual base64, with padding.
pub(crate) fn base64(data: &[u8]) -> String {
    let mut s = encode(data).replace('-', "+").replace('_', "/");
    s.extend(std::iter::repeat_n('=', (4 - s.len() % 4) % 4));
    s
}

/// Either base64 alphabet. Other characters are skipped, padding may be
/// missing, and it ends the data.
pub(crate) fn decode(s: &str) -> Option<Vec<u8>> {
    let sextets: Vec<u32> = s
        .bytes()
        .take_while(|b| *b != b'=')
        .filter_map(|b| match b {
            b'+' => Some(62),
            b'/' => Some(63),
            b => ALPHABET.iter().position(|a| *a == b).map(|i| i as u32),
        })
        .collect();
    let mut out = Vec::with_capacity(sextets.len() * 3 / 4);
    for chunk in sextets.chunks(4) {
        if chunk.len() == 1 {
            return None;
        }
        let bits = chunk.iter().fold(0, |n, s| n << 6 | s) << (6 * (4 - chunk.len()));
        out.extend_from_slice(&bits.to_be_bytes()[1..chunk.len()]);
    }
    Some(out)
}

#[cfg(test)]
mod tests {
    use super::*;
    use asm_base::dict;

    #[test]
    fn base64_text() {
        for (raw, text) in [("", ""), ("f", "Zg"), ("fo", "Zm8"), ("foo", "Zm9v"), ("foob", "Zm9vYg"), ("\u{3ff}~", "z79-")] {
            assert_eq!(encode(raw.as_bytes()), text);
            assert_eq!(decode(text).as_deref(), Some(raw.as_bytes()));
        }
        assert_eq!((super::base64(b"f"), super::base64(b"\xcf\xbf~")), ("Zg==".into(), "z79+".into()));
        assert_eq!(decode(" Zm 9v\nYg==ignored").as_deref(), Some(&b"foob"[..]));
        assert_eq!(decode("Zm9vY"), None);
        assert_eq!(decode("z79+"), decode("z79-"));
    }

    #[test]
    fn links() {
        let v: Value = dict! {"a" => vec![1, 2], "é" => "x"}.into();
        let url = build("import", &v);
        assert_eq!(payload(&url, None), Ok(v));
        assert!(payload(&url, Some("import-theme")).unwrap_err().contains("expected host"));
        let user = Link::parse("arctis-asm://me@import/x?data=1#f").unwrap();
        assert_eq!((user.host, user.query), ("me@import", "data=1"));
        for bad in ["", "arctis-asm://import", "arctis-asm:import?data=eA", "arctis-asm://import?data=%ff",
            "arctis-asm://import?data=_w", "arctis-asm://import?data=e30\n"]
        {
            assert!(payload(bad, Some("import")).is_err(), "{bad:?}");
        }
    }
}
