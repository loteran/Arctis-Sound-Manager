//! The PulseAudio side, through `pactl --format=json`.

use crate::{Result, Tools};
use asm_base::{Dict, RunError, Value, pyfmt};

const PACTL_TIMEOUT: f64 = 10.0;

/// A sink or a source.
#[derive(Clone, Debug, Default, PartialEq)]
pub struct Sink {
    pub index: i64,
    pub name: String,
    pub description: String,
    /// All values are strings.
    pub props: Dict,
    pub channel_count: usize,
    /// 1.0 = 100 %, one per channel.
    pub volume: Vec<f64>,
    /// The channels' names, in the order of `volume`.
    pub channels: Vec<String>,
    /// The card's index, where pactl says it (not on PipeWire).
    pub card: Option<i64>,
}

#[derive(Clone, Debug, Default, PartialEq)]
pub struct SinkInput {
    pub index: i64,
    pub sink: Option<i64>,
    /// Paused.
    pub corked: bool,
    pub props: Dict,
    pub volume: Vec<f64>,
}

#[derive(Clone, Debug, Default, PartialEq)]
pub struct SourceOutput {
    pub index: i64,
    pub source: Option<i64>,
    pub props: Dict,
}

#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct CardProfile {
    pub name: String,
    pub available: bool,
}

#[derive(Clone, Debug, Default, PartialEq)]
pub struct Card {
    pub index: i64,
    pub name: String,
    pub props: Dict,
    pub profiles: Vec<CardProfile>,
    pub active_profile: String,
}

#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct ServerInfo {
    pub default_sink_name: Option<String>,
    pub default_source_name: Option<String>,
}

macro_rules! prop_getter {
    ($($t:ty),*) => {$(impl $t {
        /// The property `key`, "" without one.
        pub fn prop(&self, key: &str) -> &str {
            self.props.get(key).and_then(Value::as_str).unwrap_or("")
        }
    })*};
}
prop_getter!(Sink, SinkInput, SourceOutput, Card);

/// The mean of the channel volumes.
pub fn volume_flat(v: &[f64]) -> f64 {
    if v.is_empty() { 0.0 } else { v.iter().sum::<f64>() / v.len() as f64 }
}

fn objects<T>(json: &str, make: impl Fn(&Value) -> T) -> Result<Vec<T>> {
    match Value::loads(json) {
        Ok(Value::List(l)) => Ok(l.iter().map(make).collect()),
        Ok(Value::Null) => Ok(Vec::new()),
        Ok(_) => Err(RunError::Other("pactl: not a list".into())),
        Err(e) => Err(RunError::Other(format!("pactl: {e}"))),
    }
}

fn index(o: &Value) -> i64 {
    o.get("index").as_i64().unwrap_or_default()
}
fn string(o: &Value, key: &str) -> String {
    o.get(key).as_str().unwrap_or_default().to_string()
}
fn props(o: &Value) -> Dict {
    let d = o.get("properties").as_dict();
    d.into_iter()
        .flatten()
        .filter(|(_, v)| !v.is_null())
        .map(|(k, v)| (k.clone(), pyfmt::str(v).into()))
        .collect()
}
fn volumes(o: &Value) -> impl Iterator<Item = (&String, f64)> {
    let d = o.get("volume").as_dict();
    d.into_iter().flatten().map(|(k, v)| (k, v.get("value").as_f64().unwrap_or(0.0) / 65536.0))
}

/// `pactl --format=json list sinks` (or `sources`).
pub fn parse_sinks(json: &str) -> Result<Vec<Sink>> {
    objects(json, |o| {
        let map = o.get("channel_map").as_str().unwrap_or("");
        let (channels, volume) = volumes(o).map(|(k, v)| (k.clone(), v)).unzip();
        Sink {
            index: index(o),
            name: string(o, "name"),
            description: string(o, "description"),
            props: props(o),
            channel_count: if map.is_empty() { 0 } else { map.split(',').count() },
            volume,
            channels,
            card: o.get("card").as_i64().filter(|c| *c >= 0),
        }
    })
}

pub fn parse_sink_inputs(json: &str) -> Result<Vec<SinkInput>> {
    objects(json, |o| SinkInput {
        index: index(o),
        sink: o.get("sink").as_i64(),
        corked: o.get("corked").truthy(),
        props: props(o),
        volume: volumes(o).map(|(_, v)| v).collect(),
    })
}

fn parse_source_outputs(json: &str) -> Result<Vec<SourceOutput>> {
    objects(json, |o| SourceOutput { index: index(o), source: o.get("source").as_i64(), props: props(o) })
}

