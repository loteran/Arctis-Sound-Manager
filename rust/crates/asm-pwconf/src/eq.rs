//! The Sonar EQ chain of a playback channel.

use crate::text::{Graph, HEADER, MODULE, POS_71, capitalize, clamp, fixed, round, version_line};
use crate::{Env, files, parse};
use asm_base::{Value, pyfmt};
use std::io;
use std::path::PathBuf;

/// The surround chain the Game EQ plays into; the Media and Aux files name it
/// too and are linked to their own at run time.
pub const SURROUND: &str = "effect_input.virtual-surround-7.1-hesuvi";

#[derive(Clone, Debug, PartialEq)]
pub struct EqBand {
    pub freq: f64,
    pub gain: f64,
    pub q: f64,
    /// Sonar's filter type: "peakingEQ", "lowShelving", "byPass", …
    pub kind: String,
    pub enabled: bool,
}

/// The settings of a playback channel's EQ.
#[derive(Clone, Debug, Default)]
pub struct EqParams {
    pub bands: Vec<EqBand>,
    pub basses_db: f64,
    pub voix_db: f64,
    pub aigus_db: f64,
    pub boost_db: f64,
    /// The smart_volume settings, or Null.
    pub smart_volume: Value,
    /// Another output than the channel's usual one.
    pub target: Option<String>,
    /// Where to write. None is the live file, which also saves the state.
    pub output_path: Option<PathBuf>,
}

/// Follows a bandPassPeakQ, whose peak gain is its Q.
const GAIN_STAGE: &str = "gainStage";

const RACK: [&str; 5] = ["peakingEQ", "lowShelving", "highShelving", "highPass", "lowPass"];

/// Where an unused filter of a type waits: at 0 dB, or for a pass filter at
/// the end of its range, where PipeWire lets everything through unchanged
/// (biquad.c). The low-pass is above half of any sample rate.
fn parked_freq(kind: &str) -> f64 {
    match kind {
        "highPass" => 0.0,
        "lowPass" => 192000.0,
        _ => 1000.0,
    }
}

/// Whether the band is the unused slot of a pass filter.
pub(crate) fn is_parked(band: &EqBand) -> bool {
    matches!(band.kind.as_str(), "highPass" | "lowPass") && band.freq == parked_freq(&band.kind)
}

fn silent(gain: f64) -> bool {
    gain.abs() < 0.01
}

/// Whether the band leaves the sound as it is.
fn is_neutral(band: &EqBand) -> bool {
    RACK[..3].contains(&band.kind.as_str()) && silent(band.gain)
}

fn smart_volume_on(settings: &Value) -> bool {
    settings.get("enabled").truthy()
}

/// The slots of the EQ. Unused ones are there without effect, so that changing
/// a band or the preset changes values only and needs no restart of the chain
/// (#493).
fn band_rack(active: &[EqBand]) -> Vec<EqBand> {
    let mut rack = Vec::new();
    for kind in RACK {
        let used: Vec<_> = active.iter().filter(|b| b.kind == kind).cloned().collect();
        let size = match kind {
            "peakingEQ" => 16 + used.len().saturating_sub(16).div_ceil(8) * 8,
            // Some presets have two.
            "highShelving" => used.len().max(2),
            _ => used.len().max(1),
        };
        let spare = size - used.len();
        rack.extend(used);
        let unity = EqBand { freq: parked_freq(kind), gain: 0.0, q: 0.7071, kind: kind.into(), enabled: true };
        rack.extend(std::iter::repeat_n(unity, spare));
    }
    for band in active.iter().filter(|b| !RACK.contains(&b.kind.as_str())) {
        rack.push(band.clone());
        if band.kind == "bandPassPeakQ" {
            rack.push(EqBand { gain: 0.0, kind: GAIN_STAGE.into(), enabled: true, ..*band });
        }
    }
    rack
}

fn label(kind: &str) -> &'static str {
    match kind {
        GAIN_STAGE => "linear",
        "lowPass" => "bq_lowpass",
        "highPass" => "bq_highpass",
        "lowShelving" => "bq_lowshelf",
        "highShelving" => "bq_highshelf",
        "notchFilter" => "bq_notch",
        "allPass" => "bq_allpass",
        "bandPassPeak0dB" | "bandPassPeakQ" => "bq_bandpass",
        _ => "bq_peaking",
    }
}

