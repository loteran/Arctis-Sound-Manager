//! The HeSuVi 7.1 surround chain of a channel, the plain stereo downmix and
//! speaker levels chains that stand in for it, and the WAV it convolves with.

use crate::text::{Graph, HEADER, MODULE, POS_71, capitalize, clamp, fixed, ports, round, version_line};
use crate::{Env, files};
use asm_base::{Dict, Value, pyfmt};
use std::io;
use std::path::Path;

pub const HESUVI_CHANNELS: [&str; 8] = ["FL", "FR", "FC", "LFE", "RL", "RR", "SL", "SR"];
pub const DEFAULT_HRIR_ID: &str = "atmos";

/// In the header of a file without the convolver.
const OFF_MARKER: &str = "|  Spatial off";

/// Per-speaker gains in dB, in [`HESUVI_CHANNELS`] order.
pub type Gains = [f64; 8];

/// The stereo mix of 7.1 (ITU-R BS.775), left then right.
pub(crate) const DOWNMIX: [(&str, [(&str, f64); 4]); 2] = [
    ("L", [("FL", 1.0), ("FC", 0.7071), ("SL", 0.7071), ("RL", 0.7071)]),
    ("R", [("FR", 1.0), ("FC", 0.7071), ("SR", 0.7071), ("RR", 0.7071)]),
];

/// Each speaker's convolvers and their channel in the 14-channel WAV.
const CONVOLVERS: [(&str, usize); 16] = [
    ("FL_L", 0), ("FL_R", 1), ("SL_L", 2), ("SL_R", 3), ("RL_L", 4), ("RL_R", 5), ("FC_L", 6), ("FR_R", 7),
    ("FR_L", 8), ("SR_R", 9), ("SR_L", 10), ("RR_R", 11), ("RR_L", 12), ("FC_R", 13), ("LFE_L", 6), ("LFE_R", 13),
];
const FROM_GAIN: [&str; 16] = [
    "FL_L", "FL_R", "SL_L", "SL_R", "RL_L", "RL_R", "FC_L", "FR_R",
    "FR_L", "SR_R", "SR_L", "RR_R", "RR_L", "FC_R", "LFE_L", "LFE_R",
];
/// The convolvers and the input of their side's mixer.
const TO_MIXER: [(&str, usize); 16] = [
    ("FL_L", 1), ("FL_R", 1), ("SL_L", 2), ("SL_R", 2), ("RL_L", 3), ("RL_R", 3), ("FC_L", 4), ("FC_R", 4),
    ("FR_R", 5), ("FR_L", 5), ("SR_R", 6), ("SR_L", 6), ("RR_R", 7), ("RR_L", 7), ("LFE_R", 8), ("LFE_L", 8),
];

/// Game was there first and has no suffix.
fn suffix(channel: &str) -> String {
    if channel == "game" { String::new() } else { format!("-{channel}") }
}
pub fn hesuvi_conf_name(channel: &str) -> String {
    format!("sink-virtual-surround-7.1-hesuvi{}.conf", suffix(channel))
}
pub fn hesuvi_input_node(channel: &str) -> String {
    format!("effect_input.virtual-surround-7.1-hesuvi{}", suffix(channel))
}
pub fn hesuvi_output_node(channel: &str) -> String {
    format!("effect_output.virtual-surround-7.1-hesuvi{}", suffix(channel))
}
pub fn downmix_input_node(channel: &str) -> String {
    format!("effect_input.sonar-{channel}-downmix")
}
pub fn downmix_output_node(channel: &str) -> String {
    format!("effect_output.sonar-{channel}-downmix")
}
pub fn levels_input_node(channel: &str) -> String {
    format!("effect_input.sonar-{channel}-surround-levels")
}
pub fn levels_output_node(channel: &str) -> String {
    format!("effect_output.sonar-{channel}-surround-levels")
}

fn audible(gains: &Gains) -> bool {
    gains.iter().any(|g| g.abs() >= 0.05)
}

/// The gains as the file's header records them, "" when all are 0.
pub fn gains_segment(gains: &Gains) -> String {
    if !audible(gains) {
        return String::new();
    }
    let l: Vec<_> = HESUVI_CHANNELS.iter().zip(gains).map(|(ch, g)| format!("{ch}={g:+.1}")).collect();
    format!("  |  Gains: {}", l.join(" "))
}

