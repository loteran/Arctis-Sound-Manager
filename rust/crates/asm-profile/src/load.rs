use crate::parse::{Field, Parser, ResponseMapping, Rule, Status};
use crate::{OnlineStatus, Padding, ProbeQuery, Profile, Readback, Setting, Token, hex_bytes};
use asm_base::{Dict, Value, pyfmt};
use std::path::{Path, PathBuf};
use std::sync::Arc;

/// Every `*.yaml` in `dirs`, and what is wrong with the files left out: one
/// bad override must not cost the other headsets.
pub fn load_all<P: AsRef<Path>>(dirs: &[P]) -> (Vec<Arc<Profile>>, Vec<String>) {
    let (mut profiles, mut errors) = (Vec::new(), Vec::new());
    for dir in dirs {
        let mut files: Vec<PathBuf> = std::fs::read_dir(dir)
            .into_iter()
            .flatten()
            .flatten()
            .map(|e| e.path())
            .filter(|p| p.as_os_str().as_encoded_bytes().ends_with(b".yaml"))
            .collect();
        files.sort();
        for f in files {
            match load_file(&f) {
                Ok(p) => profiles.push(Arc::new(p)),
                Err(e) => errors.push(format!("{}: {e}", f.display())),
            }
        }
    }
    (profiles, errors)
}

pub fn load_file(path: &Path) -> Result<Profile, String> {
    let text = std::fs::read_to_string(path).map_err(|e| e.to_string())?;
    Ok(Profile { file: path.to_path_buf(), ..load_str(&text)? })
}

/// A profile from its YAML text.
pub fn load_str(yaml: &str) -> Result<Profile, String> {
    let doc = asm_yaml::load(yaml).map_err(|e| e.to_string())?;
    let dev = doc.get("device");
    if dev.as_dict().is_none() {
        return Err("missing 'device' section".into());
    }
    let mut p = Profile {
        name: text(dev.get("name")),
        vendor_id: num(dev.get("vendor_id")),
        product_ids: nums(dev.get("product_ids")),
        generic: flag(dev.get("generic")),
        audio_only: flag(dev.get("audio_only")),
        command_interface: match nums(dev.get("command_interface_index"))[..] {
            [interface, _alternate_setting] => interface,
            _ => -1,
        },
        command_feature: dev.get("command_transport").as_str() == Some("ctrl_feature"),
        listen_interfaces: nums(dev.get("listen_interface_indexes")),
        dial_interface_candidates: nums(dev.get("dial_interface_candidates")),
        device_init: frames(dev, "device_init")?,
        shutdown_commands: frames(dev, "shutdown_commands")?,
        settings_readback_wins: flag(dev.get("settings_readback_wins")),
        time_between_commands_ms: num(dev.get("time_between_commands_ms")),
        init_sleep_ms: num(dev.get("init_sleep_length_ms")),
        radio_reconnect_probe_delay_ms: num(dev.get("radio_reconnect_probe_delay_ms")),
        hardware_eq: dev.get("hardware_eq").as_dict().cloned().unwrap_or_default(),
        channel_label: text(dev.get("channel_label")),
        audio_product_ids: nums(dev.get("audio_product_ids")),
        spatial_engine: dev.get("audio").get("spatial_engine").as_str().unwrap_or("hesuvi").into(),
        alsa_headroom: given(dev.get("alsa_headroom")).map(num),
        reset_on_resume: flag(dev.get("reset_on_resume")),
        ..Default::default()
    };
    if p.name.is_empty() {
        return Err("'device.name' must be specified and non-empty".into());
    }
    if !p.generic && p.vendor_id == 0 {
        return Err("'device.vendor_id' must be specified and non-zero".into());
    }
    if !p.generic && p.product_ids.is_empty() {
        return Err("'device.product_ids' must be a non-empty list".into());
    }
    p.dial_interface_index = match given(dev.get("dial_interface_index")) {
        Some(v) => num(v),
        None => p.listen_interfaces.first().copied().unwrap_or(0),
    };

    let pad = dev.get("command_padding");
    if pad.as_dict().is_none() {
        return Err("'device.command_padding' must be specified".into());
    }
    // The longest HID report is 4 KiB.
    p.padding = Padding { length: size(pad.get("length")).min(4096), filler: num(pad.get("filler")) as u8 };

    let status = dev.get("status");
    if status.truthy() && status.as_dict().is_some() {
        p.status = Some(load_status(status)?);
    }
    p.status_poll_interval = match status.get("poll_interval_s") {
        Value::Null if status.as_dict().is_some_and(|d| d.contains_key("poll_interval_s")) => 0.0,
        Value::Null => 2.0,
        v => match v.as_f64().unwrap_or(0.0) {
            s if s > 0.0 => s.max(0.5),
            _ => 0.0,
        },
    };
    for (name, spec) in entries(dev.get("status_parse")) {
        p.status_parse.insert(name.clone(), load_parser(spec));
    }
    let online = dev.get("online_status");
    if online.as_dict().is_some() {
        p.online = Some(OnlineStatus {
            variable: text(online.get("status_variable")),
            value: online.get("online_value").clone(),
        });
    }
    p.save_command = match dev.get("save_command") {
        Value::Int(n) => vec![*n],
        v => nums(v),
    };
    p.probe_queries = list(dev.get("probe_queries")).iter().filter_map(load_probe).collect();
    p.settings_readback =
        list(dev.get("settings_readback")).iter().map(load_readback).collect::<Result<_, _>>()?;
    for (section, settings) in entries(dev.get("settings")) {
        for (name, spec) in entries(settings) {
            p.settings.extend(load_setting(section, name, spec)?);
        }
    }
    Ok(p)
}

