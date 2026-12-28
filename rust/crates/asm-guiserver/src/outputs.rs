//! Where the channels play: the device of the Output channel, picked by the
//! user or found among those plugged in, and the devices of the others. The
//! Channels and the Equalizer page show the same.

use crate::{Ctx, lock, store};
use asm_base::{Dict, Value, dict};
use asm_pw::{Sink, is_external_output_sink, pick_external_sink, sink_identity, sink_label, unstable_nicks};
use std::collections::HashMap;
use std::io;
use std::path::PathBuf;
use std::sync::Mutex;

/// The channels with a device of their own.
pub(crate) const CHANNELS: [&str; 4] = ["game", "media", "aux", "chat"];

const OUTPUT_NODE: &str = "effect_output.sonar-output-eq";
const MAX_REMEMBERED: usize = 12;
/// How long the daemon may take to store a picked device.
const PICK_SETTLES_S: f64 = 30.0;

/// The devices picked for the Output channel, the latest first: when one is
/// unplugged, the one before it takes over.
#[derive(Clone, Default)]
pub(crate) struct Memory(Vec<String>);

impl Memory {
    pub fn remember(&mut self, id: &str) {
        if !id.is_empty() {
            self.0.retain(|x| x != id);
            self.0.insert(0, id.into());
            self.0.truncate(MAX_REMEMBERED);
        }
    }

    fn resolve<'a>(&self, available: &[&'a str], fallback: Option<&'a str>) -> Option<&'a str> {
        let find = |id: &str| available.iter().copied().find(|a| *a == id);
        let known = self.0.iter().find_map(|id| find(id));
        known.or_else(|| find(fallback?)).or_else(|| available.first().copied())
    }

    /// The device it should have been.
    fn preferred_over(&self, resolved: &str) -> Option<&str> {
        self.0.first().map(String::as_str).filter(|p| !resolved.is_empty() && *p != resolved)
    }
}

#[derive(Clone, Debug, PartialEq)]
pub(crate) struct Device {
    pub id: String,
    /// "" for the headset's own output, when it has no name yet.
    pub label: String,
}

#[derive(Default)]
struct Inner {
    /// The headset's output.
    physical_out: String,
    /// What the channels can play on; the first is the headset.
    channel_devices: Vec<Device>,
    /// Channel -> device, from the file.
    channel_outputs: Dict,
    devices: Vec<Device>,
    /// Of every device seen so far.
    labels: HashMap<String, String>,
    memory: Memory,
    current: Option<String>,
    /// Whether that is the device in the settings.
    configured: bool,
    /// Picked, but not in the settings yet; until when to wait for it.
    pending: Option<(String, f64)>,
    refreshed: Option<f64>,
    /// The Output chain could not be moved and has to be built anew.
    rebuild: bool,
    /// What the Output chain is built for.
    target: Option<String>,
}

#[derive(Default)]
pub(crate) struct Outputs(Mutex<Inner>);

fn label(s: &Sink, unstable: &std::collections::HashSet<String>) -> String {
    match sink_label(s, unstable) {
        "" => s.name.clone(),
        l => l.into(),
    }
}

/// The real outputs: the headset's, and the others.
fn split(sinks: &[Sink]) -> (Vec<&Sink>, Vec<&Sink>) {
    sinks
        .iter()
        .filter(|s| is_external_output_sink(s, true))
        .partition(|s| !is_external_output_sink(s, false))
}

pub(crate) fn channel_devices(sinks: &[Sink], physical_out: &str) -> Vec<Device> {
    let unstable = unstable_nicks(sinks);
    let (headsets, others) = split(sinks);
    let headset = headsets.iter().find(|s| s.name == physical_out).or(headsets.first());
    let default = Device { id: String::new(), label: headset.map_or(String::new(), |s| label(s, &unstable)) };
    let others = others.into_iter().map(|s| Device { id: s.name.clone(), label: label(s, &unstable) });
    std::iter::once(default).chain(others).collect()
}

pub(crate) fn output_devices(sinks: &[Sink]) -> Vec<Device> {
    let unstable = unstable_nicks(sinks);
    let real = sinks.iter().filter(|s| is_external_output_sink(s, true));
    real.map(|s| Device { id: s.name.clone(), label: label(s, &unstable) }).collect()
}

/// The sink a setting names, by its nick or its name, also under another
/// profile of its card.
pub(crate) fn named<'a>(sinks: &'a [Sink], setting: &str) -> Option<&'a Sink> {
    if setting.is_empty() { None } else { pick_external_sink(sinks, setting) }
}

fn short(label: &str) -> String {
    const LIMIT: usize = 28;
    if label.chars().count() <= LIMIT {
        return label.into();
    }
    label.chars().take(LIMIT - 1).chain(['…']).collect()
}

