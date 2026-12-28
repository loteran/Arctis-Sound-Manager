//! The Sonar chain of the microphone: EQ, then noise reduction, noise gate,
//! noise cancellation and compressor.

use crate::eq::Filters;
use crate::text::{Graph, HEADER, MODULE, clamp, fixed, version_line};
use crate::{EqBand, Env, files, parse};
use asm_base::{Value, pyfmt};
use std::io;
use std::path::PathBuf;

#[derive(Clone, Debug, Default)]
pub struct MicroParams {
    pub bands: Vec<EqBand>,
    pub basses_db: f64,
    pub voix_db: f64,
    pub aigus_db: f64,
    pub boost_db: f64,
    /// Dicts, or Null.
    pub noise_canceling: Value,
    pub noise_reduction: Value,
    /// Where to write. None is the live file, which also saves the state.
    pub output_path: Option<PathBuf>,
}

/// The value of a switched-on stage: `default` when it has none, None when
/// the stage is off.
fn stage(settings: &Value, default: f64) -> Option<f64> {
    let value = settings.as_dict().and_then(|d| d.get("value")).and_then(pyfmt::float_of);
    settings.get("enabled").truthy().then_some(value.unwrap_or(default))
}

/// The end of the chain so far: a node and its output port.
struct Tail {
    graph: Graph,
    node: &'static str,
    port: &'static str,
}

impl Tail {
    fn builtin(&mut self, name: &'static str, label: &str, freq: &str, gain: &str) {
        self.graph.node2(
            format!("type = builtin  name = {name}  label = {label}"),
            format!("Freq = {freq}  Q = 0.7071  Gain = {gain}"),
        );
        self.connect(name, "In", "Out");
    }
    fn connect(&mut self, name: &'static str, input: &str, output: &'static str) {
        self.graph.link(format!("{}:{}", self.node, self.port), format!("{name}:{input}"));
        (self.node, self.port) = (name, output);
    }
}

impl Env {
    fn plugin(&self, name: &str, stage: &str) -> Option<String> {
        let plugin = self.host.ladspa(&format!("{name}.so"));
        if plugin.is_none() {
            log::warn!("LADSPA plugin {name} not found — skipping {stage} node");
        }
        plugin
    }

    /// Builds and writes the microphone chain; returns the text.
    pub fn generate_sonar_micro_conf(&self, p: &MicroParams) -> io::Result<String> {
        let path = p.output_path.clone().unwrap_or_else(|| self.micro_conf_path());
        let boost = clamp(p.boost_db, -12.0, 12.0);
        let reduction = &p.noise_reduction;
        let stages = Stages {
            background: stage(reduction.get("bgReduction"), 0.0),
            impact: stage(reduction.get("impactReduction"), 0.0),
            gate: stage(reduction.get("noiseGate"), -40.0),
            compressor: stage(reduction.get("compressor"), 0.0),
            cancel_deep: p.noise_canceling.get("engine").as_str() == Some("deepfilternet"),
            cancel: p.noise_canceling.get("enabled").truthy(),
        };
        let macros = [p.basses_db, p.voix_db, p.aigus_db];
        let text = match Filters::new(&p.bands, macros, boost, stages.any()) {
            None => self.bypass_micro_conf(),
            Some(filters) => {
                let mut graph = Graph::new();
                filters.add_to(&mut graph, boost, &[""]);
                let mut tail = Tail { graph, node: "boost", port: "Out" };
                self.add_stages(&mut tail, &stages, &p.noise_canceling);
                let attached = Some(&self.physical_in).filter(|t| self.device_attached() && !t.is_empty());
                let target = attached.cloned().or_else(|| parse::written_target(&path));
                format!(
                    "{HEADER}{}# Channel: micro  |  Band slots: {}  |  Macros: 3\ncontext.modules = [\n{MODULE}\
                     \x20     node.description = \"Sonar Micro EQ\"\n{}\
                     \x20       inputs  = [ \"bq0:In\" ]\n        outputs = [ \"{}:{}\" ]\n      }}\n{}",
                    version_line(),
                    filters.slots,
                    tail.graph.section(),
                    tail.node,
                    tail.port,
                    micro_props(&target.unwrap_or_default()),
                )
            }
        };
        files::write_conf(&path, &text)?;
        if p.output_path.is_none() {
            self.save_micro_state(&MicroParams { boost_db: boost, ..p.clone() });
        }
        Ok(text)
    }

