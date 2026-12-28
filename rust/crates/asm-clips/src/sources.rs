//! Which audio to record: the Sonar channels, other sinks something plays
//! on, and the microphone.

use crate::detect::{index, label, list};
use crate::feedback::STREAM;
use crate::general_get;
use asm_base::{Dict, pyfmt};
use asm_pw::{Sink, Tools};
use std::collections::{HashMap, HashSet};

const CLIENT_NAME: &str = "Arctis Sound Manager";
const APP_ID: &str = "com.github.loteran.arctis-sound-manager.clip";
const PROCESSED_MIC: &str = "effect_output.sonar-micro-eq";

/// Track name and sink of each Sonar channel recorded.
const SONAR_CHANNELS: [(&str, &str); 3] =
    [("game", "Arctis_Game"), ("chat", "Arctis_Chat"), ("media", "Arctis_Media")];

/// One audio track of a capture.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct AudioTrack {
    pub name: String,
    /// The PulseAudio source it records.
    pub source: String,
}

impl AudioTrack {
    fn new(name: impl Into<String>, source: impl Into<String>) -> Self {
        AudioTrack { name: name.into(), source: source.into() }
    }

    pub(crate) fn is_sonar(&self) -> bool {
        let sink = self.source.strip_suffix(".monitor");
        sink.is_some_and(|s| SONAR_CHANNELS.iter().any(|(_, c)| *c == s))
    }

    /// Branch `i` of the pipeline: pulsesrc → opus → appsink. The source to
    /// record is set on the element, as its name may hold anything.
    pub(crate) fn branch(i: usize) -> String {
        format!(
            "pulsesrc name=source_{i} provide-clock=false client-name=\"{CLIENT_NAME}\" \
             ! audioconvert ! audioresample ! audio/x-raw,rate=48000,channels=2 \
             ! opusenc bitrate=128000 \
             ! appsink name=audio_{i} emit-signals=true sync=false max-buffers=0 drop=false"
        )
    }
}

/// The pulsesrc stream-properties for a track: an identity of its own, so
/// that no saved routing or volume applies to it.
#[cfg(target_os = "linux")]
pub fn capture_stream_properties(track: &str) -> gstreamer::Structure {
    gstreamer::Structure::builder("props")
        .field("application.id", format!("{APP_ID}.{track}"))
        .field("node.name", format!("asm-clip-{track}"))
        .field("state.restore-target", "false")
        .build()
}

/// An application name as a track name.
pub fn track_label(app: &str) -> String {
    let app = pyfmt::strip(app.strip_suffix(".exe").unwrap_or(app)).to_lowercase();
    let parts: Vec<&str> =
        app.split(|c: char| !c.is_alphanumeric()).filter(|p| !p.is_empty()).collect();
    if parts.is_empty() { "app".into() } else { parts.join("_") }
}

/// Drops repeated sources and makes the names distinct.
pub fn unique_tracks(tracks: Vec<AudioTrack>) -> Vec<AudioTrack> {
    let (mut sources, mut names) = (HashSet::new(), HashSet::new());
    let mut out = Vec::new();
    for mut t in tracks {
        if !sources.insert(t.source.clone()) {
            continue;
        }
        let base = t.name.clone();
        let mut n = 2;
        while !names.insert(t.name.clone()) {
            t.name = format!("{base}_{n}");
            n += 1;
        }
        out.push(t);
    }
    out
}

/// google_chrome → Google Chrome (`str.title`).
pub fn track_title(track: &str) -> String {
    let mut inside = false;
    track
        .chars()
        .flat_map(|c| {
            let c = if c == '_' { ' ' } else { c };
            let first = !std::mem::replace(&mut inside, c.is_uppercase() || c.is_lowercase());
            let mapped: Vec<char> =
                if first { c.to_uppercase().collect() } else { c.to_lowercase().collect() };
            mapped
        })
        .collect()
}