/// The filter type written with a label, as far as it can be told.
pub(crate) fn kind_of(label: &str) -> &'static str {
    match label {
        "bq_lowpass" => "lowPass",
        "bq_highpass" => "highPass",
        "bq_lowshelf" => "lowShelving",
        "bq_highshelf" => "highShelving",
        "bq_notch" => "notchFilter",
        "bq_allpass" => "allPass",
        "bq_bandpass" => "bandPassPeak0dB",
        _ => "peakingEQ",
    }
}

/// The bands and macros of a chain, in the order they are connected.
pub struct Filters {
    pub slots: usize,
    list: Vec<(String, EqBand)>,
}

impl Filters {
    /// None when nothing of it would be heard.
    pub fn new(bands: &[EqBand], macros: [f64; 3], boost: f64, needed: bool) -> Option<Self> {
        let active = active(bands);
        if active.is_empty() && silent(boost) && macros.iter().all(|m| silent(*m)) && !needed {
            return None;
        }
        let rack = band_rack(&active);
        let slots = rack.len();
        let mut list: Vec<_> =
            rack.into_iter().enumerate().map(|(i, b)| (format!("bq{i}"), b)).collect();
        for ((name, freq, q), gain) in
            [("basses", 80.0, 0.5), ("voix", 2000.0, 0.6), ("aigus", 9000.0, 0.8)].into_iter().zip(macros)
        {
            let band = EqBand { freq, gain, q, kind: "peakingEQ".into(), enabled: true };
            list.push((format!("macro_{name}"), band));
        }
        Some(Filters { slots, list })
    }

    /// Adds the filters and the boost after them, once per name suffix.
    pub fn add_to(&self, graph: &mut Graph, boost: f64, suffixes: &[&str]) {
        for (name, band) in &self.list {
            for s in suffixes {
                filter_node(graph, &format!("{name}{s}"), band);
            }
        }
        for pair in self.list.windows(2) {
            for s in suffixes {
                graph.link(format!("{}{s}:Out", pair[0].0), format!("{}{s}:In", pair[1].0));
            }
        }
        for s in suffixes {
            graph.node2(
                format!("type = builtin  name = boost{s}  label = bq_highshelf"),
                format!("Freq = 10.0  Q = 0.7071  Gain = {}", pyfmt::float(boost)),
            );
        }
        if let Some((last, _)) = self.list.last() {
            for s in suffixes {
                graph.link(format!("{last}{s}:Out"), format!("boost{s}:In"));
            }
        }
    }
}

fn active(bands: &[EqBand]) -> Vec<EqBand> {
    bands.iter().filter(|b| b.enabled && b.kind != "byPass").cloned().collect()
}

fn filter_node(graph: &mut Graph, name: &str, band: &EqBand) {
    let limit = |v: f64, lo, hi, default| {
        pyfmt::float(if v.is_finite() { clamp(v, lo, hi) } else { default })
    };
    let label = label(&band.kind);
    let controls = if label == "linear" {
        format!("Mult = {}  Add = 0.0", limit(band.q, 0.1, 10.0, 1.0))
    } else {
        format!(
            "Freq = {}  Q = {}  Gain = {}",
            if is_parked(band) { pyfmt::float(band.freq) } else { limit(band.freq, 20.0, 20000.0, 1000.0) },
            limit(band.q, 0.1, 10.0, 0.7071),
            limit(band.gain, -12.0, 12.0, 0.0)
        )
    };
    graph.node2(format!("type = builtin  name = {name}  label = {label}"), controls);
}

/// The largest positive gain, taken off the boost so that nothing clips.
fn headroom_db(active: &[EqBand], macros: [f64; 3]) -> f64 {
    let gains = active.iter().map(|b| b.gain).chain(macros);
    round(gains.filter(|g| g.is_finite()).fold(0.0, |m, g| if g > m { g } else { m }), 2)
}

