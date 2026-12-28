//! Linking nodes, cutting links, and node parameters.

use crate::dump::{id_of, info_id, node_name, of_kind, prop, prop_str, resolve_logged, resolve_unique_node_id};
use crate::{Ports, Result, Tools, node_ports};
use asm_base::{Output, Value, pyfmt};
use asm_pwlive::Dump;
use regex::Regex;
use std::borrow::Cow;
use std::cmp::Ordering;
use std::collections::{BTreeSet, HashMap, HashSet};
use std::sync::LazyLock;

/// A refused pair or node is repaired at most this often.
const REPAIR_RETRY_S: f64 = 60.0;
/// rwxml, in octal as pw-cli reads it.
const PERM_RWXML: &str = "0730";

fn asm_owned(name: &str) -> bool {
    ["Arctis_", "effect_input.sonar-", "effect_output.sonar-", "effect_input.virtual-surround",
        "effect_output.virtual-surround"]
        .iter()
        .any(|p| name.starts_with(p))
}

/// How pw-link explained a failure.
fn says(r: &Output, what: &str) -> bool {
    r.err().to_lowercase().contains(what)
}

/// Whether PipeWire refused the operation for lack of permission.
pub fn is_link_denied(r: &Output) -> bool {
    says(r, "not permitted")
}

fn not_found(r: &Output) -> bool {
    says(r, "no such file or directory")
}

/// A link that is there already is a success.
fn existing_is_ok(mut r: Output, delete: bool) -> Output {
    if !delete && !r.ok() && says(&r, "file exists") {
        r.code = 0;
    }
    r
}

/// The client owning a node, and the node's name.
fn node_owner(node: i64, data: &Dump) -> Option<(String, &str)> {
    let o = of_kind(data, "Node").find(|o| id_of(o.get("id")) == Some(node))?;
    let owner = prop(o, "client.id");
    (!owner.is_null()).then(|| (pyfmt::str(owner), node_name(o)))
}

fn port_node(port: i64, data: &Dump) -> Option<i64> {
    let o = of_kind(data, "Port").find(|o| id_of(o.get("id")) == Some(port))?;
    pyfmt::int_of(prop(o, "node.id"))
}

/// Object id (or "default") -> its permission letters, from
/// `pw-cli get-permissions`.
pub(crate) fn parse_permissions(stdout: &str) -> HashMap<String, String> {
    static LINE: LazyLock<Regex> =
        LazyLock::new(|| Regex::new(r"^\s*(default|[0-9]+):\s*([rwxml-]{5})\s*$").unwrap());
    pyfmt::splitlines(stdout)
        .into_iter()
        .filter_map(|l| LINE.captures(l))
        .map(|c| (c[1].to_string(), c[2].to_string()))
        .collect()
}

/// Whether a pw-cli call worked: it exits 0 even when refused, and prints
/// about objects that vanished while it listed the registry.
fn pw_cli_ok(r: &Output) -> bool {
    static RACE: LazyLock<Regex> =
        LazyLock::new(|| Regex::new(r"\bno global [0-9]+|\bunknown resource [0-9]+ op:").unwrap());
    r.ok()
        && pyfmt::splitlines(&r.err())
            .into_iter()
            .all(|l| pyfmt::strip(l).is_empty() || RACE.is_match(l))
}

/// One filter-chain control and its value: ("bq0:Gain", 6.0).
pub type Control = (String, f64);

pub(crate) fn filter_params(controls: &[Control]) -> String {
    let parts: Vec<_> =
        controls.iter().map(|(k, v)| format!("\"{k}\" {}", pyfmt::float(*v))).collect();
    parts.join(" ")
}

/// Known positions first, then AUX by number, then the rest by name.
pub(crate) fn channel_cmp(a: &str, b: &str) -> Ordering {
    const ORDER: [&str; 10] = ["FL", "FR", "FC", "LFE", "RL", "RR", "SL", "SR", "RC", "MONO"];
    fn key(c: &str) -> (usize, u64, &str) {
        if let Some(i) = ORDER.iter().position(|x| *x == c) {
            return (0, i as u64, c);
        }
        match c.strip_prefix("AUX").and_then(|n| n.parse().ok()) {
            Some(n) => (1, n, c),
            None => (2, 0, c),
        }
    }
    key(a).cmp(&key(b))
}

