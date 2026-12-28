//! Switches a Sonar channel to the next device of a list, for a shortcut or
//! asm-cli. A switch that fails is undone, unless the user chose something
//! else meanwhile.

use crate::outputs::{Device, canonical_id, channel_devices, output_devices};
use crate::Ctx;
use asm_base::{Value, dict};
use asm_pw::{
    Dump, Sink, capture_route, is_external_output_sink, link_source, link_target, micro_source_options,
    pick_external_sink, pw_node_exists, resolve_device_name, resolve_unique_node_id, sink_candidates, sole_target,
};
use asm_videorouter::{HeadsetPower, power_in_status};

pub(crate) const CHANNELS: [&str; 6] = ["micro", "game", "chat", "media", "aux", "output"];
const OUTPUT_NODE: &str = "effect_output.sonar-output-eq";

fn capture_of(channel: &str) -> String {
    format!("effect_input.sonar-{channel}-eq")
}

/// Drops devices named twice, and follows those with another card profile.
/// The order and the absent ones stay.
pub(crate) fn resolve_devices(channel: &str, devices: &[String], available: &[Device]) -> Vec<String> {
    let known: Vec<_> = available.iter().map(|d| (d.id.clone(), String::new())).collect();
    let mut out: Vec<String> = Vec::new();
    for d in devices {
        let now = if channel == "micro" { None } else { resolve_device_name(d, &known) };
        let now = now.unwrap_or_else(|| d.clone());
        if !out.contains(&now) {
            out.push(now);
        }
    }
    out
}

/// The device after `current`, the first one if that is not in the list.
fn next(devices: &[String], available: &[Device], current: Option<&str>) -> Result<Device, String> {
    let there: Vec<&Device> = devices.iter().filter_map(|d| available.iter().find(|a| a.id == *d)).collect();
    let at = there.iter().position(|d| Some(d.id.as_str()) == current);
    match (at, there.len()) {
        (_, 0) | (Some(_), 1) => Err("no other selected device is connected".into()),
        (Some(i), n) => Ok(there[(i + 1) % n].clone()),
        (None, _) => Ok(there[0].clone()),
    }
}

/// Whether the EQ of `channel` plays to `target`, through the surround
/// stages if it has them.
fn plays_to(data: &Dump, channel: &str, target: &str) -> bool {
    let mut sink = sole_target(data, &format!("effect_output.sonar-{channel}-eq"));
    if let Some(stage) = sink.and_then(|s| s.strip_prefix("effect_input.")) {
        sink = sole_target(data, &format!("effect_output.{stage}"));
    }
    sink == Some(target)
}

/// What a switch works on.
struct Look {
    graph: Dump,
    settings: Value,
    /// The nodes of a headset that is off: they take sound and play none.
    offline: Vec<String>,
}

impl Look {
    fn is_live(&self, node: &str) -> bool {
        resolve_unique_node_id(&self.graph, node).is_some() && !self.offline.iter().any(|o| o == node)
    }
    fn general(&self, key: &str) -> &Value {
        self.settings.get("general").get(key)
    }
    fn node(&self, key: &str) -> &str {
        self.settings.get(key).as_str().unwrap_or_default()
    }
}

impl Ctx {
    /// The devices a list for `channel` can have.
    pub fn cycle_options(&self, channel: &str) -> Result<Vec<Device>, String> {
        let failed = |e| format!("could not list the audio devices: {e}");
        if channel == "micro" {
            return Ok(self.microphones(&self.tools.pulse_sources().map_err(failed)?));
        }
        let sinks = self.tools.pulse_sinks().map_err(failed)?;
        if channel == "output" {
            return Ok(output_devices(&sinks));
        }
        let physical = self.physical_out();
        let mut devices = channel_devices(&sinks, &physical);
        let real = sinks.iter().filter(|s| is_external_output_sink(s, true));
        let headsets: Vec<&Sink> = real.filter(|s| !is_external_output_sink(s, false)).collect();
        if headsets.is_empty() {
            devices.remove(0);
        } else if headsets.len() > 1 && !headsets.iter().any(|s| s.name == physical) {
            // Which one it is remains to be seen.
            devices[0].label.clear();
        }
        Ok(devices)
    }