/// How a surround chain and its stand-ins are described to PipeWire.
fn capture_props(node: &str) -> String {
    format!(
        "      capture.props = {{\n\
         \x20       node.name      = \"{node}\"\n\
         \x20       media.class    = Audio/Sink/Internal\n\
         \x20       audio.channels = 8\n\
         \x20       audio.position = [ {POS_71} ]\n      }}\n"
    )
}

fn playback_props(node: &str, dest: &str, extra: &str, channels: u32, position: &str) -> String {
    format!(
        "      playback.props = {{\n\
         \x20       node.name          = \"{node}\"\n\
         \x20       node.target        = \"{dest}\"\n\
         \x20       target.object      = \"{dest}\"\n\
         \x20       node.dont-fallback = true\n\
         \x20       node.linger        = true\n\
         {extra}\
         \x20       audio.channels     = {channels}\n\
         \x20       audio.position     = [ {position} ]\n      }}\n    }}\n  }}\n"
    )
}

fn names(description: &str) -> String {
    format!("      node.description = \"{description}\"\n      media.name       = \"{description}\"\n")
}

const LINKED_BY_US: &str = "        node.autoconnect   = false\n        node.pause-on-idle = false\n";

/// 7.1 to stereo, the speaker gains folded into the mix.
fn downmix_module(channel: &str, dest: &str, gains: Option<Gains>) -> String {
    let mut graph = Graph::new();
    for ch in HESUVI_CHANNELS {
        graph.node(format!("{{ type = builtin  label = copy  name = dm{ch} }}"));
    }
    let gain_of = |ch: &str| {
        HESUVI_CHANNELS.iter().zip(gains.unwrap_or_default()).find(|(c, _)| **c == ch).map_or(0.0, |(_, g)| g)
    };
    for (side, sources) in DOWNMIX {
        let mut controls = Vec::new();
        for (i, (ch, share)) in (1..).zip(sources) {
            let db = gain_of(ch);
            let share = if db.abs() >= 0.05 { round(share * 10f64.powf(db / 20.0), 4) } else { share };
            controls.push(format!("\"Gain {i}\" = {}", pyfmt::float(share)));
            graph.link(format!("dm{ch}:Out"), format!("dmix{side}:In {i}"));
        }
        graph.node(format!(
            "{{ type = builtin  label = mixer  name = dmix{side}  control = {{ {} }} }}", controls.join("  ")
        ));
    }
    format!(
        "{MODULE}{}{}        inputs  = [ {} ]\n        outputs = [ \"dmixL:Out\" \"dmixR:Out\" ]\n      }}\n{}{}",
        names(&format!("Stereo downmix ({})", capitalize(channel))),
        graph.section(),
        ports(HESUVI_CHANNELS, "dm", "In"),
        capture_props(&downmix_input_node(channel)),
        playback_props(&downmix_output_node(channel), dest, LINKED_BY_US, 2, "FL FR"),
    )
}

/// 7.1 to 7.1 with the speaker gains, for an output that has the speakers.
fn levels_module(channel: &str, dest: &str, gains: Option<Gains>) -> String {
    let mut graph = Graph::new();
    for (ch, gain) in HESUVI_CHANNELS.iter().zip(gains.unwrap_or_default()) {
        graph.node(shelf(&format!("lvl{ch}"), "10", gain));
    }
    format!(
        "{MODULE}{}{}        inputs  = [ {} ]\n        outputs = [ {} ]\n      }}\n{}{}",
        names(&format!("Surround levels ({})", capitalize(channel))),
        graph.section(),
        ports(HESUVI_CHANNELS, "lvl", "In"),
        ports(HESUVI_CHANNELS, "lvl", "Out"),
        capture_props(&levels_input_node(channel)),
        playback_props(&levels_output_node(channel), dest, LINKED_BY_US, 8, POS_71),
    )
}

/// A gain for the whole band, as a shelf from 10 Hz up.
fn shelf(name: &str, freq: &str, gain: f64) -> String {
    format!(
        "{{ type = builtin  name = {name}  label = bq_highshelf  \
         control = {{ Freq = {freq}  Q = 0.7071  Gain = {} }} }}",
        fixed(gain, 1)
    )
}

impl Env {
    // ── the spatial audio settings ──────────────────────────────────────────

