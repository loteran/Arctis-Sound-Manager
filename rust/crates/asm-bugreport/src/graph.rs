//! The audio graph as text, from what `pw-dump` prints.

use asm_base::{Value, pyfmt};
use std::collections::{BTreeMap, HashMap};

const ARCTIS: [&str; 3] = ["arctis", "1038", "steelseries"];
const ROUTING: [&str; 6] = [
    "target.object",
    "node.target",
    "node.passive",
    "node.pause-on-idle",
    "node.linger",
    "node.autoconnect",
];

/// Whether a text is about a headset.
pub fn is_arctis(text: &str) -> bool {
    let text = text.to_lowercase();
    ARCTIS.iter().any(|p| text.contains(p))
}

/// Whether ASM made a node or drives it.
fn is_asm_node(name: &str) -> bool {
    let device = ["alsa_output.", "alsa_input.", "bluez_output.", "bluez_input."];
    let ours = ["Arctis_", "sonar-", "virtual-surround", "effect_input", "effect_output"];
    !device.iter().any(|p| name.starts_with(p)) && ours.iter().any(|f| name.contains(f))
}

/// The objects of a dump, None when it is none.
pub fn parse(text: &str) -> Option<Vec<Value>> {
    match Value::loads(text) {
        Ok(Value::List(objects)) => Some(objects),
        _ => None,
    }
}

/// A value as text, or `other` when it is not there.
fn text(v: &Value, other: &str) -> String {
    if v.is_null() { other.into() } else { pyfmt::str(v) }
}

/// The first of two that says something.
fn first(a: &Value, b: &Value, other: &str) -> String {
    if a.truthy() { pyfmt::str(a) } else { text(b, other) }
}

fn of_type<'a>(objects: &'a [Value], kind: &str) -> impl Iterator<Item = &'a Value> {
    let kind = format!("PipeWire:Interface:{kind}");
    objects.iter().filter(move |o| o.get("type").as_str() == Some(&kind))
}

fn props(object: &Value) -> &Value {
    object.get("info").get("props")
}

struct Node {
    id: String,
    state: String,
    class: String,
    name: String,
    extra: String,
}

/// How the graph wants to route a node, and which client owns it.
fn routing(props: &Value, name: &str) -> String {
    let ours = is_asm_node(name);
    let wanted = if ours { &ROUTING[..] } else { &ROUTING[..2] };
    let given = |k: &&&str| props.as_dict().is_some_and(|d| d.contains_key(**k));
    let mut kept: Vec<_> =
        wanted.iter().filter(given).map(|k| format!("{k}={}", pyfmt::str(props.get(k)))).collect();
    let client = props.get("client.id");
    if !client.is_null() {
        kept.push(format!("client.id={}", pyfmt::str(client)));
    }
    if kept.is_empty() {
        return String::new();
    }
    let app = props.get("application.name");
    if app.truthy() && !ours {
        kept.insert(0, format!("app={}", pyfmt::str(app)));
    }
    format!("  [{}]", kept.join(" "))
}

const DUPLICATES: &str = "       Cross-reference client.id below: one owning process per
       copy means the same config is loaded twice (a second
       filter-chain instance, or filters loaded by the pipewire
       daemon itself on top of filter-chain.service).
";

