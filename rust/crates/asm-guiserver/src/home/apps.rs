//! The applications on the cards, and those on none.

use asm_base::{Dict, Value, dict, pyfmt};
use asm_pw::{NativeStream, OUTPUT_EQ_SINK, Sink, SinkInput, app_override_key, is_asm_internal_stream};
use std::collections::{BTreeSet, HashSet};

/// The cards of the channels, with their sinks.
pub(crate) const CARDS: [(&str, &str); 4] =
    [("game", "Arctis_Game"), ("chat", "Arctis_Chat"), ("media", "Arctis_Media"), ("aux", "Arctis_Aux")];

/// The names that engines and libraries give, not the application.
const GENERIC: [&str; 8] = [
    "WEBRTC VoiceEngine", "AudioStream", "Playback", "audio stream", "Chromium", "cras", "libcanberra",
    "speech-dispatcher",
];

fn text<'a>(props: &'a Dict, key: &str) -> &'a str {
    props.get(key).and_then(Value::as_str).unwrap_or_default()
}

fn friendly_name(props: &Dict) -> String {
    let stripped = |key| pyfmt::strip(text(props, key));
    let name = stripped("application.name");
    if !name.is_empty() && !GENERIC.contains(&name) {
        return name.into();
    }
    let binary = stripped("application.process.binary").rsplit('/').next().unwrap_or_default();
    let mut letters = binary.chars();
    if let Some(first) = letters.next() {
        return first.to_uppercase().chain(letters).collect();
    }
    let found = [name, stripped("node.name")].into_iter().find(|n| !n.is_empty());
    found.unwrap_or("Audio").into()
}

/// What its icon is looked for by: icon name, program, application id.
fn icon_hint(props: &Dict) -> Vec<&str> {
    let id = match text(props, "pipewire.access.portal.app_id") {
        "" => text(props, "application.id"),
        id => id,
    };
    [text(props, "application.icon_name"), text(props, "application.process.binary"), id].map(pyfmt::strip).into()
}

fn pid(props: &Dict) -> i64 {
    pyfmt::int(text(props, "application.process.id")).unwrap_or(0)
}

/// An application on a card.
pub(crate) fn row(name: String, stream: i64, props: &Dict) -> Dict {
    dict! {"name" => name, "si" => stream, "pid" => pid(props), "hint" => icon_hint(props)}
}

/// The microphone card's row for something that records.
pub(crate) fn recorder_row(stream: i64, props: &Dict) -> Option<Dict> {
    let meter = text(props, "stream.monitor") == "true"
        || text(props, "media.class") == "Stream/Input/Audio/Monitor";
    (!meter).then(|| row(friendly_name(props), stream, props))
}

/// The applications that play on some sinks, each once.
pub(crate) fn on_sinks(inputs: &[SinkInput], sinks: &[&Sink]) -> Vec<Dict> {
    let mut seen = HashSet::new();
    let there = inputs.iter().filter(|si| sinks.iter().any(|s| Some(s.index) == si.sink));
    let named = there.filter(|si| si.props.contains_key("application.name"));
    named
        .map(|si| (friendly_name(&si.props), si))
        .filter(|(name, _)| seen.insert(name.clone()))
        .map(|(name, si)| row(name, si.index, &si.props))
        .collect()
}

