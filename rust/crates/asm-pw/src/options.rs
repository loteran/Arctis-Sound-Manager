//! The device pickers' lists.

use crate::{
    Sink, Tools, first_non_empty, is_external_output, micro_source_options, sink_identity,
    sink_label, unstable_nicks,
};

/// One entry: what the setting stores and what the picker shows.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct PickerOption {
    pub id: String,
    pub name: String,
}

/// The entries of "pulse_audio_devices" or "external_audio_devices".
pub fn build_sink_options(sinks: &[Sink], list_name: &str) -> Vec<PickerOption> {
    let external = list_name == "external_audio_devices";
    let unstable = unstable_nicks(sinks);
    let mut out: Vec<PickerOption> = Vec::new();
    for s in sinks {
        let node_name = s.prop("node.name");
        if external && !is_external_output(node_name, "", true) {
            continue;
        }
        let id = first_non_empty(&[sink_identity(s, &unstable), node_name]);
        let name = first_non_empty(&[sink_label(s, &unstable), node_name]);
        if !id.is_empty() && !name.is_empty() && !out.iter().any(|o| o.id == id) {
            out.push(PickerOption { id: id.into(), name: name.into() });
        }
    }
    out
}

pub const MICRO_SOURCE_AUTO: &str = "__auto__";
pub const MICRO_SOURCE_MANUAL: &str = "__manual__";

/// The label of the "auto" microphone entry. `tr` translates a
/// settings_values key; `generic_input` is the generic device's input (Some
/// when there is a generic device, possibly without one).
pub fn micro_auto_label(
    tr: impl Fn(&str) -> String, generic_input: Option<&str>, have_device: bool,
) -> String {
    match generic_input {
        Some(input) => {
            let input = if input.is_empty() { "—" } else { input };
            tr("micro_source_auto_generic").replace("{device}", input)
        }
        None if have_device => tr("micro_source_auto"),
        None => tr("micro_source_auto_absent"),
    }
}

impl Tools {
    /// "Auto", "manual", then every real input.
    pub fn get_pulse_audio_sources_options(
        &self, auto_label: &str, manual_label: &str,
    ) -> Vec<PickerOption> {
        let own = [(MICRO_SOURCE_AUTO, auto_label), (MICRO_SOURCE_MANUAL, manual_label)];
        let real = micro_source_options(&self.pulse_sources().unwrap_or_default());
        own.into_iter()
            .map(|(id, name)| (id.to_string(), name.to_string()))
            .chain(real)
            .map(|(id, name)| PickerOption { id, name })
            .collect()
    }
}