fn load_status(status: &Value) -> Result<Status, String> {
    let mut out = Status {
        request: num(status.get("request")),
        extra_requests: nums(status.get("extra_requests")),
        ..Default::default()
    };
    for m in list(status.get("response_mapping")) {
        let has = |k: &str| m.as_dict().is_some_and(|d| d.contains_key(k));
        let mut mapping = ResponseMapping {
            prefix: if has("starts_with") || !has("reply_to") {
                hex_bytes(num(m.get("starts_with")))
            } else {
                Vec::new()
            },
            reply_to: given(m.get("reply_to")).map(num),
            fields: Vec::new(),
        };
        for (name, spec) in entries(m) {
            if name == "starts_with" || name == "reply_to" || spec.as_bool().is_some() {
                continue;
            }
            match spec {
                Value::Dict(ops) => {
                    for (op, arg) in ops {
                        mapping.fields.push((name.clone(), load_combinator(op, arg)?));
                    }
                }
                v => mapping.fields.push((name.clone(), Field::At(num(v)))),
            }
        }
        out.response_mapping.push(mapping);
    }
    for (category, names) in entries(status.get("representation")) {
        out.representation.push((category.clone(), list(names).iter().map(text).collect()));
    }
    Ok(out)
}

fn load_combinator(op: &str, arg: &Value) -> Result<Field, String> {
    Ok(match op {
        "max" => Field::Max(nums(arg)),
        "min" => Field::Min(nums(arg)),
        "if_connected" => Field::IfConnected {
            pairs: nums(arg.get("value")).into_iter().zip(nums(arg.get("status"))).collect(),
            connected: num(arg.get("connected")),
            max: arg.get("reduce").as_str() == Some("max"),
            otherwise: arg.get("otherwise").clone(),
        },
        _ => return Err(format!("unknown response_mapping combinator: {}", pyfmt::repr_str(op))),
    })
}

fn load_parser(spec: &Value) -> Parser {
    let n = |k: &str| num(spec.get(k));
    let kind = text(spec.get("type"));
    let rule = match kind.as_str() {
        "percentage" | "signed_percentage" => {
            let signed = kind == "signed_percentage";
            let round_to = if signed { 0 } else { n("round_to") };
            Rule::Percentage { min: n("perc_min"), max: n("perc_max"), round_to, signed }
        }
        "on_off" => Rule::OnOff { on: n("on") },
        "int_str_mapping" | "int_int_mapping" => {
            let values = entries(spec.get("values"));
            Rule::Mapping(values.map(|(k, v)| (num(&k.as_str().into()), v.clone())).collect())
        }
        _ => Rule::Raw,
    };
    Parser { kind, rule }
}

fn load_probe(q: &Value) -> Option<ProbeQuery> {
    let frame = nums(q.get("frame"));
    let (first, last) = (*frame.first()?, *frame.last()?);
    let fields = entries(q.get("fields")).map(|(k, v)| {
        let v = if v.as_list().is_some() { nums(v).into() } else { num(v).into() };
        (k.clone(), v)
    });
    Some(ProbeQuery {
        name: Some(text(q.get("name"))).filter(|n| !n.is_empty()).unwrap_or_else(|| format!("0x{last:02x}")),
        feature: q.get("reply").as_str() == Some("feature"),
        size: Some(size(q.get("size"))).filter(|n| *n > 0).unwrap_or(64),
        report_id: given(q.get("report_id")).map_or(first, num) as u8,
        fields: fields.collect(),
        frame,
    })
}

