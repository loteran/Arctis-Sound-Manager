//! Which application plays on which sink: the user's pins, and putting
//! streams back after the channels were rebuilt.

use crate::{
    OUTPUT_EQ_SINK, Sink, SinkInput, Tools, app_override_key, asks_for_gamepad, first_non_empty, is_asm_sink,
    resolve_device_name, sink_candidates,
};
use asm_base::Value;
use indexmap::IndexMap;
use std::path::PathBuf;

/// routing_overrides.json: application key -> sink name, in file order.
pub type Overrides = IndexMap<String, String>;

/// Application key -> the channel sink it plays on.
pub type Placed = IndexMap<String, String>;

/// The channel a pin on one of ASM's internal EQ inputs means.
fn channel_of_eq_input(name: &str) -> &str {
    match name {
        "effect_input.sonar-game-eq" => "Arctis_Game",
        "effect_input.sonar-chat-eq" => "Arctis_Chat",
        "effect_input.sonar-media-eq" => "Arctis_Media",
        n => n,
    }
}

/// Whether the pin `key` ("name", "binary" or "name|binary") is about `si`.
fn pin_matches(key: &str, si: &SinkInput) -> bool {
    let (app, binary) = (si.prop("application.name"), si.prop("application.process.binary"));
    match key.split_once('|') {
        Some((a, b)) => app == a && (b.is_empty() || binary == b),
        None => app == key || binary == key,
    }
}

pub(crate) fn sink_name(sinks: &[Sink], index: Option<i64>) -> &str {
    sinks.iter().find(|s| Some(s.index) == index).map_or("", |s| &s.name)
}

pub(crate) fn sink_index(sinks: &[Sink], name: &str) -> Option<i64> {
    sinks.iter().find(|s| s.name == name).map(|s| s.index)
}

impl Tools {
    pub fn overrides_path(&self) -> PathBuf {
        self.config_dir.join("routing_overrides.json")
    }

    /// The user's pins; empty when there is no readable file. Entries that
    /// are not strings are ignored.
    pub fn load_overrides(&self) -> Overrides {
        let v = std::fs::read_to_string(self.overrides_path())
            .ok()
            .and_then(|t| Value::loads(&t).ok())
            .unwrap_or_default();
        v.as_dict()
            .into_iter()
            .flatten()
            .filter_map(|(k, v)| Some((k.clone(), v.as_str()?.to_string())))
            .collect()
    }

    /// The sinks once all of `wanted` exist, or after `timeout` seconds
    /// whatever there is. None when they cannot be read.
    pub(crate) fn sinks_when_up(&self, wanted: &[&str], timeout: f64) -> Option<Vec<Sink>> {
        let deadline = self.clock.monotonic() + timeout;
        loop {
            let seen = self.graph_generation();
            let sinks = self.pulse_sinks().ok()?;
            if wanted.iter().all(|w| sink_index(&sinks, w).is_some())
                || self.clock.monotonic() >= deadline
            {
                return Some(sinks);
            }
            self.wait_graph(seen, 0.2);
        }
    }

    /// Moves every pinned application back to its sink, waiting up to
    /// `timeout` seconds for the channels to exist. Returns how many moved.
    pub fn reapply_routing_overrides(&self, timeout: f64) -> usize {
        let overrides = self.load_overrides();
        if overrides.is_empty() {
            return 0;
        }
        let channels: Vec<&str> = overrides
            .values()
            .map(|n| channel_of_eq_input(n))
            .filter(|n| n.starts_with("Arctis_"))
            .collect();
        let Some(sinks) = self.sinks_when_up(&channels, timeout) else { return 0 };
        let Ok(inputs) = self.pulse_sink_inputs() else { return 0 };
        let passthrough = self.passthrough_sink_name(&sinks);
        let mut moved = 0;
        for (key, saved) in &overrides {
            let wanted = match &passthrough {
                Some(device) if saved == OUTPUT_EQ_SINK => device,
                _ => channel_of_eq_input(saved),
            };
            let target = match sink_index(&sinks, wanted) {
                Some(i) => Some((wanted.to_string(), i)),
                None => resolve_device_name(wanted, &sink_candidates(&sinks))
                    .and_then(|n| sink_index(&sinks, &n).map(|i| (n, i))),
            };
            let Some((target, index)) = target else {
                log::warn!("Override target '{wanted}' for '{key}' not found — skipping");
                continue;
            };
            let theirs = |si: &&SinkInput| {
                // A pin of just this application's stream goes before one for
                // everything with its generic name.
                let own = app_override_key(si.prop("application.name"), si.prop("application.process.binary"));
                // Those a game sends to the controller are no part of it.
                asks_for_gamepad(&si.props, &sinks).is_none()
                    && pin_matches(key, si) && (own == *key || !overrides.contains_key(&own))
            };
            for si in inputs.iter().filter(theirs).filter(|si| si.sink != Some(index)) {
                match self.move_sink_input(si.index, index) {
                    Ok(()) => {
                        moved += 1;
                        log::info!("Reapplied override: '{key}' -> {target}");
                    }
                    Err(e) => log::warn!("Failed to move '{key}' -> {target}: {e}"),
                }
            }
        }
        moved
    }