/// Which output port feeds which input port: by channel name, with 7.1's
/// sides and rears folded into 5.1's, else by position (#129).
pub fn resolve_channel_pairs(out: &Ports, input: &Ports) -> Vec<(i64, i64)> {
    const FOLD: [(&str, &str); 4] = [("SL", "RL"), ("SR", "RR"), ("RL", "SL"), ("RR", "SR")];
    let mut pairs: Vec<_> =
        out.iter().filter_map(|(ch, o)| Some((*o, *input.get(ch)?))).collect();
    if !pairs.is_empty() {
        for (from, to) in FOLD {
            if let (Some(o), None, Some(i)) = (out.get(from), input.get(from), input.get(to)) {
                pairs.push((*o, *i));
            }
        }
        return pairs;
    }
    let sorted = |p: &Ports| {
        let mut l: Vec<_> = p.iter().map(|(k, v)| (k.clone(), *v)).collect();
        l.sort_by(|a, b| channel_cmp(&a.0, &b.0));
        l
    };
    sorted(out).into_iter().zip(sorted(input)).map(|((_, o), (_, i))| (o, i)).collect()
}

/// What linking two nodes did.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct LinkOutcome {
    pub created: usize,
    pub total: usize,
    pub denied: usize,
}

pub(crate) fn parse_xrun_counts(stdout: &str, fragments: &[&str]) -> HashMap<String, i64> {
    pyfmt::splitlines(stdout)
        .into_iter()
        .filter_map(|line| {
            let f: Vec<&str> = line.split_whitespace().collect();
            let name = *f.last()?;
            if f.len() < 10 || !fragments.iter().any(|frag| name.contains(frag)) {
                return None;
            }
            Some((name.to_string(), pyfmt::int(f[8])?))
        })
        .collect()
}

/// A link's (output port, input port).
fn link_ports(o: &Value) -> Option<(i64, i64)> {
    Some((id_of(prop(o, "link.output.port"))?, id_of(prop(o, "link.input.port"))?))
}

fn by_position(out: &Ports, input: &Ports) -> bool {
    !out.keys().any(|ch| input.contains_key(ch))
}

fn is_output(data: &Dump, node: i64) -> bool {
    of_kind(data, "Node")
        .any(|o| id_of(o.get("id")) == Some(node) && prop_str(o, "media.class") == "Audio/Sink")
}

fn name_of(data: &Dump, node: i64) -> Option<&str> {
    of_kind(data, "Node").find(|o| id_of(o.get("id")) == Some(node)).map(node_name)
}

/// The names of the nodes that links from (`forward`) or to a node lead to.
fn neighbours<'a>(data: &'a Dump, node: &str, forward: bool) -> impl Iterator<Item = &'a str> {
    let (own, other) = ("link.output.node", "link.input.node");
    let (own, other) = if forward { (own, other) } else { (other, own) };
    let id = resolve_unique_node_id(data, node);
    let links = of_kind(data, "Link").filter(move |o| id.is_some() && id_of(prop(o, own)) == id);
    links.filter_map(move |o| name_of(data, id_of(prop(o, other))?))
}

/// A node that `node` plays into.
pub fn link_target<'a>(data: &'a Dump, node: &str) -> Option<&'a str> {
    neighbours(data, node, true).next()
}

/// A node that feeds `node`.
pub fn link_source<'a>(data: &'a Dump, node: &str) -> Option<&'a str> {
    neighbours(data, node, false).next()
}

/// The one node that `node` plays into, if every channel is linked there as
/// [`Tools::ensure_loopback_link`] does it.
pub fn sole_target<'a>(data: &'a Dump, node: &str) -> Option<&'a str> {
    let from = resolve_unique_node_id(data, node)?;
    let mut to = None;
    let mut made = HashSet::new();
    for o in of_kind(data, "Link").filter(|o| id_of(prop(o, "link.output.node")) == Some(from)) {
        let next = id_of(prop(o, "link.input.node"))?;
        if is_broken(o) || to.is_some_and(|to| to != next) {
            return None;
        }
        to = Some(next);
        made.insert(link_ports(o)?);
    }
    let name = name_of(data, to?)?;
    resolve_unique_node_id(data, name)?;
    let pairs = resolve_channel_pairs(&node_ports(data, from, "out"), &node_ports(data, to?, "in"));
    (pairs.into_iter().collect::<HashSet<_>>() == made).then_some(name)
}