/// Chooses what to record. Without any Sonar channel or other sink in use
/// it is the default output, so a clip is never without sound.
pub fn resolve_audio_sources(tools: &Tools) -> Vec<AudioTrack> {
    let default = || AudioTrack::new("game", "@DEFAULT_MONITOR@");
    let (sinks, inputs) = match (tools.pulse_sinks(), list(&*tools.runner, "sink-inputs")) {
        (Ok(s), Some(i)) => (s, i),
        (s, _) => {
            let why = s.err().map_or("no stream list".to_string(), |e| e.to_string());
            log::warn!("could not resolve audio sources: {why}");
            return vec![default()];
        }
    };
    let mut tracks: Vec<AudioTrack> = SONAR_CHANNELS
        .iter()
        .filter(|(_, sink)| sinks.iter().any(|s| s.name == *sink))
        .map(|(name, sink)| AudioTrack::new(*name, format!("{sink}.monitor")))
        .collect();

    // The other sinks something plays on, in the order the streams list them.
    let mut in_use: Vec<(&Sink, Vec<String>)> = Vec::new();
    for s in &inputs {
        let empty = Dict::new();
        let name = label(s.get("properties").as_dict().unwrap_or(&empty)).to_string();
        let sink = index(s.get("sink")).and_then(|i| sinks.iter().find(|s| s.index == i));
        let Some(sink) = sink.filter(|_| !name.is_empty() && name != STREAM) else { continue };
        match in_use.iter_mut().find(|(s, _)| s.index == sink.index) {
            Some((_, names)) => names.push(name),
            None => in_use.push((sink, vec![name])),
        }
    }
    let held_free = tools.passthrough_sink_name(&sinks).unwrap_or_default();
    for (sink, names) in in_use {
        let sonar = SONAR_CHANNELS.iter().any(|(_, s)| *s == sink.name);
        if !sonar && sink.name != held_free {
            let first = names.iter().min().map_or("", String::as_str);
            tracks.push(AudioTrack::new(track_label(first), format!("{}.monitor", sink.name)));
        }
    }
    if tracks.is_empty() {
        tracks.push(default());
    }
    tracks.extend(microphone(tools).map(|mic| AudioTrack::new("mic", mic)));
    unique_tracks(tracks)
}

/// The microphone to record: ASM's processed one, the one chosen in the
/// settings, the default one, or any wired one.
fn microphone(tools: &Tools) -> Option<String> {
    let all = tools
        .pulse_sources()
        .inspect_err(|e| log::warn!("could not list the microphones: {e}"))
        .ok()?;
    if all.iter().any(|s| s.name == PROCESSED_MIC) {
        return Some(PROCESSED_MIC.into());
    }
    let mics: Vec<&Sink> = all
        .iter()
        .filter(|s| {
            !s.name.ends_with(".monitor")
                && s.prop("device.class") != "monitor"
                && !s.name.starts_with("effect_")
        })
        .collect();
    let setting = general_get("micro_input_source");
    let chosen = setting.as_str().filter(|c| !matches!(*c, "" | "__auto__" | "__manual__"));
    if let Some(m) = chosen.and_then(|c| mics.iter().find(|m| m.name == c || m.prop("node.name") == c)) {
        return Some(m.name.clone());
    }
    let bluetooth = |s: &Sink| {
        s.name.starts_with("bluez_")
            || s.prop("device.api") == "bluez5"
            || s.prop("device.bus") == "bluetooth"
    };
    let wired: Vec<&Sink> = mics.iter().copied().filter(|m| !bluetooth(m)).collect();
    if wired.is_empty() && !mics.is_empty() {
        log::info!(
            "only Bluetooth microphones available — leaving the mic track out rather than forcing the headset off A2DP"
        );
    }
    let default = tools.pulse_server_info().ok().and_then(|i| i.default_source_name);
    let default = wired.iter().find(|m| Some(&m.name) == default.as_ref());
    default.or(wired.first()).map(|m| m.name.clone())
}

/// The node index of every source, None when they could not be listed.
pub(crate) fn source_ids(tools: &Tools) -> Option<HashMap<String, i64>> {
    let sources = tools.pulse_sources().ok()?;
    Some(sources.into_iter().map(|s| (s.name, s.index)).collect())
}

/// Whether any Sonar channel exists right now.
pub(crate) fn sonar_sinks_present(tools: &Tools) -> bool {
    let sinks = tools.pulse_sinks().unwrap_or_default();
    sinks.iter().any(|s| SONAR_CHANNELS.iter().any(|(_, c)| *c == s.name))
}

/// The ffmpeg remux that names the audio tracks of a saved clip and makes
/// the busiest one the default, with the file it writes. `audio` holds the
/// tracks in file order with the bytes each takes.
pub(crate) fn finish_command(
    ffmpeg: &str, path: &str, audio: &[(String, usize)],
) -> Option<(Vec<String>, String)> {
    if audio.is_empty() {
        return None;
    }
    let mut cmd: Vec<String> =
        [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", path, "-map", "0", "-c", "copy"]
            .map(String::from)
            .into();
    for (i, (track, _)) in audio.iter().enumerate() {
        cmd.push(format!("-metadata:s:a:{i}"));
        cmd.push(format!("title={}", track_title(track)));
    }
    if audio.len() > 1 {
        let d = format!("-disposition:a:{}", loudest(audio));
        cmd.extend(["-disposition:a".into(), "0".into(), d, "default".into()]);
    }
    let out = format!("{path}.tagged.mkv");
    cmd.push(out.clone());
    Some((cmd, out))
}

/// The track that took the most bytes to encode, the first of equals.
pub(crate) fn loudest(audio: &[(String, usize)]) -> usize {
    audio.iter().enumerate().rev().max_by_key(|(_, (_, size))| *size).map_or(0, |(i, _)| i)
}