fn parse_cards(json: &str) -> Result<Vec<Card>> {
    objects(json, |o| Card {
        index: index(o),
        name: string(o, "name"),
        props: props(o),
        profiles: o
            .get("profiles")
            .as_dict()
            .into_iter()
            .flatten()
            .map(|(k, v)| CardProfile {
                name: k.clone(),
                available: v.get("available").as_bool().unwrap_or(false),
            })
            .collect(),
        active_profile: string(o, "active_profile"),
    })
}

/// The card a sink belongs to.
pub fn card_of<'a>(s: &Sink, cards: &'a [Card]) -> Option<&'a Card> {
    if let Some(i) = s.card {
        return cards.iter().find(|c| c.index == i);
    }
    let dev = s.prop("device.id");
    cards.iter().find(|c| !dev.is_empty() && c.prop("object.id") == dev)
}

/// Raw per-channel volumes, capped like the desktop's sliders (+11 dB).
fn raw_volume(v: f64) -> String {
    (pyfmt::round_even(v * 65536.0) as i64).min(99957).to_string()
}

impl Tools {
    fn pactl(&self, args: &[&str]) -> Result<String> {
        let argv = [&["pactl"], args].concat();
        let r = self.run(PACTL_TIMEOUT, &argv)?;
        if !r.ok() {
            let err = r.err();
            return Err(RunError::Other(format!(
                "pactl {}: exit {}: {}", args.join(" "), r.code, pyfmt::strip(&err)
            )));
        }
        Ok(r.out())
    }

    fn pactl_do(&self, args: &[&str]) -> Result<()> {
        self.pactl(args).map(drop)
    }

    pub fn pulse_sinks(&self) -> Result<Vec<Sink>> {
        parse_sinks(&self.pactl(&["--format=json", "list", "sinks"])?)
    }

    pub fn pulse_sources(&self) -> Result<Vec<Sink>> {
        parse_sinks(&self.pactl(&["--format=json", "list", "sources"])?)
    }

    pub fn pulse_sink_inputs(&self) -> Result<Vec<SinkInput>> {
        parse_sink_inputs(&self.pactl(&["--format=json", "list", "sink-inputs"])?)
    }

    pub fn pulse_source_outputs(&self) -> Result<Vec<SourceOutput>> {
        parse_source_outputs(&self.pactl(&["--format=json", "list", "source-outputs"])?)
    }

    pub fn pulse_cards(&self) -> Result<Vec<Card>> {
        parse_cards(&self.pactl(&["--format=json", "list", "cards"])?)
    }

    pub fn pulse_server_info(&self) -> Result<ServerInfo> {
        let v = Value::loads(&self.pactl(&["--format=json", "info"])?)
            .map_err(|e| RunError::Other(format!("pactl: {e}")))?;
        let name = |k: &str| v.get(k).as_str().map(str::to_string);
        Ok(ServerInfo {
            default_sink_name: name("default_sink_name"),
            default_source_name: name("default_source_name"),
        })
    }

    pub fn move_sink_input(&self, index: i64, sink: i64) -> Result<()> {
        self.pactl_do(&["move-sink-input", &index.to_string(), &sink.to_string()])
    }

    pub fn move_source_output(&self, index: i64, source: i64) -> Result<()> {
        self.pactl_do(&["move-source-output", &index.to_string(), &source.to_string()])
    }

    pub fn set_default_sink(&self, name: &str) -> Result<()> {
        self.pactl_do(&["set-default-sink", name])
    }

    pub fn set_default_source(&self, name: &str) -> Result<()> {
        self.pactl_do(&["set-default-source", name])
    }

    pub fn set_card_profile(&self, card: i64, profile: &str) -> Result<()> {
        self.pactl_do(&["set-card-profile", &card.to_string(), profile])
    }

    fn set_volumes(&self, what: &str, index: i64, volumes: &[f64]) -> Result<()> {
        let index = index.to_string();
        let raw: Vec<String> = volumes.iter().map(|v| raw_volume(*v)).collect();
        let mut args = vec![what, &index];
        args.extend(raw.iter().map(String::as_str));
        self.pactl_do(&args)
    }

    /// The same volume on every channel of a stream.
    pub fn set_sink_input_volume_all(&self, si: &SinkInput, v: f64) -> Result<()> {
        self.set_volumes("set-sink-input-volume", si.index, &vec![v; si.volume.len()])
    }

    /// One volume per channel of a sink.
    pub fn set_sink_volumes(&self, s: &Sink, volumes: &[f64]) -> Result<()> {
        self.set_volumes("set-sink-volume", s.index, volumes)
    }
}