/// The Smart Volume compressor's controls, None when it is off.
fn smart_volume_controls(settings: &Value) -> Option<String> {
    if !smart_volume_on(settings) {
        return None;
    }
    // Threshold, ratio, make-up, attack, release, knee.
    let (threshold, ratio, makeup, attack, release, knee) = match settings.get("loudness").as_str() {
        Some("quiet") => ("-27.0", 6.0, 4.0, "5.0", "200.0", "8.0"),
        Some("loud") => ("-9.0", 3.0, 12.0, "15.0", "300.0", "4.0"),
        _ => ("-18.0", 4.0, 8.0, "10.0", "200.0", "6.0"),
    };
    let level = pyfmt::float_of(settings.get("level")).unwrap_or(50.0);
    let t = clamp(level, 0.0, 100.0) / 100.0;
    Some(format!(
        "\"RMS/peak\" = 0  \"Attack time (ms)\" = {attack}  \"Release time (ms)\" = {release}  \
         \"Threshold level (dB)\" = {threshold}  \"Ratio (1:n)\" = {}  \"Knee radius (dB)\" = {knee}  \
         \"Makeup gain (dB)\" = {}",
        fixed(1.0 + (ratio - 1.0) * t, 1),
        fixed(makeup * t, 1)
    ))
}

/// The channels of a node: how many, and `audio.position`.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Layout {
    pub channels: u32,
    pub position: String,
}

impl Layout {
    pub fn new(channels: u32, position: &str) -> Self {
        Layout { channels, position: position.into() }
    }
    pub fn of(channel: &str) -> Self {
        if channel == "chat" { Self::new(2, "FL FR") } else { Self::new(8, POS_71) }
    }
}

/// Where a channel's EQ plays to.
pub(crate) struct Output<'a> {
    pub channel: &'a str,
    /// "" when not known.
    pub target: &'a str,
    pub layout: Layout,
    /// ASM links it, not the session manager.
    pub owns_link: bool,
}

/// Output may pause; the others would lose their sound (#223).
fn idle_line(channel: &str) -> &'static str {
    if channel == "output" { "" } else { "        node.pause-on-idle  = false\n" }
}

impl Env {
    /// The sink of the external output (None when there is no suitable one)
    /// and its layout. `wanted` None or "" is the configured device.
    pub fn resolve_external_output(&self, wanted: Option<&str>) -> (Option<String>, u32, String) {
        let wanted = wanted.filter(|w| !w.is_empty()).unwrap_or(&self.external_output);
        let Some((sink, channels)) = self.host.external_sink(wanted) else {
            return (None, 2, "FL FR".into());
        };
        let position = match channels {
            4 => "FL FR RL RR",
            6 => "FL FR FC LFE RL RR",
            8 => POS_71,
            _ => "FL FR",
        };
        (Some(sink), channels, position.into())
    }

    /// Remembers which external output setting the Output file was made for.
    pub fn sync_output_setting_snapshot(&self) {
        let path = self.cfg(".sonar_output_setting_snapshot");
        if let Err(e) = files::write_conf(&path, &self.external_output) {
            log::warn!("Could not record external-output setting snapshot: {e}");
        }
    }

    /// "" when there is none.
    pub fn read_output_setting_snapshot(&self) -> String {
        let text = files::read_text(&self.cfg(".sonar_output_setting_snapshot"));
        pyfmt::strip(&text.unwrap_or_default()).into()
    }

    /// The channels whose links PipeWire kept refusing (#203), sorted.
    pub(crate) fn link_permission_fallback_channels(&self) -> Vec<String> {
        let saved = files::read_json(&self.cfg("link_permission_fallback.json"));
        let list = saved.as_ref().and_then(Value::as_list).unwrap_or_default();
        let mut out: Vec<_> = list.iter().filter_map(Value::as_str).map(String::from).collect();
        out.sort();
        out.dedup();
        out
    }

    /// Makes `channel`'s EQ a sink the user can pick from now on; true when
    /// it was not one yet.
    pub fn mark_link_permission_fallback(&self, channel: &str) -> bool {
        let mut channels = self.link_permission_fallback_channels();
        if channels.iter().any(|c| c == channel) {
            return false;
        }
        channels.push(channel.into());
        channels.sort();
        let path = self.cfg("link_permission_fallback.json");
        if let Err(e) = files::write_conf(&path, &Value::from(channels).dumps_indent2()) {
            log::warn!("could not record the link-permission fallback: {e}");
            return false;
        }
        log::warn!("{channel}: needs a pickable Audio/Sink after repeated link-permission refusals");
        true
    }

