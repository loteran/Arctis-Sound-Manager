//! The links ASM makes itself: EQ to surround or downmix, the last hop into
//! the devices, and the microphone. Passes over all of them run every few
//! seconds and cost nothing while everything is in place.

use crate::host::{node_exists, output_node};
use crate::{AutoSpatial, Runtime};
use asm_loopback::DEFAULT_SINKS;
use asm_pw::{Dump, MICRO_SOURCE_AUTO, MICRO_SOURCE_MANUAL, PassthroughState};
use asm_pwconf::{
    downmix_input_node, downmix_output_node, hesuvi_input_node, hesuvi_output_node, levels_input_node,
    levels_output_node,
};
use regex::Regex;
use std::collections::{BTreeMap, BTreeSet};
use std::sync::LazyLock;

/// Surround must play this long before an "auto" channel goes surround.
const AUTO_SPATIAL_ENGAGE_S: f64 = 10.0;
/// How long the Output channel waits for its device.
const OUTPUT_FALLBACK_GRACE_S: f64 = 10.0;

const CHAT_OUTPUT: &str = "effect_output.sonar-chat-eq";
const OUTPUT_EQ_OUTPUT: &str = "effect_output.sonar-output-eq";
const MICRO_INPUT: &str = "effect_input.sonar-micro-eq";

/// Whether each link is in place, by what it is for.
pub type Linked = BTreeMap<&'static str, bool>;

/// Without a graph to look at, a node is taken to be there.
fn node_in_graph(data: Option<&Dump>, name: &str) -> bool {
    data.is_none_or(|d| asm_pw::pw_node_exists(name, d))
}

impl Runtime {
    fn link(&self, playback: &str, target: &str, data: Option<&Dump>) -> bool {
        self.tools.ensure_loopback_link(playback, target, data).0
    }

    fn node_exists(&self, name: &str, data: Option<&Dump>) -> bool {
        node_exists(&self.tools, name, data)
    }

    /// `Env::channel_destination` in the graph `data`, or as it is now.
    pub fn channel_destination(&self, channel: &str, data: Option<&Dump>) -> String {
        self.env.channel_destination_in(channel, |name| output_node(&self.tools, name, data))
    }

    /// Whether an "auto" channel plays surround: on after ten seconds of it
    /// (at once the first time), off as soon as it ends.
    pub(crate) fn auto_spatial_engaged(&mut self, channel: &'static str, surround: bool) -> bool {
        let now = self.tools.clock.monotonic();
        let state = match (self.auto_spatial.get(channel), surround) {
            (_, false) => AutoSpatial::Off,
            (None | Some(AutoSpatial::On), true) => AutoSpatial::On,
            (Some(AutoSpatial::Off), true) => AutoSpatial::Waiting(now),
            (Some(AutoSpatial::Waiting(since)), true) if now - since >= AUTO_SPATIAL_ENGAGE_S => {
                AutoSpatial::On
            }
            (Some(waiting), true) => *waiting,
        };
        self.auto_spatial.insert(channel, state);
        state == AutoSpatial::On
    }

    /// Whether the channel goes through surround now.
    fn spatial_wanted(&mut self, channel: &'static str, data: Option<&Dump>) -> bool {
        let enabled = self.env.spatial_enabled(channel) && self.env.spatial_mode(channel) != "speakers";
        if !enabled || !self.env.spatial_auto(channel) {
            self.auto_spatial.remove(channel);
            return enabled;
        }
        let sink = DEFAULT_SINKS.iter().find(|s| s.channel == channel).map_or("", |s| s.capture_name);
        let surround = self.tools.sink_has_multichannel_stream(sink, data);
        self.auto_spatial_engaged(channel, surround)
    }

    /// Where the EQ of a channel goes, and whether that is the surround chain.
    pub(crate) fn spatial_eq_target(
        &self, channel: &str, spatial: bool, destination: &str, data: Option<&Dump>,
    ) -> (String, bool) {
        if !destination.is_empty()
            && self.tools.node_input_channel_count(destination, data).is_some_and(|n| n > 2)
        {
            // Real speakers play the channels as they are.
            let levels = levels_input_node(channel);
            let use_levels =
                self.env.passthrough_level_gains(channel).is_some() && self.node_exists(&levels, data);
            return (if use_levels { levels } else { destination.into() }, false);
        }
        if spatial {
            return (hesuvi_input_node(channel), true);
        }
        let downmix = downmix_input_node(channel);
        if !destination.is_empty() && self.node_exists(&downmix, data) {
            return (downmix, false);
        }
        (destination.into(), false)
    }

