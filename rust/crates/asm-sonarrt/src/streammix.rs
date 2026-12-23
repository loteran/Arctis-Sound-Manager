//! The Streamer mode mix: every channel's sink and the processed microphone,
//! each linked to its own inputs of the mixer.

use crate::Runtime;
use asm_base::{Output, Value, pyfmt};
use asm_loopback::{DEFAULT_SINKS, MICRO_CAPTURE_OUT};
use asm_pw::{Dump, is_link_denied, node_ports, resolve_unique_node_id};
use asm_pwconf::{HESUVI_CHANNELS, STREAM_MIX_INPUT_NODE};
use indexmap::IndexSet;
use std::borrow::Cow;
use std::collections::BTreeSet;

/// (output port, input port)
type Link = (i64, i64);

/// The mixer's first input for a channel, and the channel's positions.
const LAYOUT: [(&str, usize, &[&str]); 4] =
    [("game", 0, &HESUVI_CHANNELS), ("chat", 8, &["FL", "FR"]), ("media", 10, &HESUVI_CHANNELS), ("aux", 18, &HESUVI_CHANNELS)];
const MIC_INPUT: &str = "AUX26";

/// The links into the mixer.
fn links_into(data: &Dump, mixer: i64) -> IndexSet<Link> {
    let links = data.iter().filter(|o| o.get("type").as_str().is_some_and(|t| t.ends_with("Link")));
    links
        .map(|o| o.get("info").get("props"))
        .filter(|p| port(p, "link.input.node") == Some(mixer))
        .filter_map(|p| Some((port(p, "link.output.port")?, port(p, "link.input.port")?)))
        .collect()
}

fn port(props: &Value, key: &str) -> Option<i64> {
    props.get(key).as_f64().filter(|f| f.fract() == 0.0).map(|f| f as i64)
}

impl Runtime {
    fn wanted_links(&self, data: &Dump, mixer: i64) -> Option<BTreeSet<Link>> {
        let inputs = node_ports(data, mixer, "in");
        if inputs.is_empty() {
            return None;
        }
        let outputs = |name: &str| {
            resolve_unique_node_id(data, name).map(|id| node_ports(data, id, "out")).unwrap_or_default()
        };
        let mut wanted = BTreeSet::new();
        for (channel, first, positions) in LAYOUT {
            let Some(sink) = DEFAULT_SINKS.iter().find(|s| s.channel == channel) else { continue };
            let ports = outputs(sink.capture_name);
            wanted.extend((first..).zip(positions).filter_map(|(i, position)| {
                Some((*ports.get(*position)?, *inputs.get(&format!("AUX{i}"))?))
            }));
        }
        let mic = outputs(MICRO_CAPTURE_OUT);
        if let (Some(from), Some(to)) = (mic.values().next(), inputs.get(MIC_INPUT)) {
            wanted.insert((*from, *to));
        }
        Some(wanted)
    }

    /// Links the mix, and cuts what does not belong in it. False when the
    /// mixer is not there or a link failed.
    pub fn ensure_stream_mix_links(&self, data: Option<&Dump>) -> bool {
        let data = data.map_or_else(|| Cow::Owned(self.tools.pw_dump()), Cow::Borrowed);
        let Some(mixer) = resolve_unique_node_id(&data, STREAM_MIX_INPUT_NODE) else { return false };
        let Some(wanted) = self.wanted_links(&data, mixer) else { return false };
        let existing = links_into(&data, mixer);
        self.relink(&wanted, &existing)
            .inspect_err(|e| log::warn!("Streamer mode: could not run pw-link: {e}"))
            .unwrap_or(false)
    }

    fn relink(&self, wanted: &BTreeSet<Link>, existing: &IndexSet<Link>) -> asm_pw::Result<bool> {
        for (from, to) in existing.iter().filter(|l| !wanted.contains(l)) {
            self.tools.pw_link(*from, *to, true)?;
        }
        let mut created = 0;
        let mut ok = true;
        for (from, to) in wanted.iter().filter(|l| !existing.contains(*l)) {
            let mut out: Output = self.tools.pw_link(*from, *to, false)?;
            if !out.ok() && is_link_denied(&out) && self.tools.grant_link_permissions(*from, *to) {
                out = self.tools.pw_link(*from, *to, false)?;
            }
            if out.ok() {
                created += 1;
            } else {
                ok = false;
                log::warn!("Streamer mode: could not link {from} -> {to}: {}", pyfmt::strip(&out.err()));
            }
        }
        if created > 0 {
            log::info!("Streamer mode: {created} links made");
        }
        Ok(ok)
    }
}