fn load_readback(rb: &Value) -> Result<Readback, String> {
    let bytes = |v: &Value| match v {
        Value::List(l) => l.iter().map(|b| num(b) as u8).collect(),
        v => hex_bytes(num(v)),
    };
    let offsets = |v: &Value| match v {
        Value::List(l) => l.iter().map(offset).collect(),
        v => vec![offset(v)],
    };
    let feature = match rb.get("reply") {
        Value::Null => None,
        Value::Str(s) if s.is_empty() || s == "frame" => None,
        Value::Str(s) if s == "feature" => match (rb.get("report_id"), rb.get("size")) {
            (Value::Null, _) | (_, Value::Null) => {
                return Err("settings_readback with reply: feature needs report_id and size".into());
            }
            (id, n) => Some((num(id) as u8, size(n))),
        },
        v => {
            let v = pyfmt::repr(v);
            return Err(format!("settings_readback reply must be 'frame' or 'feature', not {v}"));
        }
    };
    let skip_if_all_zero = match (rb.get("skip_if_all_zero"), offsets(rb.get("skip_if_all_zero"))) {
        (Value::Null, _) => None,
        (_, l) => match l[..] {
            [first, last] if first <= last => Some((first, last)),
            _ => return Err("settings_readback skip_if_all_zero must be [first, last]".into()),
        },
    };
    Ok(Readback {
        request: bytes(rb.get("request")),
        prefix: hex_bytes(num(rb.get("starts_with"))),
        mapping: entries(rb.get("mapping")).map(|(k, v)| (k.clone(), offsets(v))).collect(),
        feature,
        skip_if_all_zero,
        silent: flag(rb.get("silent")),
    })
}

/// None for a type this version does not know: it stays hidden.
fn load_setting(section: &str, name: &str, spec: &Value) -> Result<Option<Setting>, String> {
    let kind = text(spec.get("type"));
    if !["slider", "toggle", "select", "button_group"].contains(&kind.as_str()) {
        return Ok(None);
    }
    let own = |k: &str| matches!(k, "default" | "type" | "update_sequence");
    Ok(Some(Setting {
        name: name.into(),
        section: section.into(),
        kind,
        default: spec.get("default").clone(),
        update_sequence: tokens(spec.get("update_sequence")).map_err(|e| format!("setting {name}: {e}"))?,
        extra: entries(spec).filter(|(k, _)| !own(k)).map(|(k, v)| (k.clone(), v.clone())).collect(),
    }))
}

fn frames(dev: &Value, key: &str) -> Result<Vec<Vec<Token>>, String> {
    list(dev.get(key)).iter().map(|f| tokens(f).map_err(|e| format!("{key}: {e}"))).collect()
}

fn tokens(v: &Value) -> Result<Vec<Token>, String> {
    list(v)
        .iter()
        .map(|e| match e {
            Value::Str(s) if !s.starts_with("0x") && !s.starts_with("0X") => Ok(Token::Symbol(s.clone())),
            Value::Str(_) | Value::Int(_) | Value::Float(_) => Ok(Token::Byte(num(e))),
            _ => Err(format!("invalid frame entry {}", pyfmt::repr(e))),
        })
        .collect()
}

fn given(v: &Value) -> Option<&Value> {
    (!v.is_null()).then_some(v)
}

fn entries(v: &Value) -> impl Iterator<Item = (&String, &Value)> {
    v.as_dict().into_iter().flat_map(Dict::iter)
}

fn list(v: &Value) -> &[Value] {
    v.as_list().unwrap_or(&[])
}

fn nums(v: &Value) -> Vec<i64> {
    list(v).iter().map(num).collect()
}

/// A number, also one spelled as text ("0x20"); 0 for anything else.
pub fn num(v: &Value) -> i64 {
    match v {
        Value::Int(n) => *n,
        Value::Float(f) => *f as i64,
        Value::Str(s) => match s.strip_prefix("0x").or_else(|| s.strip_prefix("0X")) {
            Some(hex) => i64::from_str_radix(hex, 16).unwrap_or(0),
            None => s.trim().parse().unwrap_or(0),
        },
        _ => 0,
    }
}

fn size(v: &Value) -> usize {
    usize::try_from(num(v)).unwrap_or(0)
}

/// An offset into a frame; a negative one is past every frame.
fn offset(v: &Value) -> usize {
    usize::try_from(num(v)).unwrap_or(usize::MAX)
}

fn text(v: &Value) -> String {
    v.as_str().unwrap_or("").to_string()
}

fn flag(v: &Value) -> bool {
    v.as_bool().unwrap_or(false)
}
