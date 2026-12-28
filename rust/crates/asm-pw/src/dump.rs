//! Reading the PipeWire graph.

use crate::{Tools, is_external_output};
use asm_base::{Dict, Value, pyfmt};
use asm_pwlive::Dump;
use indexmap::IndexMap;
use std::borrow::Cow;
use std::collections::{BTreeSet, HashMap, HashSet};
use std::sync::Arc;

/// The start of the clip recorder's stream names.
pub const CLIP_STREAM_PREFIX: &str = "asm-clip-";

/// An object of kind "Node", "Port" or "Link".
pub(crate) fn is_kind(o: &Value, kind: &str) -> bool {
    o.get("type").as_str().and_then(|t| t.strip_prefix("PipeWire:Interface:")) == Some(kind)
}

pub(crate) fn of_kind<'a>(data: &'a Dump, kind: &'a str) -> impl Iterator<Item = &'a Value> {
    data.iter().map(|o| &**o).filter(move |o| is_kind(o, kind))
}

pub(crate) fn prop<'a>(o: &'a Value, key: &str) -> &'a Value {
    o.get("info").get("props").get(key)
}

/// The string property `key`, "" without one.
pub(crate) fn prop_str<'a>(o: &'a Value, key: &str) -> &'a str {
    prop(o, key).as_str().unwrap_or("")
}

pub(crate) fn node_name(o: &Value) -> &str {
    prop_str(o, "node.name")
}

/// An object id; Python's `5.0 == 5` holds here too.
pub(crate) fn id_of(v: &Value) -> Option<i64> {
    match v {
        Value::Int(i) => Some(*i),
        Value::Float(f) if f.is_finite() && f.trunc() == *f => Some(*f as i64),
        _ => None,
    }
}

pub(crate) fn info_id(o: &Value, key: &str) -> Option<i64> {
    id_of(o.get("info").get(key))
}

/// The graph in `pw-dump` output: the array, or the largest of several
/// concatenated ones (pw-dump prints one more when the graph changes under
/// it). None when there is none.
pub fn parse_dump(text: &str) -> Option<Dump> {
    let mut best: Option<Vec<Value>> = None;
    let mut rest = text;
    while let Ok((v, end)) = Value::loads_prefix(rest) {
        if let Value::List(l) = v
            && best.as_ref().is_none_or(|b| l.len() > b.len())
        {
            best = Some(l);
        }
        rest = &rest[end..];
    }
    best.map(|l| l.into_iter().map(Arc::new).collect())
}

fn ids_named(data: &Dump, name: &str) -> Vec<i64> {
    if name.is_empty() {
        return Vec::new();
    }
    of_kind(data, "Node").filter(|o| node_name(o) == name).filter_map(|o| id_of(o.get("id"))).collect()
}

/// The id of the only node called `name`; None for none or several.
pub fn resolve_unique_node_id(data: &Dump, name: &str) -> Option<i64> {
    match ids_named(data, name)[..] {
        [id] => Some(id),
        _ => None,
    }
}

/// The same, saying so in the log when the name is ambiguous.
pub(crate) fn resolve_logged(data: &Dump, name: &str, caller: &str) -> Option<i64> {
    let mut ids = ids_named(data, name);
    if ids.len() > 1 {
        ids.sort_unstable();
        log::error!(
            "{caller}: refusing to link: {} is a duplicate node.name in the graph (ids {ids:?})",
            pyfmt::repr_str(name)
        );
        return None;
    }
    ids.first().copied()
}

/// audio.channel -> port id, in graph order.
pub type Ports = IndexMap<String, i64>;

/// A node's ports in `direction` ("in" / "out") that have a known channel.
pub fn node_ports(data: &Dump, node_id: i64, direction: &str) -> Ports {
    of_kind(data, "Port")
        .filter(|o| id_of(prop(o, "node.id")) == Some(node_id))
        .filter(|o| prop_str(o, "port.direction") == direction)
        .filter(|o| !matches!(prop_str(o, "audio.channel"), "" | "UNK"))
        .filter_map(|o| Some((prop_str(o, "audio.channel").to_string(), id_of(o.get("id"))?)))
        .collect()
}

