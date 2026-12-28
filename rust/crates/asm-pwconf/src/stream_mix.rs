//! The Streamer mode mix: every channel and the microphone in one stereo
//! source for a streaming application.

use crate::hesuvi::{DOWNMIX, HESUVI_CHANNELS};
use crate::text::{Graph, HEADER, MODULE, fixed, ports, version_line};
use crate::{Env, files};
use asm_base::{Dict, Value, dict, pyfmt};
use indexmap::IndexMap;
use std::io;
use std::path::Path;

pub const STREAM_MIX_INPUT_NODE: &str = "effect_input.sonar-stream-mix";
pub const STREAM_MIX_OUTPUT_NODE: &str = "effect_output.sonar-stream-mix";

/// In the order of the mixers' inputs.
pub const STREAM_CHANNELS: [&str; 5] = ["game", "chat", "media", "aux", "mic"];

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct StreamChannelState {
    /// 0 to 100.
    pub volume: i64,
    pub muted: bool,
}

/// The mix of every stream channel, in [`STREAM_CHANNELS`] order.
pub type StreamMix = IndexMap<&'static str, StreamChannelState>;

fn volume_of(v: &Value) -> i64 {
    match v {
        Value::Int(i) => (*i).clamp(0, 100),
        Value::BigInt(s) if s.starts_with('-') => 0,
        Value::Float(f) if f.is_finite() => (pyfmt::round_even(*f) as i64).clamp(0, 100),
        _ => 100,
    }
}

/// The linear gain of a volume (cubic, as PulseAudio's).
pub fn stream_gain(state: StreamChannelState) -> f64 {
    if state.muted { 0.0 } else { (state.volume.clamp(0, 100) as f64 / 100.0).powf(3.0) }
}

/// The controls of the running chain that set `mix`.
pub fn stream_mix_controls(mix: &StreamMix) -> Vec<(String, f64)> {
    let gains = (1..).zip(mix.values()).map(|(i, s)| (i, stream_gain(*s)));
    gains.flat_map(|(i, g)| ["mixL", "mixR"].map(|m| (format!("{m}:Gain {i}"), g))).collect()
}

impl Env {
    /// Full volume for whatever is not saved.
    pub fn load_stream_mix(&self) -> StreamMix {
        let saved = Value::Dict(files::read_dict(&self.cfg("stream_mix.json")).unwrap_or_default());
        let state = |ch| {
            let s = saved.get(ch);
            StreamChannelState {
                volume: volume_of(s.get("volume")),
                muted: s.get("muted").as_bool().unwrap_or(false),
            }
        };
        STREAM_CHANNELS.into_iter().map(|ch| (ch, state(ch))).collect()
    }

    /// Changes what is given of one channel.
    pub fn save_stream_mix_channel(&self, channel: &str, volume: Option<i64>, muted: Option<bool>) {
        let mut mix = self.load_stream_mix();
        let Some(state) = mix.get_mut(channel) else {
            log::warn!("save_stream_mix_channel: unknown channel {channel:?}");
            return;
        };
        state.volume = volume.map_or(state.volume, |v| v.clamp(0, 100));
        state.muted = muted.unwrap_or(state.muted);
        let json: Dict = mix
            .iter()
            .map(|(ch, s)| (ch.to_string(), dict! {"volume" => s.volume, "muted" => s.muted}.into()))
            .collect();
        if let Err(e) = files::write_json(&self.cfg("stream_mix.json"), json) {
            log::warn!("could not save the stream mix state: {e}");
        }
    }

