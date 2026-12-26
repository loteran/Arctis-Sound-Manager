//! From parser events to a [`Value`].

use crate::YamlError;
use crate::resolve::resolve;
use asm_base::{Dict, Value, pyfmt};
use std::collections::{HashMap, HashSet};
use yaml_rust2::parser::{Event, Parser, Tag};
use yaml_rust2::scanner::TScalarStyle;

const MAX_DEPTH: usize = 200;
/// Values a document may expand to; stops alias bombs.
const MAX_VALUES: usize = 1_000_000;

enum Open {
    List(Vec<Value>, usize),
    Dict(Building, usize),
}

#[derive(Default)]
struct Building {
    dict: Dict,
    key: Option<Key>,
    /// Keys as spelled: a repeated one is an error.
    seen: HashSet<String>,
    merges: Vec<Value>,
}

enum Key {
    Merge,
    Name(String),
}

struct Loader {
    stack: Vec<Open>,
    anchors: HashMap<usize, (Value, usize)>,
    values: usize,
    root: Option<Value>,
}

fn err<T>(msg: impl Into<String>) -> Result<T, YamlError> {
    Err(YamlError(msg.into()))
}

/// The first document of `text`, Null when there is none. Keys that are not
/// strings are spelled as `json.dumps` would (`0x0a: x` has the key "10");
/// dates stay text.
pub fn load(text: &str) -> Result<Value, YamlError> {
    let mut parser = Parser::new_from_str(text.strip_prefix('\u{feff}').unwrap_or(text));
    let mut l = Loader { stack: Vec::new(), anchors: HashMap::new(), values: 0, root: None };
    loop {
        let (event, _) = parser.next_token().map_err(|e| YamlError(e.to_string()))?;
        match event {
            Event::StreamEnd | Event::DocumentEnd => return Ok(l.root.unwrap_or_default()),
            Event::Nothing | Event::StreamStart | Event::DocumentStart => {}
            Event::SequenceStart(anchor, _) => l.open(Open::List(Vec::new(), anchor))?,
            Event::MappingStart(anchor, _) => l.open(Open::Dict(Building::default(), anchor))?,
            Event::SequenceEnd | Event::MappingEnd => l.close()?,
            Event::Alias(id) => {
                let Some((v, n)) = l.anchors.get(&id).cloned() else {
                    return err("an anchor's value contains itself");
                };
                l.add(v, n, None)?;
            }
            Event::Scalar(s, style, anchor, tag) => {
                let plain = style == TScalarStyle::Plain;
                let v = scalar(&s, plain, tag.as_ref())?;
                l.anchor(anchor, &v, 1);
                let merge = plain && tag.is_none() && s == "<<";
                l.add(v, 1, Some((s, merge)))?;
            }
        }
    }
}

fn scalar(s: &str, plain: bool, tag: Option<&Tag>) -> Result<Value, YamlError> {
    let text = Value::Str(s.to_string());
    let kind = match tag {
        None if plain => return Ok(resolve(s)),
        None => return Ok(text),
        Some(t) if t.handle == "tag:yaml.org,2002:" => t.suffix.as_str(),
        Some(_) => return Ok(text),
    };
    let v = resolve(s);
    Ok(match (kind, v) {
        ("float", Value::Int(i)) => Value::Float(i as f64),
        ("float", v @ Value::Float(_))
        | ("int", v @ (Value::Int(_) | Value::BigInt(_)))
        | ("bool", v @ Value::Bool(_))
        | ("null", v @ Value::Null) => v,
        ("float" | "int" | "bool" | "null", _) => {
            return err(format!("cannot decode `{s}` as a !!{kind}"));
        }
        _ => text,
    })
}

/// A key as JSON spells it.
fn key_name(v: &Value) -> Result<String, YamlError> {
    match v {
        Value::Null => Ok("null".into()),
        Value::Bool(b) => Ok(b.to_string()),
        Value::List(_) | Value::Dict(_) => err("a list or mapping cannot be a key"),
        _ => Ok(pyfmt::str(v)),
    }
}

impl Loader {
    fn open(&mut self, o: Open) -> Result<(), YamlError> {
        if self.stack.len() >= MAX_DEPTH {
            return err("nested too deeply");
        }
        self.stack.push(o);
        Ok(())
    }

    fn close(&mut self) -> Result<(), YamlError> {
        let (v, anchor) = match self.stack.pop() {
            Some(Open::List(l, a)) => (Value::List(l), a),
            Some(Open::Dict(b, a)) => (Value::Dict(b.finish()?), a),
            None => return err("unexpected end of a collection"),
        };
        let n = if anchor > 0 { count(&v) } else { 1 };
        self.anchor(anchor, &v, n);
        self.add(v, 1, None)
    }

    fn anchor(&mut self, id: usize, v: &Value, n: usize) {
        if id > 0 {
            self.anchors.insert(id, (v.clone(), n));
        }
    }

    /// Puts a finished value where it belongs; `raw` is a scalar's text and
    /// whether it is the merge key.
    fn add(&mut self, v: Value, n: usize, raw: Option<(String, bool)>) -> Result<(), YamlError> {
        self.values += n;
        if self.values > MAX_VALUES {
            return err("document contains excessive aliasing");
        }
        match self.stack.last_mut() {
            None => self.root = Some(v),
            Some(Open::List(l, _)) => l.push(v),
            Some(Open::Dict(b, _)) => match b.key.take() {
                Some(Key::Name(k)) => {
                    b.dict.insert(k, v);
                }
                Some(Key::Merge) => b.merges.push(v),
                None => {
                    if let Some((raw, merge)) = raw {
                        if !b.seen.insert(raw.clone()) {
                            return err(format!("mapping key {raw:?} already defined"));
                        }
                        if merge {
                            b.key = Some(Key::Merge);
                            return Ok(());
                        }
                    }
                    b.key = Some(Key::Name(key_name(&v)?));
                }
            },
        }
        Ok(())
    }
}

impl Building {
    /// Merged keys never replace the mapping's own, nor earlier merges.
    fn finish(self) -> Result<Dict, YamlError> {
        let mut dict = self.dict;
        for m in self.merges {
            let maps = match m {
                Value::List(l) => l,
                v => vec![v],
            };
            for m in maps {
                let Value::Dict(d) = m else {
                    return err("map merge requires map or sequence of maps as the value");
                };
                for (k, v) in d {
                    dict.entry(k).or_insert(v);
                }
            }
        }
        Ok(dict)
    }
}

fn count(v: &Value) -> usize {
    1 + match v {
        Value::List(l) => l.iter().map(count).sum(),
        Value::Dict(d) => d.values().map(count).sum::<usize>(),
        _ => 0,
    }
}