fn is_broken(link: &Value) -> bool {
    matches!(link.get("info").get("state").as_str(), Some("error" | "unlinked"))
}

/// A link into a capture.
struct CaptureLink {
    from: Option<i64>,
    ports: (i64, i64),
    broken: bool,
}

fn capture_links(data: &Dump, capture: i64) -> Vec<CaptureLink> {
    of_kind(data, "Link")
        .filter(|o| id_of(prop(o, "link.input.node")) == Some(capture))
        .filter_map(|o| {
            Some(CaptureLink {
                from: id_of(prop(o, "link.output.node")),
                ports: link_ports(o)?,
                broken: is_broken(o),
            })
        })
        .collect()
}

/// What feeds a capture: (node, its channel, the capture's channel). By
/// names, as ids are used again.
pub type CaptureRoute = BTreeSet<(String, String, String)>;

/// None when a part of it has no name of its own.
pub fn capture_route(data: &Dump, capture: &str) -> Option<CaptureRoute> {
    let to = resolve_unique_node_id(data, capture)?;
    let channel = |ports: &Ports, id| ports.iter().find(|(_, p)| **p == id).map(|(c, _)| c.clone());
    let inputs = node_ports(data, to, "in");
    let links = capture_links(data, to);
    let links = links.iter().filter(|l| !l.broken).map(|l| {
        let from = l.from?;
        let name = name_of(data, from)?;
        resolve_unique_node_id(data, name)?;
        Some((name.into(), channel(&node_ports(data, from, "out"), l.ports.0)?, channel(&inputs, l.ports.1)?))
    });
    links.collect()
}

impl Tools {
    /// `pw-link [-d] <out> <in>`, through the host when this container does
    /// not see the ports (#181).
    pub fn pw_link(&self, out: i64, input: i64, delete: bool) -> Result<Output> {
        let (o, i) = (out.to_string(), input.to_string());
        let argv: Vec<&str> =
            if delete { vec!["pw-link", "-d", &o, &i] } else { vec!["pw-link", &o, &i] };
        let config = format!("PIPEWIRE_CONFIG_NAME={}", self.pipewire_config_name);
        let on_host = || {
            let mut l: Vec<&str> = self.host_exec.iter().map(String::as_str).collect();
            if !self.pipewire_config_name.is_empty() {
                l.extend(["env", &config]);
            }
            l.extend(&argv);
            self.run(3.0, &l).map(|r| existing_is_ok(r, delete))
        };
        if !self.host_exec.is_empty() && self.state().host_link_works {
            return on_host();
        }
        let r = existing_is_ok(self.run(3.0, &argv)?, delete);
        if self.host_exec.is_empty() || !not_found(&r) {
            return Ok(r);
        }
        if self.state().host_link_logged.insert((o.clone(), i.clone())) {
            log::warn!(
                "pw-link inside the container could not see the ports; linked from the host instead (#181): {o} -> {i}"
            );
        }
        let Ok(mut h) = on_host() else { return Ok(r) };
        if h.ok() && !not_found(&h) {
            self.state().host_link_works = true;
        } else if h.ok() {
            h.code = 1;
        }
        Ok(h)
    }

    /// Raises the ASM clients at both ends of a refused link to rwxml
    /// (#181); true when the link is worth retrying.
    pub fn grant_link_permissions(&self, out_port: i64, in_port: i64) -> bool {
        let now = self.clock.monotonic();
        {
            let mut st = self.state();
            let last = st.link_repairs.get(&(out_port, in_port));
            if last.is_some_and(|t| now - t < REPAIR_RETRY_S) {
                return false;
            }
            st.link_repairs.retain(|_, t| now - *t < REPAIR_RETRY_S);
            st.link_repairs.insert((out_port, in_port), now);
        }
        if !self.runner.look_path("pw-cli") {
            return false;
        }
        let data = self.pw_dump();
        let nodes: Vec<i64> =
            [out_port, in_port].iter().filter_map(|p| port_node(*p, &data)).collect();
        let owners: BTreeSet<String> = nodes
            .iter()
            .filter_map(|n| node_owner(*n, &data))
            .filter(|(_, name)| asm_owned(name))
            .map(|(owner, _)| owner)
            .collect();
        let objects: Vec<i64> = nodes.into_iter().chain([out_port, in_port]).collect();
        let granted = self.grant_owners(&owners, &objects);
        if granted {
            log::warn!("Link was refused by PipeWire; granted link permission and retrying (#181)");
        }
        granted
    }