pub fn pw_node_exists(name: &str, data: &Dump) -> bool {
    of_kind(data, "Node").any(|o| prop(o, "node.name").as_str() == Some(name))
}

/// One of ASM's own chain nodes (or a SteamOS device loopback), never an
/// application.
pub fn is_asm_internal_stream(name: &str) -> bool {
    ["effect_output.", "effect_input.", CLIP_STREAM_PREFIX, "alsa_loopback_stream.", "alsa_loopback_device."]
        .iter()
        .any(|p| name.starts_with(p))
        || matches!(
            name,
            "Arctis_Game_sink_out" | "Arctis_Chat_sink_out" | "Arctis_Media_sink_out" | "Arctis_Aux_sink_out"
        )
}

/// An application's output stream that does not go through pipewire-pulse.
#[derive(Clone, Debug, PartialEq)]
pub struct NativeStream {
    pub id: i64,
    pub app_name: String,
    pub pid: String,
    pub props: Dict,
    /// The sink it is linked to.
    pub sink_name: Option<String>,
    pub sink_id: Option<i64>,
}

pub fn native_streams(data: &Dump) -> Vec<NativeStream> {
    let mut sinks: HashMap<i64, &str> = HashMap::new();
    let mut streams: IndexMap<i64, NativeStream> = IndexMap::new();
    for o in data {
        let Some(id) = id_of(o.get("id")) else { continue };
        match prop_str(o, "media.class") {
            "Audio/Sink" => {
                sinks.insert(id, node_name(o));
            }
            "Stream/Output/Audio" => {
                if prop_str(o, "client.api") == "pipewire-pulse" || is_asm_internal_stream(node_name(o)) {
                    continue;
                }
                let app = ["application.name", "application.process.binary", "node.name"]
                    .iter()
                    .map(|k| prop(o, k))
                    .find(|v| v.truthy());
                let (Some(app), Value::Dict(props)) = (app, o.get("info").get("props")) else { continue };
                let s = NativeStream {
                    id, app_name: pyfmt::str(app), pid: String::new(), props: props.clone(), sink_name: None,
                    sink_id: None,
                };
                streams.insert(id, s);
            }
            _ => {}
        }
    }
    // PipeWire's ALSA plugin names the process on the client only, so a Wine
    // game that plays through it could not be told from any other program.
    let clients: HashMap<i64, &Value> =
        of_kind(data, "Client").filter_map(|o| Some((id_of(o.get("id"))?, o))).collect();
    for s in streams.values_mut() {
        if let Some(client) = s.props.get("client.id").and_then(id_of).and_then(|id| clients.get(&id)) {
            for key in ["application.process.binary", "application.process.id", "pipewire.sec.pid"] {
                let value = prop(client, key);
                if value.truthy() && !s.props.get(key).is_some_and(Value::truthy) {
                    s.props.insert(key.into(), value.clone());
                }
            }
        }
        s.pid = s.props.get("application.process.id").map_or_else(|| "0".into(), pyfmt::str);
    }
    for o in of_kind(data, "Link") {
        let (Some(src), Some(dst)) = (info_id(o, "output-node-id"), info_id(o, "input-node-id")) else {
            continue;
        };
        if let (Some(s), Some(name)) = (streams.get_mut(&src), sinks.get(&dst)) {
            s.sink_name = Some(name.to_string());
            s.sink_id = Some(dst);
        }
    }
    streams.into_values().collect()
}

fn channel_of_sink(name: &str) -> Option<&'static str> {
    Some(match name {
        "Arctis_Game" => "game",
        "Arctis_Chat" => "chat",
        "Arctis_Media" => "media",
        "Arctis_Aux" => "aux",
        "effect_input.sonar-output-eq" => "output",
        _ => return None,
    })
}

