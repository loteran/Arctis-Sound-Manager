//! The pages' files in `~/.config/arctis_manager`, byte for byte as the
//! Python version wrote them.

use asm_base::{Dict, Value};
use std::io;
use std::path::{Path, PathBuf};

pub(crate) fn read(path: &Path) -> Result<Value, String> {
    let text = std::fs::read(path).map_err(|e| crate::os_error(&e, path))?;
    Value::loads(&String::from_utf8_lossy(&text)).map_err(|e| e.to_string())
}

/// None when it is missing, damaged or something else than a dict.
pub(crate) fn read_dict(path: &Path) -> Option<Dict> {
    match read(path) {
        Ok(Value::Dict(d)) => Some(d),
        _ => None,
    }
}

/// The text of a one-line file.
pub(crate) fn read_line(path: &Path) -> Option<String> {
    let text = std::fs::read(path).ok()?;
    Some(asm_base::pyfmt::strip(&String::from_utf8_lossy(&text)).to_string())
}

/// The daemon reads these files too: it never meets half of one.
pub(crate) fn write(path: &Path, text: &str) -> io::Result<()> {
    asm_general::atomic_write(path, text.as_bytes())
}

/// The `*.json` files of a directory, by name.
pub(crate) fn json_files(dir: &Path) -> Vec<PathBuf> {
    files_like(dir, ".json")
}

pub(crate) fn files_like(dir: &Path, end: &str) -> Vec<PathBuf> {
    let entries = std::fs::read_dir(dir).into_iter().flatten().flatten();
    let paths = entries.filter(|e| e.file_name().to_string_lossy().ends_with(end)).map(|e| e.path());
    let mut files: Vec<_> = paths.filter(|p| !p.is_dir()).collect();
    files.sort();
    files
}

/// `json.dumps(v, indent=2, ensure_ascii=False)`
pub(crate) fn dumps_indented(v: &Value) -> String {
    let mut out = String::new();
    indent(v, "\n", &mut out);
    out
}

fn indent(v: &Value, line: &str, out: &mut String) {
    let deeper = format!("{line}  ");
    let (open, close, items): (_, _, Vec<(Option<&String>, &Value)>) = match v {
        Value::Dict(d) => ('{', '}', d.iter().map(|(k, v)| (Some(k), v)).collect()),
        Value::List(l) => ('[', ']', l.iter().map(|v| (None, v)).collect()),
        Value::Str(s) => return out.push_str(&string(s)),
        v => return out.push_str(&v.dumps()),
    };
    out.push(open);
    for (i, (k, v)) in items.iter().enumerate() {
        if i > 0 {
            out.push(',');
        }
        out.push_str(&deeper);
        if let Some(k) = k {
            out.push_str(&string(k));
            out.push_str(": ");
        }
        indent(v, &deeper, out);
    }
    if !items.is_empty() {
        out.push_str(line);
    }
    out.push(close);
}

/// A JSON string that escapes only what it must.
fn string(s: &str) -> String {
    let mut out = String::from('"');
    for c in s.chars() {
        match c {
            '"' | '\\' | '\0'..='\x1f' => {
                let quoted = Value::from(c.to_string()).dumps();
                out.push_str(&quoted[1..quoted.len() - 1]);
            }
            c => out.push(c),
        }
    }
    out.push('"');
    out
}

#[cfg(test)]
mod tests {
    use super::*;
    use asm_base::dict;

    #[test]
    fn indented_text() {
        let v = dict! {"ü\"<" => vec!["\u{1}\n\\", "😀\u{2028}"], "e" => Dict::new(), "l" => Vec::<i64>::new(), "f" => 1.0};
        assert_eq!(
            dumps_indented(&v.into()),
            "{\n  \"ü\\\"<\": [\n    \"\\u0001\\n\\\\\",\n    \"😀\u{2028}\"\n  ],\n  \"e\": {},\n  \"l\": [],\n  \"f\": 1.0\n}"
        );
    }
}