    fn grant_owners(&self, owners: &BTreeSet<String>, objects: &[i64]) -> bool {
        let mut seen = HashSet::new();
        let objects: Vec<String> =
            objects.iter().filter(|o| seen.insert(**o)).map(i64::to_string).collect();
        let mut granted = false;
        for owner in owners {
            let grant = |id: &str| {
                self.run(5.0, &["pw-cli", "--", "permissions", owner, id, PERM_RWXML])
            };
            let mut worked = match grant("-1") {
                Ok(r) => pw_cli_ok(&r),
                Err(e) => {
                    log::warn!("could not grant permissions to client {owner}: {e}");
                    continue;
                }
            };
            for id in &objects {
                worked |= grant(id).is_ok_and(|r| pw_cli_ok(&r));
            }
            granted |= worked && self.grant_took_effect(owner, &objects);
        }
        granted
    }

    fn grant_took_effect(&self, owner: &str, objects: &[String]) -> bool {
        let perms = match self.run(5.0, &["pw-cli", "--", "get-permissions", owner]) {
            Ok(r) => parse_permissions(&r.out()),
            Err(_) => return true,
        };
        let readable =
            |k: &String| perms.get(k).or(perms.get("default")).is_some_and(|p| p.contains('r'));
        let missing: Vec<_> = objects.iter().filter(|k| !readable(k)).collect();
        if perms.is_empty() || missing.is_empty() {
            return true;
        }
        log::warn!(
            "Permission grant to client {owner} did not take effect on objects {missing:?} (#181)"
        );
        false
    }

    /// The same for a refused set-param on the node `name`.
    pub(crate) fn grant_props_permissions(&self, name: &str, data: &Dump) -> bool {
        let now = self.clock.monotonic();
        {
            let mut st = self.state();
            if st.props_repairs.get(name).is_some_and(|t| now - t < REPAIR_RETRY_S) {
                return false;
            }
            st.props_repairs.insert(name.to_string(), now);
        }
        if !self.runner.look_path("pw-cli") || !asm_owned(name) {
            return false;
        }
        let node = of_kind(data, "Node").find(|o| node_name(o) == name);
        let Some(node) = node.and_then(|o| id_of(o.get("id"))) else { return false };
        let Some((owner, _)) = node_owner(node, data) else { return false };
        let granted = self.grant_owners(&BTreeSet::from([owner.clone()]), &[node]);
        if granted {
            log::warn!(
                "set-param on {name} was refused by PipeWire; granted permission to client {owner} and retrying (#181)"
            );
        }
        granted
    }

    /// Sets PipeWire's clock.force-quantum; 0 releases it.
    pub fn apply_force_quantum(&self, quantum: i64) -> bool {
        if !self.runner.look_path("pw-metadata") {
            return false;
        }
        let q = quantum.to_string();
        match self.run(5.0, &["pw-metadata", "-n", "settings", "0", "clock.force-quantum", &q]) {
            Ok(r) if r.ok() => true,
            Ok(r) => {
                let err = r.err();
                log::warn!("pw-metadata clock.force-quantum {q} failed: {}", pyfmt::strip(&err));
                false
            }
            Err(e) => {
                log::warn!("Could not set clock.force-quantum to {q}: {e}");
                false
            }
        }
    }

    /// The error count `pw-top` shows per node whose name contains one of
    /// `fragments`; empty means "no information".
    pub fn get_xrun_counts(&self, fragments: &[&str]) -> HashMap<String, i64> {
        if !self.runner.look_path("pw-top") {
            return HashMap::new();
        }
        match self.run(10.0, &["pw-top", "-b", "-n", "1"]) {
            Ok(r) if r.ok() => parse_xrun_counts(&r.out(), fragments),
            _ => HashMap::new(),
        }
    }

