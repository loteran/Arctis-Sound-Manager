use crate::engine::{Engine, Parts};
use crate::store::DIAL_INTERFACE;
use asm_base::{Clock, Dict, RealClock, dict};
use asm_hidraw::{Device, Hid, Node, Options};
use asm_profile::{Profile, match_device};
use std::io;
use std::sync::Arc;

#[derive(Debug)]
pub enum AttachError {
    /// Nothing supported is plugged in.
    NoHeadset,
    /// It is there and could not be opened.
    Failed(String),
}

impl std::fmt::Display for AttachError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(match self {
            AttachError::NoHeadset => "no supported headset found",
            AttachError::Failed(why) => why,
        })
    }
}
impl std::error::Error for AttachError {}

/// The hidraw nodes of this machine; tests plug in others.
pub(crate) trait Bus {
    fn scan(&self) -> io::Result<Vec<Node>>;
    fn open(&self, node: &Node, options: Options) -> io::Result<Arc<dyn Hid>>;
    /// Why a headset that is plugged in is not among the nodes.
    fn without_node(&self, _: &[Arc<Profile>]) -> Option<String> {
        None
    }
}

struct SystemBus;

impl Bus for SystemBus {
    fn scan(&self) -> io::Result<Vec<Node>> {
        asm_hidraw::scan()
    }
    fn without_node(&self, profiles: &[Arc<Profile>]) -> Option<String> {
        asm_hidraw::without_node(|vid, pid| {
            let p = match_device(profiles, vid, pid).filter(|p| !p.generic && !p.audio_only)?;
            Some(p.command_interface)
        })
    }
    fn open(&self, node: &Node, options: Options) -> io::Result<Arc<dyn Hid>> {
        let (vid, pid, interface) = (node.vendor_id, node.product_id, node.interface);
        let locate = Box::new(move || asm_hidraw::find(vid, pid, interface).map(|n| n.path));
        Ok(Arc::new(Device::open(&node.path, options, locate, Arc::new(RealClock))?))
    }
}

/// The plugged-in headsets, `{id, name}`: one entry per physical unit.
pub fn connected(profiles: &[Arc<Profile>]) -> Vec<Dict> {
    connected_on(&SystemBus, profiles)
}

pub(crate) fn connected_on(bus: &dyn Bus, profiles: &[Arc<Profile>]) -> Vec<Dict> {
    let nodes = bus.scan().unwrap_or_default();
    let mut seen = std::collections::HashSet::new();
    let mut out = Vec::new();
    for p in profiles.iter().filter(|p| !p.generic) {
        for n in nodes.iter().filter(|n| n.vendor_id == p.vendor_id && p.product_ids.contains(&n.product_id)) {
            let id = n.identity();
            if seen.insert(id.clone()) {
                out.push(dict! {"id" => id, "name" => p.name.as_str()});
            }
        }
    }
    out
}

/// Opens the headset to drive: the unit `preferred` names (an id of
/// [`connected`]) when it is plugged in, on another USB port if need be, else
/// the first in profile order.
pub fn attach(profiles: &[Arc<Profile>], preferred: &str) -> Result<Arc<Engine>, AttachError> {
    let parts = |p: &Arc<Profile>, pid| {
        let config = asm_base::assets::config_dir();
        Parts::new(p.clone(), pid, &crate::settings_dir(), config, Arc::new(RealClock) as Arc<dyn Clock>)
    };
    attach_on(&SystemBus, profiles, preferred, parts)
}

pub(crate) fn attach_on(
    bus: &dyn Bus,
    profiles: &[Arc<Profile>],
    preferred: &str,
    parts: impl Fn(&Arc<Profile>, i64) -> Parts,
) -> Result<Arc<Engine>, AttachError> {
    let nodes = bus.scan().map_err(|e| AttachError::Failed(format!("hidraw: {e}")))?;
    let candidates: Vec<(&Arc<Profile>, &Node)> = profiles
        .iter()
        .filter(|p| !p.generic && !p.audio_only)
        .flat_map(|p| nodes.iter().map(move |n| (p, n)))
        .filter(|(p, n)| {
            n.interface == p.command_interface
                && match_device(profiles, n.vendor_id, n.product_id).is_some_and(|m| Arc::ptr_eq(m, p))
        })
        .collect();
    let ids: Vec<String> = candidates.iter().map(|(_, n)| n.identity()).collect();
    let named = |id: &str| candidates.iter().zip(&ids).find(|(_, i)| *i == id).map(|(c, _)| c);
    let moved = || {
        let id = asm_general::same_model_unit(preferred, &ids)?;
        log::info!("The preferred headset {preferred} is on another USB port ({id})");
        named(id)
    };
    let (p, node) = named(preferred)
        .or_else(moved)
        .or(candidates.first())
        .ok_or_else(|| bus.without_node(profiles).map_or(AttachError::NoHeadset, AttachError::Failed))?;
    let options =
        Options { pad_length: p.padding.length, filler: p.padding.filler, feature: p.command_feature };
    let dev = bus
        .open(node, options)
        .map_err(|e| AttachError::Failed(format!("open {}: {e}", node.path.display())))?;
    let mut parts = parts(p, node.product_id);
    parts.usb_path = node.usb_path.clone();
    parts.device = Some(dev);

    // The other interfaces it reports on; doing without one is no failure.
    let mut listen = p.listen_interfaces.clone();
    listen.extend(dial_interfaces(p, parts.store.get(DIAL_INTERFACE)));
    for interface in listen {
        if interface == node.interface || parts.extra.contains_key(&interface) {
            continue;
        }
        let same_unit = |n: &&Node| {
            (n.vendor_id, n.product_id, n.interface) == (node.vendor_id, node.product_id, interface)
                && n.usb_path == node.usb_path
        };
        match nodes.iter().find(same_unit).map(|n| bus.open(n, Options::default())) {
            Some(Ok(d)) => {
                parts.extra.insert(interface, d);
            }
            Some(Err(e)) => log::debug!("hidraw: interface {interface} not opened: {e}"),
            None => {}
        }
    }
    log::info!(
        "Attached {} (pid {:04x}, {}, {}, profile {})",
        p.name,
        node.product_id,
        node.path.display(),
        node.identity(),
        p.file.display()
    );
    Ok(Engine::new(parts))
}

/// The interfaces besides the listened ones where the ChatMix dial may
/// report: the one it was last seen on, else every candidate.
fn dial_interfaces(p: &Profile, cached: Option<i64>) -> Vec<i64> {
    let mut candidates = p.dial_interface_candidates.clone();
    candidates.push(p.dial_interface_index);
    candidates.retain(|i| *i >= 0 && !p.listen_interfaces.contains(i));
    candidates.sort_unstable();
    candidates.dedup();
    if candidates.is_empty() {
        return candidates;
    }
    match cached {
        Some(c) if c != -1 => {
            log::info!("Dial interface loaded from cache: {c}");
            if p.listen_interfaces.contains(&c) { Vec::new() } else { vec![c] }
        }
        _ => {
            log::info!("Dial interface unknown, scanning candidates: {candidates:?}");
            candidates
        }
    }
}