    /// The capture and playback properties, and the end of the file.
    fn eq_props(&self, out: &Output, idle: &str) -> String {
        let channel = out.channel;
        let internal =
            channel != "output" && !self.link_permission_fallback_channels().iter().any(|c| c == channel);
        let class = if internal { "Audio/Sink/Internal" } else { "Audio/Sink" };
        let priority = if channel == "output" { 1 } else { 1000 };
        let Layout { channels, position } = &out.layout;
        let mut playback = String::new();
        if !out.target.is_empty() {
            playback += &parse::target_lines(out.target);
        }
        if out.owns_link {
            playback += "        node.autoconnect     = false\n        state.restore-target = false\n";
        }
        format!(
            "      capture.props = {{\n\
             \x20       node.name         = \"effect_input.sonar-{channel}-eq\"\n\
             \x20       media.class       = {class}\n\
             \x20       priority.session  = {priority}\n\
             \x20       audio.channels = {channels}\n\
             \x20       audio.position = [ {position} ]\n      }}\n\
             \x20     playback.props = {{\n\
             \x20       node.name           = \"effect_output.sonar-{channel}-eq\"\n\
             {playback}\
             \x20       node.dont-fallback  = true\n\
             \x20       node.linger         = true\n\
             {idle}\
             \x20       audio.channels      = {channels}\n\
             \x20       audio.position      = [ {position} ]\n      }}\n    }}\n  }}\n]\n"
        )
    }

    fn eq_description(&self, channel: &str) -> String {
        match channel {
            "output" if self.device_name.is_empty() => "Arctis Output".into(),
            "output" => format!("{} Output", self.device_name),
            _ => format!("Sonar {} EQ", capitalize(channel)),
        }
    }

    /// The file of a channel whose EQ changes nothing.
    pub(crate) fn bypass_conf(&self, out: &Output) -> String {
        let mut graph = Graph::new();
        let mut ports = "";
        if out.layout.channels == 2 {
            graph.node("{ type = builtin  name = copy_L  label = copy }");
            graph.node("{ type = builtin  name = copy_R  label = copy }");
            ports = "        inputs  = [ \"copy_L:In\"  \"copy_R:In\" ]\n        \
                     outputs = [ \"copy_L:Out\" \"copy_R:Out\" ]\n";
        } else {
            graph.node("{ type = builtin  name = copy  label = copy }");
        }
        format!(
            "# Auto-generated by Arctis Sound Manager — passthrough (all gains = 0)\n{}\
             context.modules = [\n{MODULE}      node.description = \"{}\"\n{}{ports}      }}\n{}",
            version_line(),
            self.eq_description(out.channel),
            graph.section(),
            self.eq_props(out, idle_line(out.channel))
        )
    }

    /// Whether the saved EQ of `channel` leaves the sound as it is.
    pub(crate) fn eq_state_is_neutral(&self, channel: &str) -> bool {
        self.load_eq_state(channel).is_some_and(|s| {
            !smart_volume_on(&s.smart_volume)
                && [s.basses_db, s.voix_db, s.aigus_db, s.boost_db].into_iter().all(silent)
                && active(&s.bands).iter().all(is_neutral)
        })
    }

    /// Builds and writes the EQ of "game", "chat", "media", "aux" or
    /// "output"; returns the text. Bands at 0 dB keep the filters the file
    /// has: dragging one through 0 must not restart the chain.
    pub fn generate_sonar_eq_conf(&self, channel: &str, p: &EqParams) -> io::Result<String> {
        let path = p.output_path.clone().unwrap_or_else(|| self.eq_conf_path(channel));
        let flat = files::read_text(&path).is_ok_and(|t| parse::is_flat_bypass(&t));
        self.write_eq_conf(channel, p, flat)
    }