/// The cards of the streams that do not go through PulseAudio. `external` is
/// the sink of the Output card, `gamepad` that of the controller's.
pub(crate) fn native<'a>(
    streams: &'a [NativeStream], shown: &'a HashSet<&str>, external: &'a str, gamepad: Option<&'a str>,
) -> impl Iterator<Item = (&'static str, Dict)> + 'a {
    let card = move |sink: &str| match CARDS.iter().find(|(_, s)| *s == sink) {
        Some((card, _)) => Some(*card),
        None if gamepad == Some(sink) => Some("gamepad"),
        None => (sink == OUTPUT_EQ_SINK || (!external.is_empty() && sink == external)).then_some("ext"),
    };
    streams.iter().filter(|s| !shown.contains(s.app_name.as_str())).filter_map(move |s| {
        let card = card(s.sink_name.as_deref()?)?;
        let serial = s.props.get("object.serial").filter(|v| v.truthy()).and_then(pyfmt::int_of);
        let mut row = row(s.app_name.clone(), serial.unwrap_or(s.id), &s.props);
        row.insert("pid".into(), pyfmt::int(&s.pid).unwrap_or(0).into());
        Some((card, row))
    })
}

/// Whether the stream belongs to the audio system itself.
fn is_internal(app: &str, binary: &str, media: &str) -> bool {
    ["pipewire", "pw-loopback", "pw-cat", "wireplumber"].contains(&binary)
        || ["EQ output", "Virtual Surround", "Sonar", "loopback"].iter().any(|h| media.contains(h))
        || ["Arctis_", "effect_output", "effect_input"].iter().any(|k| app.contains(k))
}

/// The applications on none of the cards, except the dismissed ones. `others`:
/// the sinks of the Output and the controller's card.
pub(crate) fn unassigned(
    inputs: &[SinkInput], sinks: &[Sink], others: &[&Sink], hidden: &BTreeSet<String>,
) -> Vec<Dict> {
    let on_card = |s: &Sink| {
        CARDS.iter().any(|(_, name)| *name == s.name)
            || s.name.starts_with("effect_input.sonar-")
            || s.name.starts_with("effect_input.virtual-surround")
            || others.iter().any(|o| o.index == s.index)
    };
    let mut seen = HashSet::new();
    let entry = |si: &SinkInput| {
        let sink = sinks.iter().find(|s| Some(s.index) == si.sink);
        let binary = si.prop("application.process.binary");
        let node = si.prop("node.name");
        let app = [si.prop("application.name"), binary, node].into_iter().find(|n| !n.is_empty())?;
        if sink.is_some_and(on_card)
            || is_asm_internal_stream(node)
            || is_internal(app, binary, si.prop("media.name"))
        {
            return None;
        }
        let key = app_override_key(app, binary);
        if hidden.contains(&key) || !seen.insert(key.clone()) {
            return None;
        }
        let place = sink.map_or("?", |s| if s.description.is_empty() { &s.name } else { &s.description });
        Some(dict! {
            "key" => key, "label" => friendly_name(&si.props), "where" => place,
            "si" => si.index, "pid" => pid(&si.props), "hint" => icon_hint(&si.props),
        })
    };
    inputs.iter().filter_map(entry).collect()
}

/// What a move of the stream is remembered under.
pub(crate) fn override_key(stream: Option<&SinkInput>, app: &str) -> String {
    let Some(si) = stream else { return app.into() };
    let binary = si.prop("application.process.binary");
    let names = [si.prop("application.name"), binary, si.prop("node.name"), app];
    app_override_key(names.into_iter().find(|n| !n.is_empty()).unwrap_or_default(), binary)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::testing::parity;

    fn sink(v: &Value) -> Sink {
        let text = |k| v.get(k).as_str().unwrap_or_default().to_string();
        Sink {
            index: v.get("index").as_i64().unwrap(), name: text("name"), description: text("description"),
            ..Default::default()
        }
    }

    fn input(v: &Value) -> SinkInput {
        SinkInput {
            index: v.get("index").as_i64().unwrap(), sink: v.get("sink").as_i64(), corked: false,
            props: v.get("proplist").as_dict().unwrap().clone(), volume: vec![],
        }
    }

    #[test]
    fn python_parity() {
        let parity = parity("home");
        let list = |k| parity.get(k).as_list().unwrap();
        for c in list("friendly") {
            let [props, want] = c.as_list().unwrap() else { panic!() };
            assert_eq!(Some(friendly_name(props.as_dict().unwrap()).as_str()), want.as_str());
        }
        let sinks: Vec<_> = list("sinks").iter().map(sink).collect();
        let inputs: Vec<_> = list("inputs").iter().map(input).collect();
        let sink = |i: i64| sinks.iter().find(|s| s.index == i).unwrap();
        for (key, which) in [("(1,)", &[1][..]), ("(1, 2)", &[1, 2]), ("(3,)", &[3]), ("()", &[])] {
            let got = on_sinks(&inputs, &which.iter().map(|i| sink(*i)).collect::<Vec<_>>());
            let got: Vec<Value> =
                got.into_iter().map(|r| Value::List(r.into_iter().map(|(_, v)| v).collect())).collect();
            assert_eq!(&Value::List(got), parity.get("update_apps").get(key), "{key}");
        }
        let hidden = list("hidden").iter().map(|h| h.as_str().unwrap().to_string()).collect();
        for (key, others) in [("noext", vec![]), ("ext4", vec![sink(4)])] {
            let mut want = parity.get("unassigned").get(key).as_list().unwrap().to_vec();
            for d in want.iter_mut().filter_map(Value::as_dict_mut) {
                let si = d.shift_remove("si_index").unwrap();
                d.insert("si".into(), si);
            }
            assert_eq!(Value::from(unassigned(&inputs, &sinks, &others, &hidden)), Value::List(want), "{key}");
        }
    }

    #[test]
    fn native_streams() {
        let stream = |app: &str, sink: &str| NativeStream {
            id: 5, app_name: app.into(), pid: "42".into(), sink_name: Some(sink.into()), sink_id: None,
            props: dict! {"object.serial" => 900, "application.process.binary" => "mpv"},
        };
        let all = [
            stream("mpv", "Arctis_Media"), stream("shown", "Arctis_Media"), stream("tv", "alsa_output.tv"),
            stream("else", "alsa_output.x"), stream("eq", OUTPUT_EQ_SINK), stream("game", "pad"),
        ];
        let got: Vec<_> = native(&all, &HashSet::from(["shown"]), "alsa_output.tv", Some("pad")).collect();
        assert_eq!(got.iter().map(|(card, r)| (*card, r["name"].as_str().unwrap())).collect::<Vec<_>>(), [
            ("media", "mpv"), ("ext", "tv"), ("ext", "eq"), ("gamepad", "game")
        ]);
        assert_eq!(got[0].1, dict! {"name" => "mpv", "si" => 900, "pid" => 42, "hint" => vec!["", "mpv", ""]});
    }

    #[test]
    fn keys_of_moves() {
        let mut si = SinkInput { props: dict! {"application.process.binary" => "game.exe"}, ..Default::default() };
        assert_eq!(override_key(None, "App"), "App");
        assert_eq!(override_key(Some(&si), "App"), "game.exe");
        si.props.insert("application.name".into(), "AudioStream".into());
        assert_eq!(override_key(Some(&si), "App"), "AudioStream|game.exe");
    }
}