    /// Empty when there are none yet, None when they cannot be read.
    fn spatial_settings(&self, channel: &str) -> Option<Dict> {
        let suffix = if channel == "game" { String::new() } else { format!("_{channel}") };
        let path = self.cfg(&format!("sonar_spatial_audio{suffix}.json"));
        if path.exists() { files::read_dict(&path) } else { Some(Dict::new()) }
    }

    /// Immersion and distance in percent.
    pub(crate) fn load_spatial_pct(&self, channel: &str) -> (i64, i64) {
        let pct = |d: &Dict, k: &str| d.get(k).map_or(Some(50), pyfmt::int_of);
        self.spatial_settings(channel)
            .and_then(|d| Some((pct(&d, "immersion")?, pct(&d, "distance")?)))
            .unwrap_or((50, 50))
    }

    pub(crate) fn load_channel_gains(&self, channel: &str) -> Gains {
        let settings = Value::Dict(self.spatial_settings(channel).unwrap_or_default());
        let saved = settings.get("channel_gains");
        HESUVI_CHANNELS.map(|ch| {
            pyfmt::float_of(saved.get(ch)).map_or(0.0, |g| round(clamp(g, -12.0, 6.0), 1))
        })
    }

    pub fn spatial_enabled(&self, channel: &str) -> bool {
        self.spatial_settings(channel).is_none_or(|d| d.get("enabled").is_none_or(Value::truthy))
    }

    /// Whether the channel needs its convolver: it costs time even while
    /// silent (#460). Auto keeps it, as it comes and goes without a restart.
    pub fn hesuvi_wanted(&self, channel: &str) -> bool {
        self.spatial_enabled(channel)
    }

    /// Whether the file has a convolver it should not have, or lacks one.
    pub(crate) fn off_drift(&self, text: &str, channel: &str) -> bool {
        text.contains(OFF_MARKER) == self.hesuvi_wanted(channel)
    }

    pub fn spatial_auto(&self, channel: &str) -> bool {
        self.spatial_settings(channel).is_some_and(|d| d.get("auto").is_some_and(Value::truthy))
    }