    /// Destroys the links `doomed` picks; returns how many.
    fn destroy_links(&self, data: &Dump, doomed: impl Fn(&Value) -> bool) -> usize {
        of_kind(data, "Link")
            .filter(|o| doomed(o))
            .filter(|o| {
                self.run(2.0, &["pw-cli", "destroy", &pyfmt::str(o.get("id"))])
                    .is_ok()
            })
            .count()
    }

    /// Cuts every link of the filter-chain nodes, before they are restarted.
    pub fn quiesce_filter_chain(&self) -> usize {
        let data = self.pw_dump();
        let ids: HashSet<i64> = of_kind(&data, "Node")
            .filter(|o| {
                let n = node_name(o);
                n.starts_with("effect_input.") || n.starts_with("effect_output.")
            })
            .filter_map(|o| id_of(o.get("id")))
            .collect();
        self.destroy_links(&data, |o| {
            ["output-node-id", "input-node-id"]
                .iter()
                .any(|k| info_id(o, k).is_some_and(|i| ids.contains(&i)))
        })
    }

    /// Cuts every link into one of the nodes `targets` (#180).
    pub fn unlink_last_hop_into(&self, targets: &[&str], data: Option<&Dump>) -> usize {
        let data = self.dump_or(data);
        let ids: HashSet<i64> = of_kind(&data, "Node")
            .filter(|o| !node_name(o).is_empty() && targets.contains(&node_name(o)))
            .filter_map(|o| id_of(o.get("id")))
            .collect();
        self.destroy_links(&data, |o| info_id(o, "input-node-id").is_some_and(|i| ids.contains(&i)))
    }

    /// Cuts every link leaving the node `name`.
    pub fn destroy_links_from(&self, data: &Dump, name: &str) -> usize {
        let ids: HashSet<i64> = of_kind(data, "Node")
            .filter(|o| node_name(o) == name)
            .filter_map(|o| id_of(o.get("id")))
            .collect();
        self.destroy_links(data, |o| info_id(o, "output-node-id").is_some_and(|i| ids.contains(&i)))
    }

    /// Sets controls of a filter-chain node, repairing its permissions once
    /// if refused (#181).
    pub fn set_filter_controls(&self, node: &str, controls: &[Control]) -> bool {
        if controls.is_empty() {
            return true;
        }
        let data = self.pw_dump();
        let found = of_kind(&data, "Node").find(|o| node_name(o) == node);
        let Some(id) = found.and_then(|o| id_of(o.get("id"))) else { return false };
        let params = filter_params(controls);
        let set = || {
            let pod = format!("{{ params = [ {params} ] }}");
            self.run(3.0, &["pw-cli", "set-param", &id.to_string(), "Props", &pod])
        };
        let Ok(mut r) = set() else { return false };
        if is_link_denied(&r) && self.grant_props_permissions(node, &data) {
            match set() {
                Ok(again) => r = again,
                Err(_) => return false,
            }
        }
        // pw-cli exits 0 even when the server refuses.
        if !r.ok() || says(&r, "error") {
            log::warn!(
                "set_filter_controls: pw-cli set-param failed on {node} ({params}): {}", pyfmt::strip(&r.err())
            );
            return false;
        }
        true
    }

    /// Asks WirePlumber to move a native stream to the sink `target`.
    pub fn move_native_stream(&self, stream: i64, target: &str, data: Option<&Dump>) -> bool {
        let data = self.dump_or(data);
        let sink = data
            .iter()
            .find(|o| prop_str(o, "media.class") == "Audio/Sink" && node_name(o) == target);
        let Some(id) = sink.and_then(|o| id_of(o.get("id"))) else {
            log::warn!("Sink {target} not found");
            return false;
        };
        match self.run(3.0, &["pw-metadata", &stream.to_string(), "target.node", &id.to_string()]) {
            Ok(r) if r.ok() => {
                log::info!("Moved native stream {stream} -> {target} (id={id})");
                true
            }
            Ok(r) => {
                log::warn!("pw-metadata failed: exit status {}", r.code);
                false
            }
            Err(e) => {
                log::warn!("pw-metadata failed: {e}");
                false
            }
        }
    }

