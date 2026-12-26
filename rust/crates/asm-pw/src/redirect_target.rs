//! Where the sound goes while the headset is off.
//!
//! The saved device is mostly a nick, and an HDMI nick is the TV's own name
//! only if the TV was on when PipeWire made the node. So the node name it
//! last resolved to is kept beside it, and a device that matches nothing
//! falls back to another output rather than to doing nothing.

use crate::{STEELSERIES_VENDOR, Sink, first_non_empty, resolve_device_name};

/// Sinks that play on the headset (exact names, #269).
const HEADSET_SINKS: [&str; 10] = [
    "Arctis_Game", "Arctis_Chat", "Arctis_Media", "Arctis_Aux",
    "effect_input.sonar-game-eq", "effect_input.sonar-chat-eq", "effect_input.sonar-media-eq",
    "effect_input.sonar-output-eq",
    "effect_input.virtual-surround-7.1-hesuvi", "effect_input.virtual-surround-7.1-hesuvi-media",
];

/// How a target was found.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum TargetSource {
    /// It is the saved device.
    Device,
    /// The node the saved device last resolved to.
    Remembered,
    /// The Output channel's device.
    Output,
    /// The best other output.
    Auto,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct RedirectTarget {
    /// Its node name.
    pub sink: String,
    pub source: TargetSource,
}

impl RedirectTarget {
    pub fn is_users_choice(&self) -> bool {
        matches!(self.source, TargetSource::Device | TargetSource::Remembered)
    }
}

/// What the settings say about it; "" where nothing is set.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct RedirectSettings {
    pub device: String,
    pub remembered_node: String,
    /// The device `remembered_node` was remembered for.
    pub remembered_for: String,
    pub external_device: String,
}

fn node_name(s: &Sink) -> &str {
    first_non_empty(&[s.prop("node.name"), &s.name])
}

/// The headset itself, or a sink that plays on it.
pub fn is_headset_sink(s: &Sink) -> bool {
    let name = node_name(s);
    HEADSET_SINKS.contains(&name)
        || name.starts_with("alsa_output") && s.vendor_id() == Some(STEELSERIES_VENDOR)
}

/// The best output that is not the headset's, as the sound server ranks them.
pub fn fallback_output_sink(sinks: &[Sink]) -> Option<String> {
    let priority = |s: &Sink| asm_base::pyfmt::int(s.prop("device.priority")).unwrap_or(0);
    sinks
        .iter()
        .filter(|s| !node_name(s).is_empty() && !is_headset_sink(s))
        .max_by_key(|s| (priority(s), node_name(s)))
        .map(|s| node_name(s).to_string())
}

/// None when no sink qualifies.
pub fn resolve_redirect_target(settings: &RedirectSettings, sinks: &[Sink]) -> Option<RedirectTarget> {
    let candidates: Vec<(String, String)> =
        sinks.iter().map(|s| (node_name(s).to_string(), s.prop("node.nick").to_string())).collect();
    let find = |id: &str, source| {
        resolve_device_name(id, &candidates).map(|sink| RedirectTarget { sink, source })
    };
    let RedirectSettings { device, remembered_node, remembered_for, external_device } = settings;
    let remembered = !device.is_empty() && remembered_for == device;
    let is_headset = |name: &str| sinks.iter().any(|s| node_name(s) == name && is_headset_sink(s));
    find(device, TargetSource::Device)
        .or_else(|| find(remembered_node, TargetSource::Remembered).filter(|_| remembered))
        .or_else(|| find(external_device, TargetSource::Output).filter(|t| !is_headset(&t.sink)))
        .or_else(|| fallback_output_sink(sinks).map(|sink| RedirectTarget { sink, source: TargetSource::Auto }))
}