    fn microphones(&self, sources: &[Sink]) -> Vec<Device> {
        // A monitor may have the name of its sink.
        let real = sources.iter().filter(|s| !s.name.ends_with(".monitor") && s.prop("media.class") != "Audio/Sink");
        let real: Vec<Sink> = real.cloned().collect();
        micro_source_options(&real).into_iter().map(|(id, label)| Device { id, label }).collect()
    }

    /// Switches `channel` to the next of `devices` that is connected, and
    /// returns its label.
    pub fn cycle_device(&self, channel: &str, devices: &[String]) -> Result<String, String> {
        if !CHANNELS.contains(&channel) {
            return Err(format!("unknown channel '{channel}'"));
        }
        if self.eq_mode() != "sonar" {
            return Err("switch the equalizer to Sonar mode in ASM first".into());
        }
        // The channels' devices are in one file: two presses, or asm-cli and
        // the tray, must not undo each other's.
        let dir = std::env::var_os("XDG_RUNTIME_DIR").filter(|d| !d.is_empty());
        let path = dir.map_or_else(|| self.config.clone(), Into::into).join("asm-cycle.lock");
        let file = std::fs::File::create(&path).and_then(|f| f.lock().map(|()| f));
        let _one_at_a_time = file.map_err(|e| format!("could not switch {channel}: {e}"))?;
        self.cycle(channel, devices)
    }

    fn cycle(&self, channel: &str, devices: &[String]) -> Result<String, String> {
        const NO_DAEMON: &str = "the ASM daemon is not answering";
        let graph = self.tools.pw_dump();
        let capture = capture_of(channel);
        if resolve_unique_node_id(&graph, &capture).is_none() {
            return Err(format!("the Sonar {channel} channel is unavailable"));
        }
        let settings = self.daemon.json("Settings", "GetSettings", 5.0, &[]).map_err(|_| NO_DAEMON)?;
        let mut look = Look { graph, settings, offline: Vec::new() };
        let status = self.daemon.json("Status", "GetStatus", 5.0, &[]).unwrap_or_default();
        if power_in_status(&status) == HeadsetPower::Off {
            let nodes = ["physical_out", "physical_out_chat", "physical_in"].map(|k| look.node(k).to_string());
            look.offline = nodes.into_iter().filter(|n| !n.is_empty()).collect();
        }
        let failed = |e| format!("could not switch {channel}: {e}");
        if channel == "micro" {
            let mut there = self.microphones(&self.tools.pulse_sources().map_err(failed)?);
            there.retain(|d| look.is_live(&d.id));
            return self.switch_microphone(&look, devices, &there);
        }
        let sinks = self.tools.pulse_sinks().map_err(failed)?;
        let live: Vec<Sink> = sinks
            .iter()
            .filter(|s| look.is_live(&s.name) && is_external_output_sink(s, true))
            .cloned()
            .collect();
        if channel == "output" {
            return self.switch_output_eq(&look, devices, &sinks, &live);
        }
        self.switch_mixer(&look, channel, devices, &sinks, &live)
    }

    fn switch_microphone(&self, look: &Look, devices: &[String], there: &[Device]) -> Result<String, String> {
        const SETTING: &str = "micro_input_source";
        let capture = capture_of("micro");
        let previous = look.general(SETTING);
        // The setting may leave it to ASM, or to the user.
        let chosen = previous.as_str().filter(|p| there.iter().any(|d| d.id == *p));
        let current = chosen.or_else(|| link_source(&look.graph, &capture));
        let to = next(&resolve_devices("micro", devices, there), there, current)?;
        let route = capture_route(&look.graph, &capture).ok_or("cannot tell how the microphone is linked now")?;
        self.set_setting(SETTING, &to.id.as_str().into())?;
        if self.tools.ensure_capture_link(&to.id, &capture, None) {
            return Ok(to.label);
        }
        if self.restore_setting(SETTING, &to.id, previous, None)
            && !self.tools.restore_capture_route(&capture, &to.id, &route)
        {
            return Err("could not link the microphone, nor go back to the previous one".into());
        }
        Err("could not link the microphone".into())
    }

