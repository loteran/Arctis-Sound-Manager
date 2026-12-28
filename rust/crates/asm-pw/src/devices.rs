//! The headset's sinks and microphone, the ChatMix volumes and the default
//! device.

use crate::{
    Overrides, Result, Sink, SinkInput, Tools,
    app_override_key, ducking_of, first_non_empty, resolve_device_name, sink_candidates, volume_flat,
};
use asm_base::{Dict, dict, pyfmt};
use indexmap::IndexMap;

/// Channel -> its loopback's stream, whose volume is the channel's mix level.
pub const MIX_STREAM_NAMES: [(&str, &str); 4] = [
    ("game", "Arctis_Game_sink_out"),
    ("chat", "Arctis_Chat_sink_out"),
    ("media", "Arctis_Media_sink_out"),
    ("aux", "Arctis_Aux_sink_out"),
];

/// Sonar's x/(2-x) gain as PulseAudio's cubic volume.
pub(crate) fn mix_to_volume(pct: i64) -> f64 {
    let x = pct.clamp(0, 100) as f64 / 100.0;
    (x / (2.0 - x)).powf(1.0 / 3.0)
}

pub(crate) fn volume_to_mix(volume: f64) -> i64 {
    let g = volume.clamp(0.0, 1.0).powi(3);
    pyfmt::round_even(200.0 * g / (1.0 + g)) as i64
}

/// The mix level of each channel, None where its loopback is not running.
/// `ducking`: [`Tools::ducking`], which is no part of the mix.
pub fn mix_stream_levels(inputs: &[SinkInput], ducking: f64) -> IndexMap<&'static str, Option<i64>> {
    let level = |stream| inputs.iter().find(|si| si.prop("node.name") == stream);
    MIX_STREAM_NAMES
        .iter()
        .map(|(ch, stream)| (*ch, level(*stream).map(|si| volume_to_mix(volume_flat(&si.volume) / ducking_of(ch, ducking)))))
        .collect()
}

/// The balance as `{channels, chat, included}`: the mean level of those of
/// `channels` that are there, and Chat's; empty when either side is missing.
pub fn summarize_mix(levels: &IndexMap<&'static str, Option<i64>>, channels: &[String]) -> Dict {
    let level = |ch: &str| levels.get(ch).copied().flatten();
    let (included, there): (Vec<&String>, Vec<i64>) =
        channels.iter().filter_map(|ch| Some((ch, level(ch)?))).unzip();
    let Some(chat) = level("chat").filter(|_| !there.is_empty()) else { return Dict::new() };
    let mean = there.iter().sum::<i64>() as f64 / there.len() as f64;
    dict! {"channels" => pyfmt::round_even(mean) as i64, "chat" => chat, "included" => included}
}

/// `int(s, 16)`.
fn hex(s: &str) -> Option<i64> {
    let s = pyfmt::strip(s);
    let digits = s.strip_prefix("0x").or_else(|| s.strip_prefix("0X")).unwrap_or(s);
    i64::from_str_radix(digits, 16).ok()
}

impl Sink {
    /// The USB vendor id of the sink's device.
    pub fn vendor_id(&self) -> Option<i64> {
        hex(self.prop("device.vendor.id"))
    }
}

/// A device's own sink or source; `product_ids` None is any product.
pub(crate) fn is_device(s: &Sink, vendor: i64, product_ids: Option<&[i64]>) -> bool {
    s.vendor_id() == Some(vendor)
        && product_ids
            .is_none_or(|p| hex(s.prop("device.product.id")).is_some_and(|id| p.contains(&id)))
}