/// Every audio node with its state, and the links.
pub fn audio_graph(objects: Option<&[Value]>) -> String {
    let Some(objects) = objects else {
        return "(pw-dump unavailable or unparseable — install pipewire-utils?)".into();
    };
    let mut names = HashMap::new();
    let mut nodes = Vec::new();
    for object in of_type(objects, "Node") {
        let props = props(object);
        let name = first(props.get("node.name"), props.get("device.name"), "?");
        let id = text(object.get("id"), "-1");
        names.insert(id.clone(), name.clone());
        let class = text(props.get("media.class"), "");
        if class.contains("Audio") {
            let (state, extra) = (text(object.get("info").get("state"), "?"), routing(props, &name));
            nodes.push(Node { id, state, class, name, extra });
        }
    }
    let mut links: Vec<_> = of_type(objects, "Link")
        .map(|object| {
            let info = object.get("info");
            let end = |k| names.get(&pyfmt::str(info.get(k))).map_or("?", String::as_str);
            let (from, to) = (end("output-node-id"), end("input-node-id"));
            (to, from, text(object.get("id"), "-1"), text(info.get("state"), "?"))
        })
        .collect();

    let mut out = Vec::new();
    let mut copies: BTreeMap<&str, Vec<&str>> = BTreeMap::new();
    for n in &nodes {
        if is_asm_node(&n.name) || n.class.contains("Sink") || n.class.contains("Source") {
            copies.entry(&n.name).or_default().push(&n.id);
        }
    }
    copies.retain(|_, ids| ids.len() > 1);
    if !copies.is_empty() {
        out.push("-- ⚠️ DUPLICATE NODE NAMES (every route through these is ambiguous) --".into());
        for (name, mut ids) in copies {
            ids.sort_by_key(|id| (pyfmt::int(id), *id));
            out.push(format!("       {name}  ->  ids {}", ids.join(", ")));
        }
        out.push(DUPLICATES.into());
    }
    out.push("-- audio nodes (id, state, class, name) --".into());
    if nodes.is_empty() {
        out.push("(no audio nodes — PipeWire sees no audio devices at all)".into());
    }
    nodes.sort_by(|a, b| a.name.cmp(&b.name));
    for Node { id, state, class, name, extra } in &nodes {
        let mark = if is_asm_node(name) { " <-- ASM" } else { "" };
        out.push(format!("{id:>6}  {state:<10} {class:<22} {name}{mark}{extra}"));
    }
    out.push("\n-- links (id, state, source -> destination) --".into());
    if links.is_empty() {
        out.push("(no links — nothing is connected to anything)".into());
    }
    links.sort_by_key(|(to, from, ..)| (*to, *from));
    out.extend(links.iter().map(|(to, from, id, state)| format!("{id:>6}  {state:<10} {from}  ->  {to}")));
    out.join("\n")
}

/// Every client with its access level.
pub fn clients(objects: Option<&[Value]>) -> String {
    let Some(objects) = objects else { return "(pw-dump unavailable)".into() };
    let mut rows: Vec<_> = of_type(objects, "Client")
        .map(|object| {
            let props = props(object);
            let security: Vec<_> = props
                .as_dict()
                .into_iter()
                .flatten()
                .filter(|(k, _)| k.starts_with("pipewire.sec."))
                .map(|(k, v)| format!("{k}={}", pyfmt::str(v)))
                .collect();
            let row = format!(
                "{:>6}  access={:<14} {}",
                text(object.get("id"), "-1"),
                text(props.get("pipewire.access"), "?"),
                first(props.get("application.process.binary"), props.get("application.name"), "?")
            );
            if security.is_empty() { row } else { format!("{row}  [{}]", security.join(" ")) }
        })
        .collect();
    if rows.is_empty() {
        return "(no clients — pw-dump returned none)".into();
    }
    rows.sort();
    rows.join("\n")
}

/// What is about a headset.
pub fn arctis_nodes(objects: &[Value]) -> String {
    let about = objects.iter().filter(|o| is_arctis(&o.dumps()));
    let lines = about.map(|object| {
        let props = props(object);
        format!(
            "id={} state={} name={} class={} desc={}",
            pyfmt::str(object.get("id")),
            text(object.get("info").get("state"), "?"),
            first(props.get("node.name"), props.get("device.name"), "?"),
            text(props.get("media.class"), "?"),
            first(props.get("node.description"), props.get("device.description"), "")
        )
    });
    lines.collect::<Vec<_>>().join("\n")
}

/// The blocks about a headset in what `pactl list` prints.
pub fn arctis_blocks(listing: &str, kind: &str) -> String {
    let separator = format!("\n{kind} #");
    let mut blocks = listing.split(&separator);
    let first = blocks.next().unwrap_or_default().to_string();
    let blocks = std::iter::once(first).chain(blocks.map(|b| format!("{kind} #{b}")));
    let kept: Vec<_> = blocks.filter(|b| is_arctis(b)).collect();
    pyfmt::strip(&kept.join("\n")).into()
}