    /// Writes the mix, to `output` or the live file, and returns the text.
    pub(crate) fn generate_stream_mix_conf(&self, output: Option<&Path>) -> io::Result<String> {
        const SURROUND: [(&str, &str); 3] = [("game", "g"), ("media", "m"), ("aux", "a")];
        let mix = self.load_stream_mix();
        let mut g = Graph::with_indent("          ");
        let copy = |g: &mut Graph, name: &str| {
            g.node(format!("{{ type = builtin  label = copy  name = {name} }}"));
        };
        let mixer = |g: &mut Graph, name: &str, gains: Vec<String>| {
            let gains: Vec<_> =
                (1..).zip(gains).map(|(i, gain)| format!("\"Gain {i}\" = {gain}")).collect();
            g.node(format!(
                "{{ type = builtin  label = mixer  name = {name}  control = {{ {} }} }}", gains.join("  ")
            ));
        };
        for (_, prefix) in SURROUND {
            for ch in HESUVI_CHANNELS {
                copy(&mut g, &format!("{prefix}{ch}"));
            }
            for (side, sources) in DOWNMIX {
                let name = format!("{prefix}mix{side}");
                mixer(&mut g, &name, sources.iter().map(|(_, gain)| pyfmt::float(*gain)).collect());
                for (i, (ch, _)) in (1..).zip(sources) {
                    g.link(format!("{prefix}{ch}:Out"), format!("{name}:In {i}"));
                }
            }
        }
        for name in ["chatL", "chatR", "mic"] {
            copy(&mut g, name);
        }
        for side in ["L", "R"] {
            let name = format!("mix{side}");
            mixer(&mut g, &name, mix.values().map(|s| fixed(stream_gain(*s), 6)).collect());
            for (i, feed) in (1..).zip(["gmix", "chat", "mmix", "amix", "mic"]) {
                let side = if feed == "mic" { "" } else { side };
                g.link(format!("{feed}{side}:Out"), format!("{name}:In {i}"));
            }
        }
        let inputs = [
            ports(HESUVI_CHANNELS, "g", "In"),
            ports(["L", "R"], "chat", "In"),
            ports(HESUVI_CHANNELS, "m", "In"),
            ports(HESUVI_CHANNELS, "a", "In"),
            ports(["mic"], "", "In"),
        ];
        let count = 27;
        let positions: Vec<_> = (0..count).map(|n| format!("AUX{n}")).collect();
        let label = if self.channel_label.is_empty() { &self.device_name } else { &self.channel_label };
        let description = match label.as_str() {
            l if !l.is_empty() && self.device_attached() => format!("{l} Stream Mix"),
            _ => "Arctis Stream Mix".into(),
        };
        let text = format!(
            "{HEADER}{}# Streamer mode mix: Game, Chat, Media, Aux, Mic -> stereo Audio/Source\n\
             context.modules = [\n{MODULE}\
             \x20     node.description = \"{description}\"\n\
             \x20     media.name       = \"{description}\"\n{}\
             \x20       inputs  = [ {} ]\n\
             \x20       outputs = [ \"mixL:Out\" \"mixR:Out\" ]\n      }}\n\
             \x20     capture.props = {{\n\
             \x20       node.name          = \"{STREAM_MIX_INPUT_NODE}\"\n\
             \x20       media.class        = Audio/Sink/Internal\n\
             \x20       node.autoconnect   = false\n\
             \x20       node.pause-on-idle = false\n\
             \x20       node.linger        = true\n\
             \x20       audio.channels     = {count}\n\
             \x20       audio.position     = [ {} ]\n      }}\n\
             \x20     playback.props = {{\n\
             \x20       node.name          = \"{STREAM_MIX_OUTPUT_NODE}\"\n\
             \x20       node.description   = \"{description}\"\n\
             \x20       media.class        = Audio/Source\n\
             \x20       node.autoconnect   = false\n\
             \x20       node.pause-on-idle = false\n\
             \x20       node.linger        = true\n\
             \x20       audio.channels     = 2\n\
             \x20       audio.position     = [ FL FR ]\n      }}\n    }}\n  }}\n]\n",
            version_line(),
            g.section(),
            inputs.join(" "),
            positions.join(" "),
        );
        match output {
            Some(path) => files::write_conf(path, &text)?,
            None => files::write_conf(&self.stream_mix_conf_path(), &text)?,
        }
        Ok(text)
    }

    /// Creates or removes the mix so that it exists exactly in Streamer mode
    /// (`enabled`, or the setting). True when filter-chain must be restarted.
    pub fn sync_stream_mix_conf(&self, enabled: Option<bool>) -> bool {
        let path = self.stream_mix_conf_path();
        let on = enabled.unwrap_or(self.streamer_mode);
        if self.safe_mode_active() || on == path.exists() {
            return false;
        }
        let done =
            if on { self.generate_stream_mix_conf(None).map(drop) } else { std::fs::remove_file(path) };
        done.inspect_err(|e| log::warn!("sync_stream_mix_conf: {e}")).is_ok()
    }
}