/// The headset's (game, chat) outputs; both the same on a headset with one.
pub(crate) fn classify_arctis_sinks<'a>(
    all: &'a [Sink], vendor: i64, product_ids: Option<&[i64]>,
) -> Option<(&'a Sink, &'a Sink)> {
    let sinks: Vec<&Sink> = all.iter().filter(|s| is_device(s, vendor, product_ids)).collect();
    let find = |suffix: &str, channels: usize| {
        let by_name = sinks.iter().find(|s| s.prop("node.name").ends_with(suffix));
        by_name.or_else(|| sinks.iter().find(|s| s.channel_count == channels)).copied()
    };
    let chat = find("pro-output-0", 1).or(sinks.first().copied())?;
    let game = find("pro-output-1", 2).or(sinks.get(1).copied()).unwrap_or(chat);
    Some((game, chat))
}

/// The device's first microphone.
pub(crate) fn physical_source<'a>(
    sources: &'a [Sink], vendor: i64, product_ids: Option<&[i64]>,
) -> Option<&'a Sink> {
    sources
        .iter()
        .find(|s| is_device(s, vendor, product_ids) && s.prop("device.class") != "monitor")
}

/// Real inputs that can feed the Micro EQ, as (node.name, label).
pub fn micro_source_options(sources: &[Sink]) -> IndexMap<String, String> {
    let mut out = IndexMap::new();
    for s in sources {
        let n = s.prop("node.name");
        let real = !n.is_empty()
            && !n.ends_with(".monitor")
            && s.prop("media.class") != "Audio/Source/Virtual"
            && s.prop("device.class") != "monitor"
            && !n.starts_with("effect_")
            && !n.contains("sonar-");
        if real {
            let label = first_non_empty(&[s.prop("node.description"), &s.description, n]);
            out.entry(n.to_string()).or_insert_with(|| label.to_string());
        }
    }
    out
}

const ASM_SINK_FRAGMENTS: [&str; 8] = [
    "Arctis_Game", "Arctis_Chat", "Arctis_Media",
    "effect_input.sonar-game-eq", "effect_input.sonar-chat-eq", "effect_input.sonar-media-eq",
    "effect_input.sonar-output-eq", "effect_input.virtual-surround-7.1-hesuvi",
];

/// Whether a stream already is on the sink the user pinned it to.
fn is_where_pinned(si: &SinkInput, current: &str, overrides: &Overrides) -> bool {
    let app = si.prop("application.name");
    let key = app_override_key(app, si.prop("application.process.binary"));
    let pin = |k: &str| overrides.get(k).filter(|p| !p.is_empty());
    pin(&key).or_else(|| pin(app)).is_some_and(|p| current.contains(p.as_str()))
}

impl Tools {
    /// ChatMix: `channels` (of game, media, aux) at `media_mix` percent, the
    /// rest at 100, chat at `chat_mix`.
    pub fn set_mix(&self, media_mix: i64, chat_mix: i64, channels: &[String]) -> Result<()> {
        let inputs = self.pulse_sink_inputs()?;
        let ducking = self.ducking();
        for (ch, stream) in MIX_STREAM_NAMES {
            let factor = ducking_of(ch, ducking);
            let pct = match ch {
                "chat" => chat_mix,
                _ if channels.iter().any(|c| c == ch) => media_mix,
                _ => 100,
            }
            .clamp(0, 100);
            for si in inputs.iter().filter(|si| si.prop("node.name") == stream) {
                if volume_to_mix(volume_flat(&si.volume) / factor) != pct
                    && let Err(e) = self.set_sink_input_volume_all(si, mix_to_volume(pct) * factor)
                {
                    log::debug!("set_mix: {e}");
                }
            }
        }
        Ok(())
    }

    /// Tries for 15 s: the sound server may be restarting.
    fn patiently<T>(&self, get: impl Fn() -> Result<Vec<T>>) -> Vec<T> {
        for _ in 0..15 {
            match get() {
                Ok(l) => return l,
                Err(_) => self.clock.sleep(1.0),
            }
        }
        Vec::new()
    }

    /// The sinks, waiting for a restarting sound server; empty if it stays
    /// away.
    pub fn sink_list_wrapper(&self) -> Vec<Sink> {
        self.patiently(|| self.pulse_sinks())
    }

