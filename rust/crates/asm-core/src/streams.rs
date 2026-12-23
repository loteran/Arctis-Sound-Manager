//! Volumes and applications that have to find their channel again.

use crate::{Core, lock};
use asm_base::Value;
use asm_loopback::Spec;
use std::collections::{BTreeMap, HashSet};

/// How many watchdog ticks a new channel may take to accept its volume.
const VOLUME_TICKS: u32 = 6;

impl Core {
    fn config_json(&self, name: &str) -> Value {
        let text = std::fs::read_to_string(self.parts.config_dir.join(name));
        text.ok().and_then(|t| Value::loads(&t).ok()).unwrap_or_default()
    }

    /// The outputs the user chose for single channels.
    pub(crate) fn channel_outputs(&self) -> HashSet<String> {
        let saved = self.config_json("channel_output_devices.json");
        let outputs = saved.as_dict().into_iter().flat_map(|d| d.values()).filter_map(Value::as_str);
        outputs.filter(|o| !o.is_empty()).map(str::to_string).collect()
    }

    pub(crate) fn queue_volumes(&self, channels: impl IntoIterator<Item = String>) {
        lock(&self.state).volumes.extend(channels.into_iter().map(|c| (c, VOLUME_TICKS)));
    }

    /// Sets the saved volumes of new channels (#134); one that is not there
    /// yet has another tick.
    pub(crate) fn restore_volumes(&self) {
        let pending: Vec<String> = lock(&self.state).volumes.keys().cloned().collect();
        if pending.is_empty() {
            return;
        }
        let saved = self.config_json("channel_volumes.json");
        let specs = self.parts.loopbacks.specs();
        for channel in pending {
            let node = specs.iter().find(|s| s.channel == channel).map(|s| s.capture_name.as_str());
            let restored = match node.and_then(|n| Some((n, saved.get(n).as_f64()?))) {
                None => true,
                Some((node, percent)) => {
                    let percent = (percent as i64).clamp(0, 100);
                    let set = self.parts.tools.set_sink_volume_by_node(node, percent);
                    if set {
                        log::info!("restored volume {percent}% on {node} (issue #134)");
                    }
                    set
                }
            };
            let mut st = lock(&self.state);
            if let Some(ticks) = st.volumes.get_mut(&channel) {
                *ticks -= 1;
                if restored || *ticks == 0 {
                    st.volumes.remove(&channel);
                }
            }
        }
    }

    /// The streams on these channels, by sink name.
    pub(crate) fn streams_on(&self, specs: &[Spec]) -> BTreeMap<String, Vec<i64>> {
        let tools = &self.parts.tools;
        let found = tools.pulse_sinks().and_then(|sinks| Ok((sinks, tools.pulse_sink_inputs()?)));
        let (sinks, inputs) = found.unwrap_or_else(|e| {
            log::debug!("the channels' streams could not be read: {e}");
            Default::default()
        });
        let mut on = BTreeMap::<String, Vec<i64>>::new();
        for i in inputs {
            let sink = sinks.iter().find(|s| Some(s.index) == i.sink).map(|s| &s.name);
            if let Some(name) = sink.filter(|n| specs.iter().any(|s| s.capture_name == **n)) {
                on.entry(name.clone()).or_default().push(i.index);
            }
        }
        on
    }

    /// Moves streams back to channels that were replaced, once those exist.
    pub(crate) fn put_back(&self, streams: &BTreeMap<String, Vec<i64>>, wait_s: f64) {
        let tools = &self.parts.tools;
        for (name, streams) in streams {
            let deadline = tools.clock.monotonic() + wait_s;
            let sink = loop {
                let seen = tools.graph_generation();
                let sink = tools.pulse_sinks().unwrap_or_default().into_iter().find(|s| s.name == *name);
                if sink.is_some() || tools.clock.monotonic() >= deadline {
                    break sink;
                }
                tools.wait_graph(seen, 0.2);
            };
            let Some(sink) = sink else {
                log::warn!("sink {name:?} did not reappear; its streams stay where they are");
                continue;
            };
            let now = match tools.pulse_sink_inputs() {
                Ok(now) => now,
                Err(e) => return log::warn!("the streams could not be read: {e}"),
            };
            for i in now.iter().filter(|i| streams.contains(&i.index) && i.sink != Some(sink.index)) {
                match tools.move_sink_input(i.index, sink.index) {
                    Ok(()) => log::info!("stream {} moved back to {name:?}", i.index),
                    Err(e) => log::warn!("moving stream {} failed: {e}", i.index),
                }
            }
        }
    }
}
