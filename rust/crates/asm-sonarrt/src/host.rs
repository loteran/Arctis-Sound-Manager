use crate::Plugins;
use asm_pw::{Dump, Tools, node_candidates, pick_external_sink, pw_node_exists, resolve_device_name};
use asm_pwconf::Host;
use std::path::{Path, PathBuf};
use std::sync::Arc;

/// Answers `asm-pwconf` from the running system.
pub struct GraphHost {
    pub tools: Arc<Tools>,
    pub plugins: Plugins,
}

impl GraphHost {
    pub fn new(tools: Arc<Tools>, plugins: Plugins) -> Self {
        GraphHost { tools, plugins }
    }
}

impl Host for GraphHost {
    fn ladspa(&self, library: &str) -> Option<String> {
        self.plugins.ladspa_ref(library)
    }
    fn deep_filter(&self) -> Option<String> {
        self.plugins.deep_filter_ref()
    }
    fn external_sink(&self, wanted: &str) -> Option<(String, u32)> {
        external_sink(&self.tools, wanted)
    }
    fn output_node(&self, name: &str) -> Option<String> {
        output_node(&self.tools, name, None)
    }
    fn hrir_wav(&self, id: &str) -> Option<PathBuf> {
        hrir_wav(asm_hrir::dir(), id)
    }
}

pub(crate) fn external_sink(tools: &Tools, wanted: &str) -> Option<(String, u32)> {
    let sinks = tools.pulse_sinks().ok()?;
    let sink = pick_external_sink(&sinks, wanted)?;
    Some((sink.name.clone(), u32::try_from(sink.channel_count).ok()?))
}

/// The node `name`, or what it is called under another card profile.
pub(crate) fn output_node(tools: &Tools, name: &str, data: Option<&Dump>) -> Option<String> {
    if node_exists(tools, name, data) {
        return Some(name.into());
    }
    let candidates = data.map_or_else(|| node_candidates(&tools.pw_dump()), node_candidates);
    resolve_device_name(name, &candidates)
}

/// In `data`, or the graph now.
pub(crate) fn node_exists(tools: &Tools, name: &str, data: Option<&Dump>) -> bool {
    data.map_or_else(|| pw_node_exists(name, &tools.pw_dump()), |d| pw_node_exists(name, d))
}

/// The WAV of a known id, unless a link leads it out of the catalogue.
pub(crate) fn hrir_wav(dir: &Path, id: &str) -> Option<PathBuf> {
    if !asm_hrir::valid(id) {
        return None;
    }
    let path = asm_hrir::path(id).canonicalize().ok()?;
    path.starts_with(dir.canonicalize().ok()?).then_some(path)
}