    /// Links `playback`'s outputs to `target` channel for channel and cuts
    /// its links to anything else. The outcome is None when nothing could be
    /// tried.
    pub fn ensure_loopback_link(
        &self, playback: &str, target: &str, data: Option<&Dump>,
    ) -> (bool, Option<LinkOutcome>) {
        const WHAT: &str = "ensure_loopback_link";
        let data = self.dump_or(data);
        let from = resolve_logged(&data, playback, WHAT);
        let to = resolve_logged(&data, target, WHAT);
        let (Some(from), Some(to)) = (from, to) else { return (false, None) };
        let hop = Hop {
            what: WHAT, from, to, from_name: playback, to_name: target,
            repair: true,
        };
        if hop.ports(&data).is_none() {
            log::warn!("{WHAT}: no matchable ports between {playback} and {target}");
            return (false, None);
        }
        let Some((ok, outcome)) = self.link_hop(&data, &hop) else { return (false, None) };
        if outcome.created > 0 {
            log::info!(
                "{WHAT}: '{playback}' → '{target}' ({}/{} channels linked)", outcome.created, outcome.total
            );
        }
        (ok, Some(outcome))
    }

    /// Feeds `capture` from the microphone `source` and nothing else
    /// (#127). Other uses of the microphone are left alone. Without `data`
    /// the graph is read, and read again to see that it worked.
    pub fn ensure_capture_link(&self, source: &str, capture: &str, data: Option<&Dump>) -> bool {
        const WHAT: &str = "ensure_capture_link";
        let verify = data.is_none();
        let data = data.map_or_else(|| Cow::Owned(self.fresh_dump()), Cow::Borrowed);
        let from = resolve_logged(&data, source, WHAT);
        let to = resolve_logged(&data, capture, WHAT);
        let Some(from) = from else { return false };
        if is_output(&data, from) {
            log::error!("{WHAT}: refusing to feed {capture} from the monitor of the output {source}");
            return false;
        }
        let Some(to) = to else { return false };
        let hop = Hop {
            what: WHAT, from, to, from_name: source, to_name: capture,
            repair: false,
        };
        let Some((out, input)) = hop.ports(&data) else { return false };
        let pairs = resolve_channel_pairs(&out, &input);
        let mut existing = HashSet::new();
        let mut stray = Vec::new();
        for l in capture_links(&data, to) {
            if l.from == Some(from) && !l.broken {
                existing.insert(l.ports);
            } else {
                stray.push(l.ports);
            }
        }
        // Never a second microphone on top of one that could not be cut. The
        // link may have gone by itself, so the graph has the last word.
        for (o, i) in &stray {
            match self.pw_link(*o, *i, true) {
                Ok(r) if r.ok() => {}
                Ok(_) if verify => break,
                _ => return false,
            }
        }
        if !stray.is_empty() && !self.is_fed(&hop, &pairs, false) {
            return false;
        }
        let Some((ok, outcome)) = self.make_links(&hop, &pairs, &existing, by_position(&out, &input)) else { return false };
        if verify && (outcome.created > 0 || !stray.is_empty()) {
            return self.is_fed(&hop, &pairs, true);
        }
        ok
    }

    /// Whether nothing but the source of `hop` feeds its capture now, and if
    /// `complete` all of `pairs` do.
    fn is_fed(&self, hop: &Hop, pairs: &[(i64, i64)], complete: bool) -> bool {
        let data = self.fresh_dump();
        let still = |name, id| resolve_unique_node_id(&data, name) == Some(id);
        if !still(hop.from_name, hop.from) || !still(hop.to_name, hop.to) || is_output(&data, hop.from) {
            return false;
        }
        // Port ids are used again.
        let Some((out, input)) = hop.ports(&data) else { return false };
        let set = |p: &[(i64, i64)]| p.iter().copied().collect::<HashSet<_>>();
        if set(&resolve_channel_pairs(&out, &input)) != set(pairs) {
            return false;
        }
        let links = capture_links(&data, hop.to);
        if links.iter().any(|l| l.broken || l.from != Some(hop.from)) {
            return false;
        }
        !complete || pairs.iter().all(|p| links.iter().any(|l| l.ports == *p))
    }

