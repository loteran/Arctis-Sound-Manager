//! Naming sinks: stable ids for the settings, labels, and following a device
//! whose node changed name.

use crate::Sink;
use indexmap::IndexMap;
use regex::Regex;
use std::collections::{HashMap, HashSet};
use std::sync::LazyLock;

pub const STEELSERIES_VENDOR: i64 = 0x1038;
/// SteelSeries as `device.vendor.id` spells it.
pub const STEELSERIES_VENDOR_ID: &str = "0x1038";

static NICK_SUFFIX: LazyLock<Regex> = LazyLock::new(|| Regex::new(r" #[0-9]+$").unwrap());
static HDMI_NICK: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"^HDMI [0-9]+$").unwrap());
static PROFILE_WORDS: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"(stereo|mono|surround-?[0-9]*|multichannel)").unwrap());

pub(crate) fn first_non_empty<'a>(l: &[&'a str]) -> &'a str {
    l.iter().copied().find(|s| !s.is_empty()).unwrap_or("")
}

/// What routing_overrides.json calls an application: "name|binary" for the
/// generic names engines register (#108), else the name.
pub fn app_override_key(name: &str, binary: &str) -> String {
    let generic = matches!(
        name,
        "WEBRTC VoiceEngine" | "AudioStream" | "Playback" | "audio stream" | "Chromium" | "cras"
            | "libcanberra" | "speech-dispatcher"
    );
    if generic && !binary.is_empty() { format!("{name}|{binary}") } else { name.to_string() }
}

fn is_hdmi_node(name: &str) -> bool {
    name.starts_with("alsa_output.") && name.rsplit('.').next().is_some_and(|s| s.contains("hdmi"))
}

/// Nicks that do not tell which sink is meant. Those several sinks share
/// ("USB Audio", "USB Audio #2"): which sink holds which may change at any
/// boot. And those of HDMI outputs: the same one is "Q95A" when the TV was on
/// as PipeWire made the node, else "HDMI 0".
pub fn unstable_nicks(sinks: &[Sink]) -> HashSet<String> {
    let nicks = || sinks.iter().map(|s| s.prop("node.nick")).filter(|n| !n.is_empty());
    let mut groups: HashMap<_, usize> = HashMap::new();
    for n in nicks() {
        *groups.entry(NICK_SUFFIX.replace(n, "")).or_default() += 1;
    }
    let hdmi = |s: &&Sink| HDMI_NICK.is_match(s.prop("node.nick")) || is_hdmi_node(&s.name);
    let shared = nicks().filter(|n| groups[&NICK_SUFFIX.replace(n, "")] > 1);
    let hdmi = sinks.iter().filter(hdmi).map(|s| s.prop("node.nick")).filter(|n| !n.is_empty());
    shared.chain(hdmi).map(str::to_string).collect()
}

/// The id a setting stores for a sink: its nick when that is unique.
pub fn sink_identity<'a>(s: &'a Sink, unstable: &HashSet<String>) -> &'a str {
    let node_name = first_non_empty(&[s.prop("node.name"), &s.name]);
    let nick = s.prop("node.nick");
    let use_name = (nick.is_empty() || unstable.contains(nick)) && !node_name.is_empty();
    if use_name { node_name } else { nick }
}

/// Settings (name -> saved value) holding an unstable nick, with the node
/// name to store instead. Unresolvable ones are left out.
///
/// `remembered` is nick -> node name as last resolved. It places an HDMI nick
/// no sink has: the TV is off this time, or not in the graph yet.
pub fn migrate_unstable_sink_ids(
    values: &IndexMap<String, String>, sinks: &[Sink], remembered: &HashMap<String, String>,
) -> IndexMap<String, String> {
    let unstable = unstable_nicks(sinks);
    values
        .iter()
        .filter(|(_, v)| !v.is_empty())
        .filter_map(|(k, v)| {
            let mut owners = sinks.iter().filter(|s| s.prop("node.nick") == v);
            let (owner, another) = (owners.next(), owners.next());
            if owner.is_none() {
                let node = remembered.get(v).filter(|n| *n != v && is_hdmi_node(n))?;
                return Some((k.clone(), node.clone()));
            }
            let (Some(s), None, true) = (owner, another, unstable.contains(v)) else { return None };
            let name = first_non_empty(&[s.prop("node.name"), &s.name]);
            (!name.is_empty()).then(|| (k.clone(), name.to_string()))
        })
        .collect()
}

/// What a picker shows for a sink.
pub fn sink_label<'a>(s: &'a Sink, unstable: &HashSet<String>) -> &'a str {
    let nick = s.prop("node.nick");
    let described = s.prop("node.description");
    if unstable.contains(nick) {
        return first_non_empty(&[described, &s.description, nick]);
    }
    first_non_empty(&[described, nick, &s.description, s.prop("node.name"), &s.name])
}

/// A real output that is not the headset's (unless `allow_headset`).
pub fn is_external_output_sink(s: &Sink, allow_headset: bool) -> bool {
    is_external_output(&s.name, s.prop("device.vendor.id"), allow_headset)
}

pub(crate) fn is_external_output(name: &str, vendor_id: &str, allow_headset: bool) -> bool {
    (name.starts_with("alsa_output") || name.starts_with("bluez_output"))
        && (allow_headset || (!name.contains("SteelSeries") && vendor_id != STEELSERIES_VENDOR_ID))
}

/// A card profile with its channel layout blanked.
pub(crate) fn profile_family(profile: &str) -> String {
    PROFILE_WORDS.replace_all(profile, "*").into_owned()
}

/// (card, connector family) of an ALSA / Bluetooth sink name.
pub(crate) fn device_identity(name: &str) -> Option<(&str, String)> {
    if !name.starts_with("alsa_output.") && !name.starts_with("bluez_output.") {
        return None;
    }
    let (card, suffix) = name.rsplit_once('.')?;
    (!card.is_empty() && !suffix.is_empty()).then(|| (card, profile_family(suffix)))
}

/// The candidate (name, nick) a saved id means now: that name, else that
/// nick, else the same device under another profile. None when absent or
/// ambiguous.
pub fn resolve_device_name(target: &str, candidates: &[(String, String)]) -> Option<String> {
    if target.is_empty() {
        return None;
    }
    let names = || candidates.iter().filter(|(n, _)| !n.is_empty());
    if names().any(|(n, _)| n == target) {
        return Some(target.to_string());
    }
    fn only<'a>(mut it: impl Iterator<Item = &'a (String, String)>) -> Option<String> {
        let first = it.next()?;
        it.next().is_none().then(|| first.0.clone())
    }
    if let Some(n) = only(names().filter(|(_, nick)| nick == target)) {
        return Some(n);
    }
    let ident = device_identity(target)?;
    only(names().filter(|(n, _)| device_identity(n).as_ref() == Some(&ident)))
}

/// (name, nick) of sinks, for [`resolve_device_name`].
pub fn sink_candidates(sinks: &[Sink]) -> Vec<(String, String)> {
    sinks.iter().map(|s| (s.name.clone(), s.prop("node.nick").to_string())).collect()
}

/// One of ASM's channels, or the headset itself.
pub(crate) fn is_asm_sink(name: &str) -> bool {
    name.contains("SteelSeries") || name.contains("Arctis")
}
