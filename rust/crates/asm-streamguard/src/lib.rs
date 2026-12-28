//! Which audio may reach a screen share, and the service enforcing it:
//! links from anything but an allowed Arctis channel into Discord's capture
//! node are cut.

pub mod service;

use asm_base::{Dict, Value, dict, pyfmt};
use asm_pwlive::Dump;
use std::collections::{HashMap, HashSet};
use std::path::{Path, PathBuf};

/// Channel -> the node names standing for it: its virtual sink and the
/// input of its filter chain.
pub const CHANNEL_SINKS: [(&str, [&str; 2]); 4] = [
    ("game", ["Arctis_Game", "effect_input.sonar-game-eq"]),
    ("chat", ["Arctis_Chat", "effect_input.sonar-chat-eq"]),
    ("media", ["Arctis_Media", "effect_input.sonar-media-eq"]),
    ("aux", ["Arctis_Aux", "effect_input.sonar-aux-eq"]),
];

pub const CAPTURE_NODES: [&str; 1] = ["discord_capture"];
pub const DEFAULT_CHANNELS: [&str; 1] = ["game"];

const LINK: &str = "PipeWire:Interface:Link";
const NODE: &str = "PipeWire:Interface:Node";

pub fn config_file(home: &Path) -> PathBuf {
    home.join(".config/arctis_manager/stream_guard.json")
}

pub fn pid_file(home: &Path) -> PathBuf {
    home.join(".config/arctis_manager/stream_guard.pid")
}

fn sinks_of(channel: &str) -> Option<&'static [&'static str; 2]> {
    CHANNEL_SINKS.iter().find(|(c, _)| *c == channel).map(|(_, s)| s)
}

/// Which channels are allowed on the stream.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct GuardConfig {
    pub enabled: bool,
    pub channels: Vec<String>,
}

impl Default for GuardConfig {
    fn default() -> Self {
        GuardConfig::new(true, &DEFAULT_CHANNELS)
    }
}

impl GuardConfig {
    /// Unknown channel names are dropped, order kept.
    pub fn new<S: AsRef<str>>(enabled: bool, channels: &[S]) -> Self {
        let channels = channels
            .iter()
            .map(|c| c.as_ref())
            .filter(|c| sinks_of(c).is_some())
            .map(str::to_string)
            .collect();
        GuardConfig { enabled, channels }
    }

    /// Node names whose audio may reach the capture node.
    pub fn allowed_sinks(&self) -> HashSet<&'static str> {
        self.channels.iter().filter_map(|c| sinks_of(c)).flatten().copied().collect()
    }

    pub fn to_dict(&self) -> Dict {
        dict! {"enabled" => self.enabled, "channels" => self.channels.clone()}
    }

    /// The config in `path`; the default (never "guard off") on any problem
    /// reading it. Entries that are not channel names are ignored.
    pub fn load(path: &Path) -> Self {
        let p = path.display();
        let text = match std::fs::read(path) {
            Ok(b) => b,
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Self::default(),
            Err(e) => {
                log::warn!("Unreadable {p} ({e}) — falling back to defaults");
                return Self::default();
            }
        };
        let raw = String::from_utf8(text)
            .map_err(|_| "invalid UTF-8".to_string())
            .and_then(|t| Value::loads(&t).map_err(|e| e.to_string()));
        let raw = match raw {
            Ok(v) => v,
            Err(e) => {
                log::warn!("Unreadable {p} ({e}) — falling back to defaults");
                return Self::default();
            }
        };
        let Value::Dict(d) = &raw else {
            log::warn!("Malformed {p} (expected an object) — falling back to defaults");
            return Self::default();
        };
        let enabled = d.get("enabled").is_none_or(Value::truthy);
        match d.get("channels") {
            Some(Value::List(l)) => {
                Self::new(enabled, &l.iter().filter_map(Value::as_str).collect::<Vec<_>>())
            }
            other => {
                if other.is_some() {
                    log::warn!("Malformed 'channels' in {p} — falling back to defaults");
                }
                Self::new(enabled, &DEFAULT_CHANNELS)
            }
        }
    }

    /// Atomic write through `<name>.tmp`.
    pub fn save(&self, path: &Path) -> std::io::Result<()> {
        if let Some(dir) = path.parent() {
            std::fs::create_dir_all(dir)?;
        }
        let tmp = path.with_extension("tmp");
        std::fs::write(&tmp, Value::Dict(self.to_dict()).dumps_indent2())?;
        std::fs::rename(tmp, path)
    }
}