    /// Undoes a failed switch of the microphone from `route` to `attempted`,
    /// port by port: the user may have patched it by hand.
    pub fn restore_capture_route(&self, capture: &str, attempted: &str, route: &CaptureRoute) -> bool {
        self.try_restore_capture(capture, attempted, route).unwrap_or_else(|| {
            log::warn!("Could not restore the microphone's former links");
            false
        })
    }

    fn try_restore_capture(&self, capture: &str, attempted: &str, route: &CaptureRoute) -> Option<bool> {
        let data = self.fresh_dump();
        let to = resolve_unique_node_id(&data, capture)?;
        let new = resolve_unique_node_id(&data, attempted);
        for l in capture_links(&data, to).iter().filter(|l| new.is_some() && l.from == new) {
            if !self.pw_link(l.ports.0, l.ports.1, true).ok()?.ok() {
                return None;
            }
        }
        let data = self.fresh_dump();
        let current = capture_route(&data, capture)?;
        if !current.is_subset(route) {
            return None;
        }
        let inputs = node_ports(&data, to, "in");
        for (name, out, input) in route.difference(&current) {
            let from = resolve_unique_node_id(&data, name).filter(|id| !is_output(&data, *id))?;
            let out = *node_ports(&data, from, "out").get(out)?;
            if !self.pw_link(out, *inputs.get(input)?, false).ok()?.ok() {
                return None;
            }
        }
        (capture_route(&self.fresh_dump(), capture)? == *route).then_some(true)
    }

    /// Makes the links of a hop, after cutting the others of its output.
    /// None when it could not be tried.
    fn link_hop(&self, data: &Dump, hop: &Hop) -> Option<(bool, LinkOutcome)> {
        let (out, input) = hop.ports(data)?;
        let mut existing = HashSet::new();
        let mut stray = Vec::new();
        for o in of_kind(data, "Link").filter(|o| id_of(prop(o, "link.output.node")) == Some(hop.from)) {
            let Some(ports) = link_ports(o) else { continue };
            if id_of(prop(o, "link.input.node")) == Some(hop.to) {
                existing.insert(ports);
            } else {
                stray.push(ports);
            }
        }
        for (o, i) in stray {
            self.pw_link(o, i, true).ok()?;
        }
        self.make_links(hop, &resolve_channel_pairs(&out, &input), &existing, by_position(&out, &input))
    }

    /// Makes those of `pairs` that do not exist.
    fn make_links(
        &self, hop: &Hop, pairs: &[(i64, i64)], existing: &HashSet<(i64, i64)>, by_position: bool,
    ) -> Option<(bool, LinkOutcome)> {
        if by_position {
            let key = (hop.from_name.to_string(), hop.to_name.to_string());
            if self.state().positional_logged.insert(key) {
                log::info!(
                    "{}: positional fallback for {} -> {} (no shared channel names)",
                    hop.what, hop.from_name, hop.to_name
                );
            }
        }
        let mut outcome = LinkOutcome { total: pairs.len(), ..Default::default() };
        let mut ok = true;
        for &(o, i) in pairs.iter().filter(|p| !existing.contains(p)) {
            let mut r = self.pw_link(o, i, false).ok()?;
            if hop.repair && !r.ok() && is_link_denied(&r) && self.grant_link_permissions(o, i) {
                r = self.pw_link(o, i, false).ok()?;
            }
            if r.ok() {
                outcome.created += 1;
                continue;
            }
            ok = false;
            outcome.denied += is_link_denied(&r) as usize;
            log::warn!("{}: pw-link {o} -> {i} failed: {}", hop.what, pyfmt::strip(&r.err()));
        }
        Some((ok, outcome))
    }
}

/// A link to keep between two nodes.
struct Hop<'a> {
    what: &'static str,
    from: i64,
    to: i64,
    from_name: &'a str,
    to_name: &'a str,
    /// Whether to repair refused permissions.
    repair: bool,
}

impl Hop<'_> {
    fn ports(&self, data: &Dump) -> Option<(Ports, Ports)> {
        let (out, input) = (node_ports(data, self.from, "out"), node_ports(data, self.to, "in"));
        (!out.is_empty() && !input.is_empty()).then_some((out, input))
    }
}