    fn switch_output_eq(
        &self, look: &Look, devices: &[String], sinks: &[Sink], live: &[Sink],
    ) -> Result<String, String> {
        const SETTING: &str = "external_output_device";
        let previous = look.general(SETTING);
        let setting = previous.as_str().unwrap_or_default();
        let mut there = output_devices(sinks);
        there.retain(|d| look.is_live(&d.id));
        let mut current = pick_external_sink(live, setting).map(|s| s.name.as_str());
        let mut auto = None;
        if !self.tools.load_output_passthrough() && (current.is_none() || setting.is_empty()) {
            // What would be found for it now may be newer than what it plays to.
            let linked = link_target(&look.graph, OUTPUT_NODE);
            current = linked.or(current);
            auto = linked.filter(|l| setting.is_empty() && there.iter().any(|d| d.id == *l));
        }
        let to = next(&resolve_devices("output", devices, &there), &there, current)?;
        let id = canonical_id(sinks, &to.id);
        self.set_setting(SETTING, &id.as_str().into())?;
        if let Err(e) = self.apply_switch("output", &to.id) {
            if self.restore_setting(SETTING, &id, previous, auto) && auto.is_none() {
                self.ask_daemon("Config", "ApplyChannelOutputs", 5.0, &[]);
            }
            return Err(e);
        }
        self.output_picked(&to.id);
        Ok(to.label)
    }

    fn switch_mixer(
        &self, look: &Look, channel: &str, devices: &[String], sinks: &[Sink], live: &[Sink],
    ) -> Result<String, String> {
        let physical = match look.node("physical_out_chat") {
            chat if channel == "chat" && !chat.is_empty() => chat,
            _ => look.node("physical_out"),
        };
        // The first is the headset, by the name "": only while it is there.
        let mut there = channel_devices(sinks, physical);
        let headset = there.remove(0);
        there.retain(|d| look.is_live(&d.id));
        if live.iter().any(|s| s.name == physical) && !there.iter().any(|d| d.id == physical) {
            there.push(headset);
        }
        let previous = self.channel_outputs().get(channel).cloned();
        let saved = previous.as_ref().and_then(Value::as_str).unwrap_or_default();
        let now = resolve_device_name(saved, &sink_candidates(live)).unwrap_or_else(|| physical.into());
        let on_headset = now == physical && there.iter().any(|d| d.id.is_empty());
        let current = if on_headset { "" } else { &now };
        let to = next(&resolve_devices(channel, devices, &there), &there, Some(current))?;
        let save = |id: &str| {
            self.set_channel_output(channel, id).map_err(|e| format!("could not save the output of {channel}: {e}"))
        };
        save(&to.id)?;
        let node = if to.id.is_empty() { physical } else { &to.id };
        if let Err(e) = self.apply_switch(channel, node) {
            let now = self.channel_outputs();
            if now.get(channel).and_then(Value::as_str).unwrap_or_default() == to.id {
                save(saved)?;
                self.ask_daemon("Config", "ApplyChannelOutputs", 5.0, &[]);
            }
            return Err(e);
        }
        Ok(to.label)
    }

    /// Has the daemon link `channel`, and sees to it that it plays to
    /// `target`: a device that has just gone is replaced by the headset.
    fn apply_switch(&self, channel: &str, target: &str) -> Result<(), String> {
        let applied = self.daemon.call("Config", "ApplyChannelOutputs", 5.0, &[]);
        if !applied.inspect_err(|e| log::warn!("ApplyChannelOutputs: {e}")).is_ok_and(|v| v.truthy()) {
            return Err(format!("could not apply the {channel} output"));
        }
        let bypass = channel == "output" && self.tools.load_output_passthrough();
        for wait in [0.0, 0.04, 0.10] {
            if wait > 0.0 {
                self.tools.clock.sleep(wait);
            }
            let graph = self.tools.fresh_dump();
            // Without the EQ, asm-router moves the streams on its next pass.
            if if bypass { pw_node_exists(target, &graph) } else { plays_to(&graph, channel, target) } {
                return Ok(());
            }
        }
        Err(format!("could not link {channel} to {target}"))
    }

    /// Puts a setting back, unless it is no longer `attempted`.
    fn restore_setting(&self, name: &str, attempted: &str, previous: &Value, auto: Option<&str>) -> bool {
        let request = dict! {"expected" => attempted, "previous" => previous.clone(), "auto_target" => auto};
        let args = [name.into(), Value::from(request).dumps().into()];
        let answer = self.daemon.call("Settings", "RestoreDeviceSetting", 5.0, &args);
        answer.inspect_err(|e| log::warn!("RestoreDeviceSetting: {e}")).is_ok_and(|v| v.truthy())
    }
}

#[cfg(test)]
mod tests;