    /// `collapse`: bands at 0 dB need no filters.
    pub(crate) fn write_eq_conf(&self, channel: &str, p: &EqParams, collapse: bool) -> io::Result<String> {
        if !matches!(channel, "game" | "chat" | "media" | "aux" | "output") {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                format!("channel must be 'game', 'chat', 'media', 'aux' or 'output', got {channel:?}"),
            ));
        }
        let path = p.output_path.clone().unwrap_or_else(|| self.eq_conf_path(channel));
        let wanted = p.target.as_deref().filter(|t| !t.is_empty());
        let mut layout = Layout::of(channel);
        let target = match channel {
            "chat" => wanted
                .or(Some(&self.physical_out_chat).filter(|t| !t.is_empty()).map(String::as_str))
                .map(String::from)
                .or_else(|| parse::written_target(&path)),
            "output" => {
                let (sink, channels, position) = self.resolve_external_output(wanted);
                layout = Layout { channels, position };
                if sink.is_some() {
                    self.sync_output_setting_snapshot();
                    sink
                } else if wanted.is_some() || !self.external_output.is_empty() {
                    // Absent for now: the file keeps naming it.
                    let kept = parse::written_target(&path);
                    if let Some(t) = &kept {
                        log::info!("Output channel's configured sink is absent — keeping it ({t})");
                        layout = parse::written_layout(&path).unwrap_or(layout);
                    }
                    kept
                } else {
                    None
                }
            }
            _ => Some(wanted.unwrap_or(SURROUND).into()),
        }
        .unwrap_or_default();

        let boost = clamp(p.boost_db, -12.0, 12.0);
        let macros = [p.basses_db, p.voix_db, p.aigus_db];
        let owns_link = self.owns_link(channel) || channel == "output";
        let out = Output { channel, target: &target, layout, owns_link };
        let smart = smart_volume_on(&p.smart_volume);
        let shaping = active(&p.bands).iter().any(|b| !(collapse && is_neutral(b)));
        let filters = if shaping || smart || !macros.into_iter().chain([boost]).all(silent) {
            Filters::new(&p.bands, macros, boost, smart)
        } else {
            None
        };
        let text = match filters {
            None => self.bypass_conf(&out),
            Some(f) => {
                let gain = boost - headroom_db(&active(&p.bands), macros);
                self.active_conf(&out, &f, gain, &p.smart_volume)
            }
        };
        files::write_conf(&path, &text)?;
        if p.output_path.is_none() {
            self.save_eq_state(channel, &EqParams { boost_db: boost, ..p.clone() });
        }
        Ok(text)
    }

    fn active_conf(&self, out: &Output, filters: &Filters, boost: f64, smart_volume: &Value) -> String {
        let channel = out.channel;
        // A mono graph is repeated by PipeWire for every channel. Chat is
        // written out for its two.
        let stereo = out.layout.channels == 2 && channel != "output";
        let suffixes: &[&str] = if stereo { &["_L", "_R"] } else { &[""] };
        let mut graph = Graph::new();
        filters.add_to(&mut graph, boost, suffixes);

        let mut last = ("boost", "Out");
        if let Some(controls) = smart_volume_controls(smart_volume) {
            if let Some(plugin) = self.host.ladspa("sc4m_1916.so") {
                last = (if stereo { "comp" } else { "compressor" }, "Output");
                for s in suffixes {
                    let name = last.0;
                    graph.node2(
                        format!("type = ladspa  name = {name}{s}  plugin = {plugin}  label = sc4m"), &controls,
                    );
                }
                for s in suffixes {
                    graph.link(format!("boost{s}:Out"), format!("{}{s}:Input", last.0));
                }
            } else {
                log::warn!("LADSPA plugin sc4m_1916 not found — skipping Smart Volume compressor");
            }
        }
        let ports = if stereo {
            let (node, port) = last;
            format!(
                "        inputs  = [ \"bq0_L:In\"  \"bq0_R:In\" ]\n        \
                 outputs = [ \"{node}_L:{port}\"  \"{node}_R:{port}\" ]\n"
            )
        } else {
            String::new()
        };
        format!(
            "{HEADER}{}\
             # Channel: {channel}  |  Band slots: {}  |  Macros: 3\n\
             context.modules = [\n{MODULE}      node.description = \"{}\"\n{}{ports}      }}\n{}",
            version_line(),
            filters.slots,
            self.eq_description(channel),
            graph.section(),
            self.eq_props(out, idle_line(channel))
        )
    }
}