    fn add_stages(&self, tail: &mut Tail, stages: &Stages, canceling: &Value) {
        let unit = |v| clamp(v, 0.0, 1.0);
        if let Some(v) = stages.background.map(unit) {
            tail.builtin("nr_bg", "bq_highpass", &fixed(30.0 + v * 320.0, 1), "0.0");
        }
        if let Some(gain) = stages.impact.map(|v| -unit(v) * 12.0).filter(|g| g.abs() >= 0.01) {
            tail.builtin("nr_impact", "bq_highshelf", "4000.0", &fixed(gain, 1));
        }
        if let Some(v) = stages.gate
            && let Some(plugin) = self.plugin("gate_1410", "noise gate")
        {
            tail.graph.node2(
                format!("type = ladspa  name = ngate  plugin = {plugin}  label = gate"),
                format!(
                    "\"Threshold (dB)\" = {}  \"Attack (ms)\" = 5.0  \"Hold (ms)\" = 50.0  \
                     \"Decay (ms)\" = 100.0  \"Range (dB)\" = -90.0  \
                     \"Output select (-1 = key listen, 0 = gate, 1 = bypass)\" = 0",
                    fixed(clamp(v, -60.0, -10.0), 1)
                ),
            );
            tail.connect("ngate", "Input", "Output");
        }
        if stages.cancel {
            let percent = |default| {
                fixed(clamp(stage(canceling, default).unwrap_or(default) * 100.0, 0.0, 100.0), 1)
            };
            let (node, plugin, label, control, input, output) = if stages.cancel_deep {
                let plugin = self.host.deep_filter();
                if plugin.is_none() {
                    log::warn!("DeepFilterNet LADSPA plugin not found — skipping noise cancellation node");
                }
                let control = format!("\"Attenuation Limit (dB)\" = {}", percent(0.9));
                ("dfn", plugin, "deep_filter_mono", control, "Audio In", "Audio Out")
            } else {
                let plugin = self.plugin("librnnoise_ladspa", "noise cancellation");
                let control = format!("\"VAD Threshold (%)\" = {}", percent(0.5));
                ("rnnoise", plugin, "noise_suppressor_mono", control, "Input", "Output")
            };
            if let Some(plugin) = plugin {
                tail.graph.node2(
                    format!(
                        "type = ladspa  name = {node}\n                      plugin = {plugin}  label = {label}"
                    ),
                    control,
                );
                tail.connect(node, input, output);
            }
        }
        if let Some(v) = stages.compressor.map(unit)
            && let Some(plugin) = self.plugin("sc4m_1916", "micro compressor")
        {
            tail.graph.node2(
                format!("type = ladspa  name = comp  plugin = {plugin}  label = sc4m"),
                format!(
                    "\"RMS/peak\" = 0.5  \"Attack time (ms)\" = 10.0  \"Release time (ms)\" = 150.0  \
                     \"Threshold level (dB)\" = {}  \"Ratio (1:n)\" = {}  \"Knee radius (dB)\" = 6.0  \
                     \"Makeup gain (dB)\" = {}",
                    fixed(-10.0 - v * 20.0, 1),
                    fixed(2.0 + v * 6.0, 1),
                    fixed(v * 10.0, 1)
                ),
            );
            tail.connect("comp", "Input", "Output");
        }
    }

    /// The chain of a microphone that is left as it is.
    pub(crate) fn bypass_micro_conf(&self) -> String {
        let mut graph = Graph::new();
        graph.node("{ type = builtin  name = copy  label = copy }");
        format!(
            "# Auto-generated by Arctis Sound Manager — micro passthrough (all gains = 0)\n{}\
             context.modules = [\n{MODULE}      node.description = \"Sonar Micro EQ (bypass)\"\n{}\
             \x20       inputs  = [ \"copy:In\" ]\n        outputs = [ \"copy:Out\" ]\n      }}\n{}",
            version_line(),
            graph.section(),
            micro_props(&self.physical_in)
        )
    }
}

/// The switched-on stages and their values.
struct Stages {
    background: Option<f64>,
    impact: Option<f64>,
    gate: Option<f64>,
    compressor: Option<f64>,
    cancel: bool,
    cancel_deep: bool,
}

impl Stages {
    fn any(&self) -> bool {
        self.cancel
            || [self.background, self.impact, self.gate, self.compressor].iter().any(Option::is_some)
    }
}

fn micro_props(target: &str) -> String {
    format!(
        "      capture.props = {{\n\
         \x20       node.name      = \"effect_input.sonar-micro-eq\"\n\
         \x20       node.passive   = true\n\
         \x20       node.autoconnect     = false\n\
         \x20       state.restore-target = false\n\
         \x20       target.object  = \"{target}\"\n\
         \x20       audio.rate     = 48000\n\
         \x20       audio.channels = 1\n\
         \x20       audio.position = [ MONO ]\n      }}\n\
         \x20     playback.props = {{\n\
         \x20       node.name             = \"effect_output.sonar-micro-eq\"\n\
         \x20       media.class           = Audio/Source\n\
         \x20       audio.rate            = 48000\n\
         \x20       audio.channels        = 1\n\
         \x20       audio.position        = [ MONO ]\n\
         \x20       node.latency          = 1024/48000\n\
         \x20       node.lock-quantum     = true\n\
         \x20       priority.session      = 1010\n      }}\n    }}\n  }}\n]\n"
    )
}
