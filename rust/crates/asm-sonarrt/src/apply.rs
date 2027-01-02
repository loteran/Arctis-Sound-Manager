//! Applying changed surround settings.

use crate::{Runtime, diff_hesuvi_controls};
use asm_pw::{Control, Tools};
use asm_pwconf::{downmix_input_node, hesuvi_input_node, levels_input_node};
use indexmap::IndexMap;
use std::io;

/// Pushes a change of values into the running surround chain. False when it
/// needs a restart instead.
pub(crate) fn live_apply_hesuvi(tools: &Tools, channel: &str, old: &str, new: &str) -> bool {
    let Some(controls) = diff_hesuvi_controls(old, new) else { return false };
    let mut by_node: IndexMap<String, Vec<Control>> = IndexMap::new();
    for (key, value) in controls {
        let node = match &key {
            k if k.starts_with("dmix") => downmix_input_node(channel),
            k if k.starts_with("lvl") => levels_input_node(channel),
            _ => hesuvi_input_node(channel),
        };
        by_node.entry(node).or_default().push((key, value));
    }
    let done = by_node.iter().all(|(node, controls)| tools.set_filter_controls(node, controls));
    if done && !by_node.is_empty() {
        let count: usize = by_node.values().map(Vec::len).sum();
        log::info!("HeSuVi: {count} controls of {channel} applied live");
    }
    done
}

impl Runtime {
    /// Installs an HRIR ("" = the default). The convolvers only read it when
    /// filter-chain starts, so that is restarted, unless it has it already.
    pub fn apply_hrir_choice(&mut self, id: &str) -> io::Result<()> {
        if self.env.install_hrir_choice(id)? {
            self.restart_filter_chain();
            self.ensure_spatial_eq_links(None, None, &[]);
        }
        Ok(())
    }

    /// Writes the surround files anew. True when filter-chain must be
    /// restarted for it; with `live`, changed values are pushed into the
    /// running chains and need none.
    pub fn regenerate_hesuvi_if_changed(&self, live: bool) -> bool {
        let mut apply = |ch: &str, old: &str, new: &str| live_apply_hesuvi(&self.tools, ch, old, new);
        self.env.regenerate_hesuvi_if_changed(live.then_some(&mut apply))
    }

    /// Applies the Spatial Audio settings; true when filter-chain had to be
    /// restarted (#169).
    pub fn apply_spatial_audio_change(&mut self) -> bool {
        if !self.regenerate_hesuvi_if_changed(true) {
            return false;
        }
        self.restart_filter_chain();
        self.ensure_spatial_eq_links(None, None, &[]);
        self.ensure_physical_output_links(None, &[]);
        true
    }

    /// Sets the volumes of the Streamer mode mix on the running chain; false
    /// when it is not there.
    pub fn apply_stream_mix(&self) -> bool {
        let controls = asm_pwconf::stream_mix_controls(&self.env.load_stream_mix());
        self.tools.set_filter_controls(asm_pwconf::STREAM_MIX_INPUT_NODE, &controls)
    }
}