impl std::fmt::Display for GuardConfig {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        let c: Vec<_> = self.channels.iter().map(|c| pyfmt::repr_str(c)).collect();
        let comma = if c.len() == 1 { "," } else { "" };
        let on = pyfmt::bool_str(self.enabled);
        write!(f, "GuardConfig(enabled={on}, channels=({}{comma}))", c.join(", "))
    }
}

// ── the decision ────────────────────────────────────────────────────────────

struct Link {
    id: i64,
    out: i64,
    input: i64,
}

fn typed<'a>(dump: &'a Dump, kind: &'a str) -> impl Iterator<Item = (i64, &'a Value)> {
    dump.iter()
        .filter(move |o| o.get("type").as_str() == Some(kind))
        .filter_map(|o| Some((o.get("id").as_i64()?, o.get("info").get("props"))))
}

fn node_names(dump: &Dump) -> HashMap<i64, &Value> {
    typed(dump, NODE)
        .map(|(id, p)| (id, p.get("node.name")))
        .filter(|(_, n)| n.truthy())
        .collect()
}

fn links(dump: &Dump) -> Vec<Link> {
    typed(dump, LINK)
        .filter_map(|(id, p)| {
            let end = |k| p.get(k).as_i64();
            Some(Link { id, out: end("link.output.node")?, input: end("link.input.node")? })
        })
        .collect()
}

fn is_capture(name: &Value) -> bool {
    name.as_str().is_some_and(|n| CAPTURE_NODES.contains(&n))
}

/// Ids of the links into a capture node whose source neither is an allowed
/// channel nor feeds one.
pub fn links_to_cut(dump: &Dump, allowed_sinks: &HashSet<&str>) -> Vec<i64> {
    let names = node_names(dump);
    let capture: HashSet<i64> =
        names.iter().filter(|(_, n)| is_capture(n)).map(|(id, _)| *id).collect();
    if capture.is_empty() {
        return Vec::new();
    }
    let links = links(dump);
    let allowed: HashSet<i64> = names
        .iter()
        .filter(|(_, n)| n.as_str().is_some_and(|n| allowed_sinks.contains(n)))
        .map(|(id, _)| *id)
        .collect();
    let feeds: HashSet<i64> =
        links.iter().filter(|l| allowed.contains(&l.input)).map(|l| l.out).collect();
    links
        .iter()
        .filter(|l| capture.contains(&l.input) && !capture.contains(&l.out))
        .filter(|l| !allowed.contains(&l.out) && !feeds.contains(&l.out))
        .map(|l| l.id)
        .collect()
}

/// Each link's (output port, input port); links without usable ports are
/// skipped. Ports, not ids, are what a destroy may be addressed by.
pub fn link_ports(dump: &Dump, ids: &[i64]) -> Vec<(i64, i64)> {
    let ports: HashMap<i64, (i64, i64)> = typed(dump, LINK)
        .filter_map(|(id, p)| {
            Some((id, (p.get("link.output.port").as_i64()?, p.get("link.input.port").as_i64()?)))
        })
        .collect();
    ids.iter().filter_map(|id| ports.get(id).copied()).collect()
}

/// "source -> capture" per link, for the log.
pub fn describe_cut(dump: &Dump, ids: &[i64]) -> Vec<String> {
    let names = node_names(dump);
    let by_id: HashMap<i64, Link> = links(dump).into_iter().map(|l| (l.id, l)).collect();
    let label = |id: Option<i64>| match id {
        None => "#None".to_string(),
        Some(id) => names.get(&id).map_or_else(|| format!("#{id}"), |n| pyfmt::str(n)),
    };
    ids.iter()
        .map(|id| {
            let l = by_id.get(id);
            format!("{} -> {}", label(l.map(|l| l.out)), label(l.map(|l| l.input)))
        })
        .collect()
}

pub fn capture_node_present(dump: &Dump) -> bool {
    dump.iter().any(|o| {
        o.get("type").as_str() == Some(NODE) && is_capture(o.get("info").get("props").get("node.name"))
    })
}