/// The ASM channels a running application is linked into.
pub(crate) fn playing_channels_of(data: &Dump) -> BTreeSet<&'static str> {
    let mut sinks: HashMap<i64, &str> = HashMap::new();
    let mut running: HashSet<i64> = HashSet::new();
    for o in of_kind(data, "Node") {
        let Some(id) = id_of(o.get("id")) else { continue };
        let name = node_name(o);
        match prop_str(o, "media.class") {
            "Audio/Sink" => {
                let external = || {
                    is_external_output(name, prop_str(o, "device.vendor.id"), false).then_some("output")
                };
                if let Some(ch) = channel_of_sink(name).or_else(external) {
                    sinks.insert(id, ch);
                }
            }
            "Stream/Output/Audio"
                if o.get("info").get("state").as_str() == Some("running")
                    && !is_asm_internal_stream(name) =>
            {
                running.insert(id);
            }
            _ => {}
        }
    }
    of_kind(data, "Link")
        .filter(|o| info_id(o, "output-node-id").is_some_and(|i| running.contains(&i)))
        .filter_map(|o| sinks.get(&info_id(o, "input-node-id")?).copied())
        .collect()
}

/// Whether an application's stream plays. ASM's own nodes run in silence as
/// well.
pub fn application_plays(data: &Dump) -> bool {
    of_kind(data, "Node").any(|o| {
        o.get("info").get("state").as_str() == Some("running")
            && prop_str(o, "media.class").starts_with("Stream/Output/Audio")
            && !["effect_", "Arctis_", "ds5_"].iter().any(|p| node_name(o).starts_with(p))
            && ["application.name", "application.process.binary"].iter().any(|k| prop(o, k).truthy())
    })
}

/// Whether the filter-chain runs: its nodes are there.
pub fn has_effects(data: &Dump) -> bool {
    of_kind(data, "Node").any(|o| node_name(o).starts_with("effect_input."))
}

/// (node.name, node.nick) of the sinks, for [`crate::resolve_device_name`].
pub fn node_candidates(data: &Dump) -> Vec<(String, String)> {
    data.iter()
        .filter(|o| prop_str(o, "media.class") == "Audio/Sink" && prop(o, "node.name").truthy())
        .map(|o| (pyfmt::str(prop(o, "node.name")), prop_str(o, "node.nick").to_string()))
        .collect()
}

/// Whether a sink carries an undecoded stream (Dolby, DTS).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum PassthroughState {
    None,
    Active,
    /// In passthrough mode with no application left on it: silent for
    /// everything else.
    Stuck,
}

/// What a node's params were read for: a new format means new ports, and a
/// stream gets its format before it runs.
#[derive(Clone, Debug, PartialEq)]
pub(crate) struct NodeStamp {
    serial: Value,
    state: Value,
    ports: Vec<i64>,
}

impl Tools {
    /// The graph; None when it could not be read.
    pub fn pw_dump_or_none(&self) -> Option<Dump> {
        match self.live.as_ref().and_then(|l| l.dump()) {
            Some(d) => Some(d),
            None => self.run_pw_dump(),
        }
    }

    /// The graph as it is right after a change of our own, which the live
    /// one may not have heard of yet; empty when it could not be read.
    pub fn fresh_dump(&self) -> Dump {
        self.run_pw_dump().unwrap_or_default()
    }

    fn run_pw_dump(&self) -> Option<Dump> {
        match self.run(3.0, &["pw-dump"]) {
            Ok(r) => {
                let d = parse_dump(&r.out());
                if d.is_none() {
                    log::warn!("pw-dump failed: unparseable output");
                }
                d
            }
            Err(e) => {
                log::warn!("pw-dump failed: {e}");
                None
            }
        }
    }

    /// The graph; empty when it could not be read.
    pub fn pw_dump(&self) -> Dump {
        self.pw_dump_or_none().unwrap_or_default()
    }