    /// Links the EQ of the given spatial channels (None = all) to the
    /// surround chain, the downmix or the device. Targets in `skip` are left
    /// alone (#180). `data` None looks at the graph as it is now.
    pub fn ensure_spatial_eq_links(
        &mut self, channels: Option<&[String]>, data: Option<&Dump>, skip: &[String],
    ) -> Linked {
        let all = self.env.spatial_channels();
        let wanted: Vec<&'static str> = match channels {
            None => all.to_vec(),
            Some(l) => l.iter().filter_map(|c| all.iter().copied().find(|a| a == c)).collect(),
        };
        let mut linked = Linked::new();
        for ch in wanted {
            let spatial = self.spatial_wanted(ch, data);
            let destination = self.channel_destination(ch, data);
            let (mut target, surround) = self.spatial_eq_target(ch, spatial, &destination, data);
            let mut missing = "";
            if surround && !self.node_exists(&target, data) && !self.env.hrir_dest().exists() {
                let device = self.channel_destination(ch, data);
                if !device.is_empty() {
                    missing = "hrir";
                    target = device;
                }
            }
            if self.env.note_absent(&format!("spatial {ch}"), missing) && !missing.is_empty() {
                log::warn!("{ch}: Spatial Audio is on, but there is no HRIR; playing to the device (#100)");
            }
            if target.is_empty() {
                linked.insert(ch, false);
            } else if !skip.contains(&target) {
                linked.insert(ch, self.link(&format!("effect_output.sonar-{ch}-eq"), &target, data));
            }
        }
        linked
    }

    // ── the last hop ────────────────────────────────────────────────────────

    /// The external output setting the Output channel's file was made for,
    /// and the node it plays to.
    pub fn remembered_output(&self) -> (String, String) {
        static TARGET: LazyLock<Regex> =
            LazyLock::new(|| Regex::new(r#"node\.target\s*=\s*"([^"]*)""#).expect("a valid regex"));
        let conf = std::fs::read(self.env.eq_conf_path("output")).unwrap_or_default();
        let conf = String::from_utf8_lossy(&conf);
        let target = TARGET.captures(&conf).map_or(String::new(), |c| c[1].into());
        (self.env.read_output_setting_snapshot(), target)
    }

    /// The device of the Output channel, "" without one. Its file is written
    /// again when the setting has changed since.
    pub fn get_configured_external_output(&self) -> String {
        let (made_for, target) = self.remembered_output();
        if self.env.external_output == made_for {
            return target;
        }
        log::warn!(
            "The Output file was made for {made_for:?}, but the external output is {:?} now",
            self.env.external_output
        );
        self.env.regenerate_output_conf(None, "the external output has changed").unwrap_or_default()
    }

    /// Keeps the Output channel on `device` while no device is set for it.
    /// Looking for one could find another by now, such as a new monitor.
    pub fn restore_automatic_output(&self, device: &str) {
        if !self.env.external_output.is_empty() || self.tools.load_output_passthrough() {
            return;
        }
        let (Some(target), ..) = self.env.resolve_external_output(Some(device)) else { return };
        if self.remembered_output().1 == target {
            self.env.sync_output_setting_snapshot();
        } else {
            self.env.regenerate_output_conf(Some(device), "back to the device before a failed switch");
        }
        if !self.tools.ensure_loopback_link(OUTPUT_EQ_OUTPUT, &target, None).0 {
            log::warn!("Could not put the Output channel back on {target}");
        }
    }

    /// Logs, once each time, that the Output channel plays to the headset
    /// because its device is missing (None = it is back).
    pub(crate) fn note_output_fallback(&mut self, absent: Option<&str>) {
        if absent == self.output_fallback.as_deref() {
            return;
        }
        match absent {
            Some(sink) => log::warn!("Output: {sink} is missing, playing to the headset meanwhile"),
            None => log::info!("Output: its device is back"),
        }
        self.output_fallback = absent.map(String::from);
    }

    fn output_present(&mut self) {
        self.note_output_fallback(None);
        self.output_absent_since = None;
    }

    /// Links the Output channel's EQ; None when there is nothing to link.
    fn link_output(&mut self, out: &str, data: Option<&Dump>, skip: &[String]) -> Option<bool> {
        if out.is_empty() {
            return None;
        }
        let state = data.map_or(PassthroughState::None, |d| self.tools.passthrough_state(d, out));
        let present = node_in_graph(data, out);
        if present && self.tools.load_output_passthrough() {
            self.output_present();
            if let Some(d) = data {
                self.tools.destroy_links_from(d, OUTPUT_EQ_OUTPUT);
            }
            return None;
        }
        match (state, data) {
            // An application has the device to itself.
            (PassthroughState::Active, _) => return None,
            (PassthroughState::Stuck, Some(d)) => {
                self.tools.reset_stuck_sinks(d, &[out]);
                return None;
            }
            _ => {}
        }
        if skip.iter().any(|s| s == out) {
            return None;
        }
        if present {
            self.output_present();
            return Some(self.link(OUTPUT_EQ_OUTPUT, out, data));
        }
        let now = self.tools.clock.monotonic();
        let since = *self.output_absent_since.get_or_insert(now);
        let headset = self.env.physical_out_game.clone();
        if now - since < OUTPUT_FALLBACK_GRACE_S
            || headset.is_empty()
            || skip.contains(&headset)
            || !node_in_graph(data, &headset)
        {
            return None;
        }
        self.note_output_fallback(Some(out));
        Some(self.link(OUTPUT_EQ_OUTPUT, &headset, data))
    }

    /// Links everything into the devices: chat, the surround chains with
    /// their downmix and level stages, and the Output channel.
    pub fn ensure_physical_output_links(&mut self, data: Option<&Dump>, skip: &[String]) -> Linked {
        let mut linked = Linked::new();
        let usable = |target: &String| !target.is_empty() && !skip.contains(target);
        let chat = self.channel_destination("chat", data);
        if usable(&chat) {
            linked.insert("chat", self.link(CHAT_OUTPUT, &chat, data));
        }
        for ch in self.env.spatial_channels() {
            let device = self.channel_destination(ch, data);
            if !usable(&device) {
                continue;
            }
            let key = match *ch {
                "game" => "hesuvi",
                "media" => "hesuvi_media",
                _ => "hesuvi_aux",
            };
            // Left out on purpose, it is no failure (#460).
            if self.env.hesuvi_wanted(ch) {
                linked.insert(key, self.link(&hesuvi_output_node(ch), &device, data));
            }
            for stage in [downmix_output_node(ch), levels_output_node(ch)] {
                if self.node_exists(&stage, data) {
                    self.link(&stage, &device, data);
                }
            }
        }

        let out = self.get_configured_external_output();
        if let Some(ok) = self.link_output(&out, data, skip) {
            linked.insert("output", ok);
        }

        if let Some(d) = data {
            let channels = self.env.spatial_channels().iter();
            let mut devices: BTreeSet<_> = channels.map(|ch| self.channel_destination(ch, data)).collect();
            for known in [&self.env.physical_out_game, &self.env.physical_out_chat, &out] {
                devices.remove(known);
            }
            let devices: Vec<&str> = devices.iter().map(String::as_str).filter(|d| !d.is_empty()).collect();
            if !devices.is_empty() {
                self.tools.reset_stuck_sinks(d, &devices);
            }
        }
        linked
    }

    /// Cuts every link into the headset, which lets it sleep (#180); returns
    /// how many.
    pub fn release_physical_output_links(&self, data: Option<&Dump>) -> usize {
        self.tools
            .unlink_last_hop_into(&[&self.env.physical_out_game, &self.env.physical_out_chat], data)
    }

    // ── the microphone ──────────────────────────────────────────────────────

    /// The source the microphone's EQ is fed from; None when that is left to
    /// the user or there is no microphone.
    pub fn resolve_micro_input_source(&self) -> Option<&str> {
        let source = match self.micro_input_source.as_str() {
            MICRO_SOURCE_MANUAL => "",
            "" | MICRO_SOURCE_AUTO => &self.env.physical_in,
            chosen => chosen,
        };
        Some(source).filter(|s| !s.is_empty())
    }

    /// Feeds the microphone's EQ from its source alone (#127, #131).
    pub fn ensure_micro_capture_link(&self, data: Option<&Dump>) -> bool {
        self.resolve_micro_input_source()
            .is_some_and(|source| self.tools.ensure_capture_link(source, MICRO_INPUT, data))
    }
}