impl Inner {
    /// Takes in what there is now. Some is the device the Output channel has
    /// to move to by itself.
    fn update(&mut self, sinks: &[Sink], setting: &str, now: f64) -> Option<String> {
        self.channel_devices = channel_devices(sinks, &self.physical_out);
        self.devices = output_devices(sinks);
        self.labels.extend(self.devices.iter().map(|d| (d.id.clone(), d.label.clone())));
        self.refreshed = Some(now);

        let was_configured = self.configured;
        let mut configured = named(sinks, setting).map(|s| s.name.clone());
        match &self.pending {
            Some((id, until)) if configured.as_ref() != Some(id) && now < *until => {
                configured = Some(id.clone());
            }
            _ => self.pending = None,
        }
        self.configured = configured.is_some();
        let is_configured = self.configured;
        let resolved = configured.or_else(|| {
            let ids: Vec<&str> = self.devices.iter().map(|d| d.id.as_str()).collect();
            let headset = ids.iter().copied().find(|id| id.contains("SteelSeries"));
            self.memory.resolve(&ids, headset).map(String::from)
        });
        let resolved = resolved.unwrap_or_default();
        if self.current.as_ref() == Some(&resolved) {
            return None;
        }
        let first = self.current.is_none();
        self.current = Some(resolved.clone());
        // The first look, and a device somebody else chose, move nothing.
        let moves = !resolved.is_empty() && !first && !(is_configured && was_configured);
        moves.then_some(resolved)
    }

    /// The device that is missed while another one stands in, shortened.
    fn missed(&self) -> Option<String> {
        let current = self.current.as_deref().filter(|_| !self.configured)?;
        let id = self.memory.preferred_over(current)?;
        Some(short(self.labels.get(id).map_or(id, String::as_str)))
    }

    fn channel_output(&self, channel: &str) -> &str {
        self.channel_outputs.get(channel).and_then(Value::as_str).unwrap_or_default()
    }
}

/// A picker's list for the Channels page.
fn options(devices: &[Device]) -> Vec<Dict> {
    let option = |d: &Device| {
        let mut o = dict! {"id" => &d.id, "label" => &d.label};
        if d.label.is_empty() {
            o.insert("tkey".into(), "headset_output".into());
        }
        o
    };
    devices.iter().map(option).collect()
}

fn pairs(devices: &[Device]) -> Vec<Vec<&String>> {
    devices.iter().map(|d| vec![&d.id, &d.label]).collect()
}

impl Ctx {
    fn memory_file(&self) -> PathBuf {
        self.config.join("output_preference.json")
    }

    fn channel_outputs_file(&self) -> PathBuf {
        self.config.join("channel_output_devices.json")
    }

    fn output_memory(&self) -> Memory {
        let saved = Value::from(store::read_dict(&self.memory_file()));
        let ids = saved.get("order").as_list().unwrap_or_default().iter();
        Memory(ids.filter_map(|v| v.as_str().map(String::from)).collect())
    }

    /// Channel -> the device it plays on instead of the headset.
    pub fn channel_outputs(&self) -> Dict {
        store::read_dict(&self.channel_outputs_file()).unwrap_or_default()
    }

    pub fn save_channel_outputs(&self, outputs: Dict) -> io::Result<()> {
        store::write(&self.channel_outputs_file(), &Value::Dict(outputs).dumps())
    }

    /// Stores the device of a channel, "" for the headset.
    pub fn set_channel_output(&self, channel: &str, id: &str) -> io::Result<()> {
        let mut outputs = self.channel_outputs();
        if id.is_empty() {
            outputs.shift_remove(channel);
        } else {
            outputs.insert(channel.into(), id.into());
        }
        self.save_channel_outputs(outputs)
    }

    /// Looks at the devices again. Some is where the Output channel has to
    /// move by itself.
    pub fn refresh_outputs(&self, sinks: &[Sink], physical_out: Option<&str>) -> Option<String> {
        let setting = self.general().get_str("external_output_device");
        let (memory, channel_outputs) = (self.output_memory(), self.channel_outputs());
        let now = self.tools.clock.monotonic();
        let mut o = lock(&self.outputs.0);
        if let Some(p) = physical_out {
            o.physical_out = p.into();
        }
        o.memory = memory;
        o.channel_outputs = channel_outputs;
        let live = o.update(sinks, &setting, now);
        if let Some(id) = &live {
            log::info!("the Output channel moves to {id} by itself");
        }
        live
    }

    pub fn physical_out(&self) -> String {
        lock(&self.outputs.0).physical_out.clone()
    }

    /// Something else than a page changed them: the last look is out of date.
    pub fn outputs_changed(&self) {
        lock(&self.outputs.0).refreshed = None;
    }

    /// Whether the last look is some seconds old.
    pub fn outputs_outdated(&self) -> bool {
        let refreshed = lock(&self.outputs.0).refreshed;
        refreshed.is_none_or(|t| self.tools.clock.monotonic() - t >= 5.0)
    }

