use crate::hex_bytes;
use asm_base::{Dict, Value};
use std::collections::HashMap;

/// Where a status value sits in a reply frame.
#[derive(Clone, Debug, PartialEq)]
pub enum Field {
    At(i64),
    Max(Vec<i64>),
    Min(Vec<i64>),
    /// The value bytes whose status byte reads `connected`, reduced to one;
    /// `otherwise` when there is none.
    IfConnected { pairs: Vec<(i64, i64)>, connected: i64, max: bool, otherwise: Value },
}

impl Field {
    fn read(&self, frame: &[u8]) -> Option<Value> {
        let at = |o: &i64| frame.get(usize::try_from(*o).ok()?).map(|b| i64::from(*b));
        match self {
            Field::At(o) => at(o),
            Field::Max(l) => l.iter().filter_map(at).max(),
            Field::Min(l) => l.iter().filter_map(at).min(),
            Field::IfConnected { pairs, connected, max, otherwise } => {
                let on = pairs.iter().filter_map(|(v, s)| Some((at(v)?, at(s)?)));
                let vals = on.filter(|(_, s)| s == connected).map(|(v, _)| v);
                let one = if *max { vals.max() } else { vals.min() };
                return one.map(Value::Int).or_else(|| (!otherwise.is_null()).then(|| otherwise.clone()));
            }
        }
        .map(Value::Int)
    }
}

/// The fields of one kind of reply.
#[derive(Clone, Debug, Default)]
pub struct ResponseMapping {
    /// Empty: any frame.
    pub prefix: Vec<u8>,
    /// Only the answer to this request, for replies carrying no opcode.
    pub reply_to: Option<i64>,
    pub fields: Vec<(String, Field)>,
}

#[derive(Clone, Debug, Default)]
pub struct Status {
    pub request: i64,
    pub extra_requests: Vec<i64>,
    pub response_mapping: Vec<ResponseMapping>,
    /// Category -> the values it shows, in the profile's order.
    pub representation: Vec<(String, Vec<String>)>,
}

impl Status {
    /// The mapped fields of one frame, sorted by name; None when no mapping
    /// claims it. `answers` is the untagged request the frame replies to.
    pub fn status_values(&self, frame: &[u8], answers: Option<i64>) -> Option<Dict> {
        let mut out: Option<Dict> = None;
        for m in &self.response_mapping {
            if !frame.starts_with(&m.prefix) || (m.reply_to.is_some() && m.reply_to != answers) {
                continue;
            }
            let out = out.get_or_insert_default();
            out.extend(m.fields.iter().filter_map(|(k, f)| Some((k.clone(), f.read(frame)?))));
        }
        if let Some(d) = &mut out {
            d.sort_unstable_keys();
        }
        out
    }
}

impl Status {
    /// Whether the replies to the main request carry no opcode.
    pub fn is_untagged(&self) -> bool {
        self.response_mapping.iter().any(|m| m.reply_to == Some(self.request))
    }

    /// Whether `frame` is a reply to the main request, and not to an extra
    /// one or sent on the headset's own account.
    pub fn is_main_reply(&self, frame: &[u8], answers: Option<i64>) -> bool {
        let main = Some(self.request);
        self.response_mapping.iter().any(|m| match m.reply_to {
            Some(_) => m.reply_to == main && answers == main && frame.starts_with(&m.prefix),
            None => m.prefix == hex_bytes(self.request) && frame.starts_with(&m.prefix),
        })
    }
}

/// How a raw status byte becomes what the GUI shows.
#[derive(Clone, Debug)]
pub struct Parser {
    pub kind: String,
    pub rule: Rule,
}

#[derive(Clone, Debug)]
pub enum Rule {
    Percentage { min: i64, max: i64, round_to: i64, signed: bool },
    OnOff { on: i64 },
    Mapping(HashMap<i64, Value>),
    /// An unknown parser type: the value as it is.
    Raw,
}

impl Parser {
    pub fn parse(&self, value: i64) -> Value {
        match &self.rule {
            Rule::Percentage { min, max, round_to, signed } => {
                let value = if *signed && value >= 128 { value - 256 } else { value };
                percentage(*min, *max, value, *round_to).into()
            }
            Rule::OnOff { on } => if value == *on { "on" } else { "off" }.into(),
            Rule::Mapping(m) => m.get(&value).cloned().unwrap_or_default(),
            Rule::Raw => value.into(),
        }
    }
}

/// `value` on a 0-100 scale, in steps of `round_to`; min may exceed max.
fn percentage(min: i64, max: i64, value: i64, round_to: i64) -> i64 {
    if min == max {
        return 0;
    }
    // i128: the bounds come from a file the user may edit.
    let (mut lo, mut hi, mut v) = (i128::from(min), i128::from(max), i128::from(value));
    if hi < lo {
        v = lo - v;
        (lo, hi) = (hi, lo);
    }
    let mut r = ((v - lo) * 100).div_euclid(hi - lo);
    if round_to > 1 {
        let step = i128::from(round_to);
        r = (r + step / 2).div_euclid(step) * step;
    }
    r.clamp(0, 100) as i64
}