    /// "speakers" or "headphones".
    pub fn spatial_mode(&self, channel: &str) -> &'static str {
        let settings = self.spatial_settings(channel).unwrap_or_default();
        match settings.get("mode").and_then(Value::as_str) {
            Some("speakers") => "speakers",
            _ => "headphones",
        }
    }

    /// The gains for the downmix, None when it has none to apply.
    pub(crate) fn speaker_mode_gains(&self, channel: &str) -> Option<Gains> {
        self.passthrough_level_gains(channel).filter(|_| self.spatial_mode(channel) == "speakers")
    }

    /// The gains for a 7.1 output, None when there are none to apply.
    pub fn passthrough_level_gains(&self, channel: &str) -> Option<Gains> {
        let gains = self.load_channel_gains(channel);
        (self.spatial_enabled(channel) && audible(&gains)).then_some(gains)
    }

    /// The Volume Boost of the channel's EQ, which the limiter must know.
    pub(crate) fn hesuvi_boost_db(&self, channel: &str) -> f64 {
        clamp(self.load_eq_state(channel).map_or(0.0, |s| s.boost_db), -12.0, 12.0)
    }

    /// Where the channel plays: the output the user chose for it while that
    /// is present, else the headset.
    pub fn channel_destination(&self, channel: &str) -> String {
        self.channel_destination_in(channel, |name| self.host.output_node(name))
    }

    /// The same with another [`crate::Host::output_node`].
    pub fn channel_destination_in(
        &self, channel: &str, output_node: impl FnOnce(&str) -> Option<String>,
    ) -> String {
        let headset =
            if channel == "chat" { &self.physical_out_chat } else { &self.physical_out_game };
        let saved = files::read_dict(&self.cfg("channel_output_devices.json")).unwrap_or_default();
        let chosen = saved.get(channel).and_then(Value::as_str).unwrap_or_default();
        if chosen.is_empty() || chosen == headset {
            self.note_absent(channel, "");
            return headset.clone();
        }
        if let Some(node) = output_node(chosen) {
            self.note_absent(channel, "");
            return node;
        }
        if self.note_absent(channel, chosen) {
            log::info!("{channel}: the saved output {chosen} is not present, using {headset}");
        }
        headset.clone()
    }

    // ── the file ────────────────────────────────────────────────────────────

    /// Writes the surround chain of `channel`, to `output` or the live file,
    /// and returns the text. None, and nothing written, without a headset.
    pub fn generate_hesuvi_conf(
        &self, immersion: i64, distance: i64, output: Option<&Path>, channel: &str,
    ) -> io::Result<Option<String>> {
        if !self.device_attached() {
            log::warn!("Skipping HeSuVi config generation: no Arctis device attached.");
            return Ok(None);
        }
        if channel == "game" {
            let duplicate = self.sinks_conf_dir().join(hesuvi_conf_name("game"));
            if duplicate.exists() {
                log::warn!("Removing duplicate HeSuVi config from pipewire.conf.d");
                std::fs::remove_file(duplicate)?;
            }
        }
        let text = self.hesuvi_text(immersion.clamp(0, 100), distance.clamp(0, 100), channel);
        match output {
            Some(path) => files::write_conf(path, &text)?,
            None => files::write_conf(&self.hesuvi_conf_path(channel), &text)?,
        }
        Ok(Some(text))
    }

    fn hesuvi_text(&self, immersion: i64, distance: i64, channel: &str) -> String {
        let dest = self.channel_destination(channel);
        let boost = self.hesuvi_boost_db(channel);
        let gains = self.load_channel_gains(channel);
        // What the drift checks read back.
        let mut header = format!(
            "# HeSuVi 7.1 Virtual Surround  |  Immersion: {immersion}%  |  Distance: {distance}%"
        );
        if boost > 0.01 {
            header += &format!("  |  Boost: {} dB", fixed(boost, 1));
        }
        header += &gains_segment(&gains);
        if !self.hesuvi_wanted(channel) {
            return format!(
                "{HEADER}{}{header}  {OFF_MARKER}\ncontext.modules = [\n{}{}]\n",
                version_line(),
                downmix_module(channel, &dest, None),
                levels_module(channel, &dest, None),
            );
        }
        let wav = self.hrir_dest();

        let mut g = Graph::new();
        g.node("# duplicate inputs");
        for ch in HESUVI_CHANNELS {
            g.node(format!("{{ type = builtin  label = copy  name = copy{ch} }}"));
        }
        g.node("# immersion gain");
        for (ch, gain) in HESUVI_CHANNELS.iter().zip(gains) {
            g.node(shelf(&format!("gain{ch}"), "10", immersion as f64 / 100.0 * 12.0 + gain));
        }
        g.node("# apply hrir — HeSuVi 14-channel WAV");
        for (name, index) in CONVOLVERS {
            g.node(format!(
                "{{ type = builtin  label = convolver  name = conv{name}  \
                 config = {{ filename = \"{}\" channel = {index:2} }} }}",
                wav.display()
            ));
        }
        g.node("# stereo output mixers");
        g.node("{ type = builtin  label = mixer  name = mixL }");
        g.node("{ type = builtin  label = mixer  name = mixR }");

        g.link_comment("copy → gain");
        for ch in HESUVI_CHANNELS {
            g.link(format!("copy{ch}:Out"), format!("gain{ch}:In"));
        }
        g.link_comment("gain → convolvers");
        for name in FROM_GAIN {
            let (ch, _) = name.split_once('_').unwrap_or_default();
            g.link(format!("gain{ch}:Out"), format!("conv{name}:In"));
        }
        g.link_comment("convolvers → mixers");
        for (name, input) in TO_MIXER {
            let (_, side) = name.split_once('_').unwrap_or_default();
            g.link(format!("conv{name}:Out"), format!("mix{side}:In {input}"));
        }

        let mut out = ["mixL:Out", "mixR:Out"];
        if let Some(plate) = self.host.ladspa("plate_1423.so").filter(|_| distance > 0) {
            g.node("# distance reverb (LADSPA plate — requires swh-plugins)");
            for side in ["L", "R"] {
                g.node(format!(
                    "{{ type = ladspa  name = plate_{side}  plugin = {plate}  label = plate  control = {{ \
                     \"Reverb time\" = 2.5  \"Damping\" = 0.5  \"Dry/wet mix\" = {} }} }}",
                    fixed(distance as f64 / 100.0, 2)
                ));
            }
            g.link_comment("mixers → plate reverb");
            g.link(out[0], "plate_L:Input");
            g.link(out[1], "plate_R:Input");
            out = ["plate_L:Left output", "plate_R:Right output"];
        }
        if let Some(limiter) = self.host.ladspa("fast_lookahead_limiter_1913.so") {
            // The boost is taken off before the limiter and given back after
            // it, or the limiter would undo it (#237).
            let makeup = boost > 0.01;
            g.node("# output limiter (LADSPA fast lookahead — requires swh-plugins)");
            g.node(format!(
                "{{ type = ladspa  name = limiter  plugin = {limiter}  label = fastLookaheadLimiter  \
                 control = {{ \"Input gain (dB)\" = {}  \"Limit (dB)\" = -1.0  \"Release time (s)\" = 0.1 }} }}",
                fixed(if makeup { -boost } else { 0.0 }, 1)
            ));
            g.link_comment("-> output limiter");
            g.link(out[0], "limiter:Input 1");
            g.link(out[1], "limiter:Input 2");
            out = ["limiter:Output 1", "limiter:Output 2"];
            if makeup {
                g.node("# Volume Boost make-up gain, reapplied after the limiter (issue #237)");
                g.node(shelf("boostL", "10.0", boost));
                g.node(shelf("boostR", "10.0", boost));
                g.link_comment("limiter -> Volume Boost make-up gain");
                g.link(out[0], "boostL:In");
                g.link(out[1], "boostR:In");
                out = ["boostL:Out", "boostR:Out"];
            }
        }

        let description = match channel {
            "game" => "Virtual Surround Sink".to_string(),
            _ => format!("Virtual Surround Sink ({})", capitalize(channel)),
        };
        let speakers = self.speaker_mode_gains(channel);
        let levels = self.passthrough_level_gains(channel);
        if speakers.is_some() {
            header += "  |  Speakers";
        }
        if levels.is_some() {
            header += "  |  Levels";
        }
        format!(
            "{HEADER}{}{header}\ncontext.modules = [\n{MODULE}{}{}\
             \x20       inputs  = [ {} ]\n        outputs = [ \"{}\" \"{}\" ]\n      }}\n{}{}{}{}]\n",
            version_line(),
            names(&description),
            g.section(),
            ports(HESUVI_CHANNELS, "copy", "In"),
            out[0],
            out[1],
            capture_props(&hesuvi_input_node(channel)),
            playback_props(
                &hesuvi_output_node(channel), &dest, "        node.pause-on-idle = false\n", 2, "FL FR"
            ),
            downmix_module(channel, &dest, speakers),
            levels_module(channel, &dest, levels),
        )
    }

    // ── the HRIR WAV ────────────────────────────────────────────────────────

    /// PipeWire has the old file mapped: it is replaced, never written into.
    fn install_hrir(&self, src: &Path) -> io::Result<()> {
        files::replace_file(&self.hrir_dest(), |tmp| std::fs::copy(src, tmp).map(drop))
    }

    /// Copies the HRIR `id` (else the configured one, else the default) into
    /// place when there is none; true when it did.
    pub(crate) fn ensure_hrir_materialized(&self, id: &str) -> bool {
        if self.hrir_dest().metadata().is_ok_and(|m| m.len() > 0) {
            return false;
        }
        let id = if id.is_empty() { &self.hrir_id } else { id };
        let bundled = |id: &str| if id.is_empty() { None } else { self.host.hrir_wav(id) };
        let Some(src) = bundled(id).or_else(|| bundled(DEFAULT_HRIR_ID)) else {
            log::warn!("No bundled HRIR WAV available to materialise");
            return false;
        };
        self.install_hrir(&src)
            .inspect_err(|e| log::warn!("Failed to materialise HRIR WAV: {e}"))
            .is_ok()
    }

    /// Puts the chosen HRIR ("" = the default) in place; true when it was not
    /// there already, and filter-chain must be restarted to read it.
    pub fn install_hrir_choice(&self, id: &str) -> io::Result<bool> {
        let id = if id.is_empty() { DEFAULT_HRIR_ID } else { id };
        let Some(src) = self.host.hrir_wav(id) else {
            log::warn!("HRIR WAV not found: {id}");
            return Ok(false);
        };
        if std::fs::read(self.hrir_dest()).is_ok_and(|old| std::fs::read(&src).is_ok_and(|new| new == old)) {
            return Ok(false);
        }
        self.install_hrir(&src).map(|()| true)
    }
}