    /// Links the Output channel to a device; false when its chain has to be
    /// built anew for that.
    pub fn move_output(&self, id: &str) -> bool {
        let moved = !id.is_empty() && self.tools.ensure_loopback_link(OUTPUT_NODE, id, None).0;
        if !moved {
            log::info!("the Output channel could not be moved to {id}");
        }
        lock(&self.outputs.0).rebuild = !moved;
        moved
    }

    /// Whether the last move failed; tells it once.
    pub fn take_output_rebuild(&self) -> bool {
        std::mem::take(&mut lock(&self.outputs.0).rebuild)
    }

    pub fn output_target(&self) -> Option<String> {
        lock(&self.outputs.0).target.clone()
    }

    pub fn set_output_target(&self, id: &str) {
        lock(&self.outputs.0).target = Some(id.into());
    }

    /// The user picked a device for the Output channel.
    pub fn output_picked(&self, id: &str) {
        let mut memory = self.output_memory();
        memory.remember(id);
        let text = Value::from(dict! {"order" => memory.0.clone()}).dumps_indent2();
        if let Err(e) = store::write(&self.memory_file(), &text) {
            log::warn!("could not save the output preference: {e}");
        }
        let until = self.tools.clock.monotonic() + PICK_SETTLES_S;
        let mut o = lock(&self.outputs.0);
        o.memory = memory;
        o.pending = Some((id.into(), until));
        o.current = Some(id.into());
        o.configured = true;
    }

    // ── what the pages show ─────────────────────────────────────────────────

    /// The names of the devices in use, per channel, and a note when the
    /// Output channel stands in for a missing device. Text after a NUL is a
    /// key to translate.
    pub fn output_labels(&self) -> (Dict, String) {
        let o = lock(&self.outputs.0);
        let current = |devices: &[Device], id: &str| {
            devices.iter().find(|d| d.id == id).or(devices.first()).map(|d| d.label.clone())
        };
        let mut labels = Dict::new();
        for ch in CHANNELS {
            let label = current(&o.channel_devices, o.channel_output(ch)).unwrap_or_default();
            let label = if label.is_empty() { "\0ui.headset_output".into() } else { label };
            labels.insert(ch.into(), label.into());
        }
        let output = current(&o.devices, o.current.as_deref().unwrap_or_default());
        labels.insert("output".into(), output.unwrap_or_else(|| "\0ui.output_none".into()).into());
        (labels, o.missed().map_or(String::new(), |m| format!("\0{m}")))
    }

    /// A channel's picker: (options, current).
    pub fn output_options(&self, channel: &str) -> Option<(Vec<Dict>, String)> {
        let o = lock(&self.outputs.0);
        if channel == "output" {
            return Some((options(&o.devices), o.current.clone().unwrap_or_default()));
        }
        let known = CHANNELS.contains(&channel);
        known.then(|| (options(&o.channel_devices), o.channel_output(channel).into()))
    }

    /// The Output channel as the Equalizer page has it.
    pub fn output_view(&self) -> Dict {
        let o = lock(&self.outputs.0);
        dict! {
            "devices" => pairs(&o.devices),
            "current" => o.current.clone().unwrap_or_default(),
            "fallback_note" => o.missed().unwrap_or_default(),
        }
    }

    /// The other channels as the Equalizer page has them.
    pub fn channel_output_views(&self) -> Dict {
        let o = lock(&self.outputs.0);
        let devices = Value::from(pairs(&o.channel_devices));
        let view = |ch: &str| dict! {"devices" => devices.clone(), "current" => o.channel_output(ch)};
        CHANNELS.iter().map(|ch| (ch.to_string(), view(ch).into())).collect()
    }
}