    /// `data`, or the graph now.
    pub(crate) fn dump_or<'a>(&self, data: Option<&'a Dump>) -> Cow<'a, Dump> {
        data.map_or_else(|| Cow::Owned(self.pw_dump()), Cow::Borrowed)
    }

    pub fn node_input_channel_count(&self, name: &str, data: Option<&Dump>) -> Option<usize> {
        let data = self.dump_or(data);
        let id = resolve_logged(&data, name, "node_input_channel_count")?;
        Some(node_ports(&data, id, "in").len()).filter(|n| *n > 0)
    }

    /// The entries of a node's param `name`. The live graph has no params:
    /// they are then asked for, once per state of the node.
    fn node_param(&self, data: &Dump, node: &Value, name: &str) -> Vec<Value> {
        let list = |params: &Value| params.get(name).as_list().unwrap_or(&[]).to_vec();
        let own = node.get("info").get("params");
        let Some(id) = node.get("id").as_i64() else { return list(own) };
        if !own.is_null() || self.live.is_none() {
            return list(own);
        }
        let stamp = NodeStamp {
            serial: prop(node, "object.serial").clone(),
            state: node.get("info").get("state").clone(),
            ports: of_kind(data, "Port")
                .filter(|p| id_of(prop(p, "node.id")) == Some(id))
                .filter_map(|p| p.get("id").as_i64())
                .collect(),
        };
        if let Some((s, params)) = self.state().params.get(&id)
            && *s == stamp
        {
            return list(params);
        }
        let Ok(r) = self.run(3.0, &["pw-dump", &id.to_string()]) else { return Vec::new() };
        let got = parse_dump(&r.out()).unwrap_or_default();
        let Some(o) = got.iter().find(|o| o.get("id").as_i64() == Some(id)) else {
            return Vec::new();
        };
        let params = o.get("info").get("params").clone();
        let out = list(&params);
        let mut st = self.state();
        st.params.retain(|i, _| data.iter().any(|o| o.get("id").as_i64() == Some(*i)));
        st.params.insert(id, (stamp, params));
        out
    }

    /// Whether anything linked into the sink `name` has more than 2 channels.
    pub fn sink_has_multichannel_stream(&self, name: &str, data: Option<&Dump>) -> bool {
        let data = self.dump_or(data);
        let Some(sink) = resolve_logged(&data, name, "sink_has_multichannel_stream") else {
            return false;
        };
        let sources: HashSet<i64> = of_kind(&data, "Link")
            .filter(|o| info_id(o, "input-node-id") == Some(sink))
            .filter_map(|o| info_id(o, "output-node-id"))
            .collect();
        data.iter().filter(|o| id_of(o.get("id")).is_some_and(|i| sources.contains(&i))).any(|o| {
            let formats = self.node_param(&data, o, "Format");
            formats.iter().any(|f| f.get("channels").as_f64().is_some_and(|c| c > 2.0))
        })
    }

    pub fn passthrough_state(&self, data: &Dump, sink: &str) -> PassthroughState {
        let node = of_kind(data, "Node")
            .find(|o| prop_str(o, "media.class") == "Audio/Sink" && prop(o, "node.name").as_str() == Some(sink));
        let Some(node) = node else { return PassthroughState::None };
        let is = |c: &Value, k: &str, want: &str| c.get(k).as_str().is_some_and(|s| s.eq_ignore_ascii_case(want));
        if !self
            .node_param(data, node, "PortConfig")
            .iter()
            .any(|c| is(c, "direction", "input") && is(c, "mode", "passthrough"))
        {
            return PassthroughState::None;
        }
        let id = id_of(node.get("id"));
        let names: HashMap<i64, &str> = of_kind(data, "Node")
            .filter_map(|o| Some((id_of(o.get("id"))?, node_name(o))))
            .collect();
        let from_app = of_kind(data, "Link").filter(|l| info_id(l, "input-node-id") == id).any(|l| {
            let from = info_id(l, "output-node-id").and_then(|i| names.get(&i));
            !is_asm_internal_stream(from.copied().unwrap_or(""))
        });
        if from_app { PassthroughState::Active } else { PassthroughState::Stuck }
    }

    /// [`playing_channels_of`] the graph now; None when it cannot be read.
    pub fn playing_channels(&self) -> Option<BTreeSet<&'static str>> {
        self.pw_dump_or_none().map(|d| playing_channels_of(&d))
    }
}

#[cfg(test)]
mod effects_tests {
    use super::*;

    #[test]
    fn the_effects_are_told_by_their_nodes() {
        let graph = |name: &str| {
            let json = format!(
                r#"[{{"id":1,"type":"PipeWire:Interface:Node","info":{{"props":{{"node.name":"{name}"}}}}}}]"#
            );
            parse_dump(&json).unwrap()
        };
        assert!(has_effects(&graph("effect_input.sonar-game-eq")));
        assert!(!has_effects(&graph("Arctis_Game")));
    }
}