    /// The headset's (game, chat) outputs.
    pub fn get_arctis_sinks_classified(
        &self, vendor: i64, product_ids: Option<&[i64]>,
    ) -> Option<(Sink, Sink)> {
        let sinks = self.sink_list_wrapper();
        classify_arctis_sinks(&sinks, vendor, product_ids).map(|(g, c)| (g.clone(), c.clone()))
    }

    /// The headset's microphone.
    pub fn get_physical_source(&self, vendor: i64, product_ids: Option<&[i64]>) -> Option<Sink> {
        physical_source(&self.patiently(|| self.pulse_sources()), vendor, product_ids).cloned()
    }

    /// Makes `output` (a saved id: a node name or nick) the default sink and
    /// moves the streams on ASM's sinks there, except those the user pinned.
    pub fn redirect_audio(&self, output: &str) {
        let find = |sinks: &[Sink]| {
            let named = resolve_device_name(output, &sink_candidates(sinks));
            named
                .and_then(|n| sinks.iter().find(|s| s.name == n))
                .or_else(|| sinks.iter().find(|s| [s.prop("node.nick"), s.prop("node.name")].contains(&output)))
                .cloned()
        };
        let stopping = self.stopping();
        let mut found = None;
        for attempt in 0..if stopping { 1 } else { 5 } {
            if attempt > 0 {
                self.clock.sleep(0.4);
            }
            let sinks = self.sink_list_wrapper();
            if let Some(s) = find(&sinks) {
                found = Some((s, sinks));
                break;
            }
        }
        let Some((sink, sinks)) = found else {
            let output = pyfmt::repr_str(output);
            if stopping {
                log::info!("redirect_audio: sink {output} not present while stopping — redirect skipped");
            } else {
                log::warn!("redirect_audio: sink {output} not found");
            }
            return;
        };
        if let Err(e) = self.set_default_sink(&sink.name) {
            log::debug!("redirect_audio: {e}");
        }
        let target = first_non_empty(&[sink.prop("node.name"), &sink.name]);
        if !target.is_empty() && self.runner.look_path("pw-metadata") {
            let payload = format!("{{\"name\": {}}}", pyfmt::json_string(target));
            for key in ["default.configured.audio.sink", "default.audio.sink"] {
                if let Err(e) = self.run(3.0, &["pw-metadata", "0", key, &payload]) {
                    log::debug!("redirect_audio: {e}");
                }
            }
        }
        let overrides = self.load_overrides();
        let Ok(inputs) = self.pulse_sink_inputs() else { return };
        for si in inputs {
            let Some(cur) = sinks.iter().find(|s| Some(s.index) == si.sink) else { continue };
            let name = first_non_empty(&[cur.prop("node.name"), &cur.name]);
            if cur.index != sink.index
                && !is_where_pinned(&si, name, &overrides)
                && ASM_SINK_FRAGMENTS.iter().any(|f| name.contains(f))
                && let Err(e) = self.move_sink_input(si.index, sink.index)
            {
                log::debug!("redirect_audio: {e}");
            }
        }
    }

    pub fn get_default_device(&self) -> Option<Sink> {
        let name = self.pulse_server_info().ok()?.default_sink_name?;
        self.sink_list_wrapper().into_iter().find(|s| s.prop("node.name") == name)
    }

    pub fn has_source(&self, node_name: &str) -> bool {
        self.pulse_sources().is_ok_and(|l| l.iter().any(|s| s.prop("node.name") == node_name))
    }

    pub fn set_sink_volume_by_node(&self, node_name: &str, pct: i64) -> bool {
        let sinks = self.sink_list_wrapper();
        let v = pct.clamp(0, 100) as f64 / 100.0;
        sinks
            .iter()
            .find(|s| s.prop("node.name") == node_name)
            .is_some_and(|s| self.set_sink_volumes(s, &vec![v; s.volume.len()]).is_ok())
    }
}