/// What the setting stores for a sink.
pub(crate) fn canonical_id(sinks: &[Sink], name: &str) -> String {
    let unstable = unstable_nicks(sinks);
    let id = sinks.iter().find(|s| s.name == name).map(|s| sink_identity(s, &unstable));
    id.filter(|i| !i.is_empty()).unwrap_or(name).into()
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::testing::{self, parity};

    fn sink(name: &str, nick: &str) -> Sink {
        Sink { name: name.into(), props: dict! {"node.nick" => nick, "node.description" => nick}, ..Default::default() }
    }

    #[test]
    fn memory_parity() {
        let parity = parity("home");
        let mut m = Memory::default();
        for s in parity.get("memory_steps").as_list().unwrap() {
            m.remember(s.get("id").as_str().unwrap());
            assert_eq!(&Value::from(m.0.clone()), s.get("order"));
        }
        let order = parity.get("memory_order").as_list().unwrap();
        let m = Memory(order.iter().map(|v| v.as_str().unwrap().into()).collect());
        for c in parity.get("memory_resolve").as_list().unwrap() {
            let ids: Vec<_> = c.get("available").as_list().unwrap().iter().filter_map(Value::as_str).collect();
            let got = m.resolve(&ids, c.get("fallback").as_str());
            assert_eq!(got, c.get("resolved").as_str().filter(|r| !r.is_empty()), "{c:?}");
            let missed = m.preferred_over(got.unwrap_or_default()).is_some();
            assert_eq!(Some(missed), c.get("is_fallback").as_bool(), "{c:?}");
        }
        for c in parity.get("short").as_list().unwrap() {
            let [long, want] = c.as_list().unwrap() else { panic!() };
            assert_eq!(Some(short(long.as_str().unwrap()).as_str()), want.as_str());
        }
    }

    #[test]
    fn follows_the_devices() {
        let headset = sink("alsa_output.usb-SteelSeries_X", "Arctis");
        let (tv, dac) = (sink("alsa_output.tv", "TV"), sink("alsa_output.dac", "DAC"));
        let mut o = Inner { memory: Memory(vec!["alsa_output.dac".into()]), ..Default::default() };
        let all = [headset.clone(), tv.clone(), dac.clone()];
        // The first look moves nothing.
        assert_eq!(o.update(&all, "TV", 0.0), None);
        assert_eq!((o.current.as_deref(), o.missed()), (Some("alsa_output.tv"), None));
        // Unplugged: the one used before, and back when it returns.
        assert_eq!(o.update(&[headset.clone(), dac.clone()], "TV", 5.0).as_deref(), Some("alsa_output.dac"));
        assert_eq!(o.update(&[headset.clone(), dac.clone()], "TV", 10.0), None);
        assert_eq!(o.update(&all, "TV", 15.0).as_deref(), Some("alsa_output.tv"));
        // Chosen elsewhere: whoever did it moves the channel.
        assert_eq!(o.update(&all, "DAC", 20.0), None);
        assert_eq!(o.current.as_deref(), Some("alsa_output.dac"));
        // Without any known one, the headset; it stands in for the DAC.
        assert_eq!(
            o.update(&[tv, headset], "DAC", 25.0).as_deref(), Some("alsa_output.usb-SteelSeries_X")
        );
        assert_eq!(o.missed().as_deref(), Some("DAC"));
        assert_eq!(o.update(&[], "DAC", 30.0), None);
        assert_eq!(o.current.as_deref(), Some(""));
    }

    #[test]
    fn waits_for_a_pick_to_settle() {
        let all = [sink("alsa_output.tv", "TV"), sink("alsa_output.dac", "DAC")];
        let mut o = Inner::default();
        o.update(&all, "TV", 0.0);
        o.pending = Some(("alsa_output.dac".into(), 30.0));
        o.current = Some("alsa_output.dac".into());
        assert_eq!(o.update(&all, "TV", 5.0), None);
        assert_eq!(o.current.as_deref(), Some("alsa_output.dac"));
        o.update(&all, "DAC", 10.0);
        assert_eq!(o.pending, None);
        // It never came: what the settings say counts again.
        o.pending = Some(("alsa_output.dac".into(), 30.0));
        o.update(&all, "TV", 31.0);
        assert_eq!((o.current.as_deref(), &o.pending), (Some("alsa_output.tv"), &None));
    }

    #[test]
    fn files() {
        let t = testing::ctx();
        t.ctx.output_picked("a");
        t.ctx.output_picked("b");
        assert_eq!(t.config("output_preference.json"), "{\n  \"order\": [\n    \"b\",\n    \"a\"\n  ]\n}");
        t.ctx.set_channel_output("game", "x").unwrap();
        t.ctx.set_channel_output("chat", "y").unwrap();
        t.ctx.set_channel_output("game", "").unwrap();
        assert_eq!(t.config("channel_output_devices.json"), r#"{"chat": "y"}"#);
        t.write_config("channel_output_devices.json", "[");
        assert!(t.ctx.channel_outputs().is_empty());
    }

    #[test]
    fn channel_pickers() {
        let sinks =
            [sink("alsa_output.usb-SteelSeries_A", "A"), sink("alsa_output.usb-SteelSeries_B", "B"), sink("bluez_output.x", "X")];
        let labels = |physical| channel_devices(&sinks, physical).into_iter().map(|d| d.label).collect::<Vec<_>>();
        assert_eq!(labels(""), ["A", "X"]);
        assert_eq!(labels("alsa_output.usb-SteelSeries_B"), ["B", "X"]);
        assert_eq!(options(&channel_devices(&[], "")), [
            dict! {"id" => "", "label" => "", "tkey" => "headset_output"}
        ]);
        assert_eq!(canonical_id(&sinks, "bluez_output.x"), "X");
        assert_eq!(canonical_id(&sinks, "gone"), "gone");
    }
}