    /// Where every application on an ASM channel plays now.
    pub fn snapshot_channel_streams(&self) -> Placed {
        let Ok(sinks) = self.pulse_sinks() else { return Placed::new() };
        let Ok(inputs) = self.pulse_sink_inputs() else { return Placed::new() };
        inputs
            .iter()
            .filter(|si| !matches!(si.prop("application.process.binary"), "" | "pipewire" | "pw-loopback"))
            .map(|si| (stream_key(si), sink_name(&sinks, si.sink).to_string()))
            .filter(|(_, sink)| sink.starts_with("Arctis_"))
            .collect()
    }

    /// Puts the applications of a snapshot back on their channel once it
    /// exists again, except pinned ones. Returns how many moved.
    pub fn restore_channel_streams(&self, snapshot: &Placed, timeout: f64) -> usize {
        if snapshot.is_empty() {
            return 0;
        }
        let pinned = self.load_overrides();
        let wanted: Vec<&str> = snapshot.values().map(String::as_str).collect();
        let Some(sinks) = self.sinks_when_up(&wanted, timeout) else { return 0 };
        let Ok(inputs) = self.pulse_sink_inputs() else { return 0 };
        inputs
            .iter()
            .filter(|si| {
                let key = stream_key(si);
                !pinned.contains_key(&key)
                    && asks_for_gamepad(&si.props, &sinks).is_none()
                    && !is_asm_sink(sink_name(&sinks, si.sink))
                    && snapshot
                        .get(&key)
                        .and_then(|t| sink_index(&sinks, t))
                        .is_some_and(|i| self.move_sink_input(si.index, i).is_ok())
            })
            .count()
    }

    /// Moves applications off outputs that are not ASM's onto the default
    /// channel (or Game, or the headset). Returns the names moved.
    pub fn reclaim_misrouted_streams(&self) -> Vec<String> {
        let Ok(sinks) = self.pulse_sinks() else { return Vec::new() };
        let Ok(inputs) = self.pulse_sink_inputs() else { return Vec::new() };
        let Ok(info) = self.pulse_server_info() else { return Vec::new() };
        let default = info.default_sink_name.unwrap_or_default();
        let Some(target) = sinks
            .iter()
            .find(|s| s.name == default && is_asm_sink(&s.name))
            .or_else(|| sinks.iter().find(|s| s.name == "Arctis_Game"))
            .or_else(|| sinks.iter().find(|s| is_asm_sink(&s.name)))
        else {
            return Vec::new();
        };
        inputs
            .iter()
            .filter(|si| {
                let media = si.prop("media.name");
                !si.prop("application.name").is_empty()
                    && !matches!(si.prop("application.process.binary"), "" | "pipewire" | "pw-loopback")
                    && !["EQ output", "Virtual Surround", "Sonar"].iter().any(|t| media.contains(t))
            })
            .filter(|si| asks_for_gamepad(&si.props, &sinks).is_none())
            .filter(|si| !matches!(sink_name(&sinks, si.sink), n if n.is_empty() || is_asm_sink(n)))
            .filter(|si| self.move_sink_input(si.index, target.index).is_ok())
            .map(|si| si.prop("application.name").to_string())
            .collect()
    }
}

fn stream_key(si: &SinkInput) -> String {
    app_override_key(si.prop("application.name"), si.prop("application.process.binary"))
}

/// The key of an application's stream; None for ASM's own plumbing.
pub(crate) fn stream_identity(si: &SinkInput) -> Option<String> {
    let (name, binary) = (si.prop("application.name"), si.prop("application.process.binary"));
    let media = si.prop("media.name");
    let app = first_non_empty(&[name, binary]);
    let ours = matches!(binary, "pipewire" | "pw-loopback" | "pw-cli")
        || ["EQ output", "Virtual Surround", "Sonar"].iter().any(|t| media.contains(t));
    (!app.is_empty() && !ours).then(|| app_override_key(app, binary))
}
