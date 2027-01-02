//! What belongs where.

use asm_base::{Dict, Value, pyfmt};
use asm_pw::{Card, Sink, asks_for_gamepad, is_asm_internal_stream, resolve_device_name};
use std::collections::HashSet;
use std::path::Path;

pub(crate) const GAME: &str = "Arctis_Game";
pub(crate) const CHAT: &str = "Arctis_Chat";
pub(crate) const MEDIA: &str = "Arctis_Media";
const SONAR_INPUT: &str = "effect_input.sonar";

const GAME_BINARIES: [&str; 7] =
    ["wine64-preloader", "wine-preloader", "wine", "wine64", "proton", "gamescope", "reaper"];
const BROWSERS: [&str; 16] = [
    "Firefox", "Chromium", "Google Chrome", "Brave", "Vivaldi", "Opera", "Microsoft Edge", "Zen Browser",
    "LibreWolf", "Waterfox", "Tor Browser", "Floorp", "Mullvad Browser", "Thorium", "Chrome",
    "Ungoogled Chromium",
];
const CHAT_APPS: [&str; 6] = ["WEBRTC VoiceEngine", "Discord", "TeamSpeak", "Mumble", "Element", "Signal"];
const GAME_RECORDERS: [&str; 2] = ["steam", "gpu-screen-recorder"];

/// The headset's own sink.
pub fn is_physical_arctis(name: &str) -> bool {
    name.contains("SteelSeries_Arctis") && !name.starts_with("Arctis_")
}

pub(crate) fn is_channel(name: &str) -> bool {
    [GAME, CHAT, MEDIA].contains(&name)
}

/// A sink that ends in the headset as long as no other output is chosen.
pub(crate) fn is_virtual(name: &str) -> bool {
    is_channel(name) || name == SONAR_INPUT
}

/// A name with one of those in it.
pub(crate) fn mentions_virtual(name: &str) -> bool {
    [GAME, CHAT, MEDIA, SONAR_INPUT].iter().any(|v| name.contains(v))
}

/// A sink that streams only get onto by our doing.
pub(crate) fn displaced_by_us(sink: &str) -> bool {
    mentions_virtual(sink) || sink.starts_with("effect_input.")
}

/// One of ASM's sinks, not the hardware.
pub fn is_asm_channel(name: &str) -> bool {
    !is_physical_arctis(name) && displaced_by_us(name)
}

/// The pin that a move onto `sink` means; None is not to be learned.
pub fn override_target(sink: &str) -> Option<&str> {
    Some(match sink {
        "effect_input.sonar-output-eq" | "effect_input.sonar-micro-eq" => return None,
        "effect_input.sonar-game-eq" | "effect_input.virtual-surround-7.1-hesuvi" => GAME,
        "effect_input.sonar-chat-eq" => CHAT,
        "effect_input.sonar-media-eq" | "effect_input.virtual-surround-7.1-hesuvi-media" => MEDIA,
        s => s,
    })
}

/// Whether Steam started the process as part of a game.
fn launched_by_steam(proc_root: &Path, pid: &str) -> bool {
    let env = match pyfmt::int(pid) {
        Some(n) => std::fs::read(proc_root.join(n.to_string()).join("environ")).map_err(|e| e.to_string()),
        None => Err("not a process id".into()),
    };
    match env {
        Ok(env) => env
            .split(|b| *b == 0)
            .find_map(|e| e.strip_prefix(b"SteamGameId="))
            .is_some_and(|id| !matches!(id.trim_ascii(), b"" | b"0")),
        Err(e) => {
            log::debug!("Steam launch detection: cannot read /proc/{pid}/environ: {e}");
            false
        }
    }
}

/// The channel for an application by what it is.
pub fn auto_route(app: &str, props: &Dict, proc_root: &Path) -> Option<&'static str> {
    let get = |k: &str| props.get(k).unwrap_or(&Value::Null);
    if get("application.process.binary").as_str().is_some_and(|b| GAME_BINARIES.contains(&b)) {
        return Some(GAME);
    }
    if BROWSERS.contains(&app) {
        return Some(MEDIA);
    }
    if CHAT_APPS.contains(&app) {
        return Some(CHAT);
    }
    let pid = [get("pipewire.sec.pid"), get("application.process.id")].into_iter().find(|v| v.truthy())?;
    launched_by_steam(proc_root, &pyfmt::str(pid)).then_some(GAME)
}

/// The stream asks not to be moved.
pub fn dont_reconnect(props: &Dict) -> bool {
    match props.get("node.dont-reconnect") {
        Some(Value::Str(s)) => {
            matches!(pyfmt::strip(s).to_lowercase().as_str(), "true" | "1" | "yes")
        }
        Some(v) => v.truthy(),
        None => false,
    }
}

/// The virtual sink of somebody else, or the controller, that the stream
/// itself asks for.
pub fn explicit_pin<'a>(props: &'a Dict, sinks: &'a [Sink]) -> Option<&'a str> {
    if let Some(pad) = asks_for_gamepad(props, sinks) {
        return Some(pad);
    }
    let target = ["target.object", "node.target"].iter().filter_map(|k| props.get(*k)).find(|v| v.truthy());
    let target = target?.as_str()?;
    let known = ["Arctis_", "effect_input.", "alsa_output.", "bluez_output."];
    (sinks.iter().any(|s| s.name == target)
        && !known.iter().any(|p| target.starts_with(p))
        && !is_physical_arctis(target))
    .then_some(target)
}

pub fn is_game_recorder(props: &Dict) -> bool {
    ["application.name", "application.process.binary"].iter().any(|k| {
        let name = props.get(*k).and_then(Value::as_str).unwrap_or("");
        GAME_RECORDERS.contains(&pyfmt::strip(name).to_lowercase().as_str())
    })
}

/// A pin on a filter-chain that is gone and is not ASM's.
fn is_dead_pin(target: &Value, sinks: &[Sink]) -> bool {
    target.as_str().is_some_and(|t| {
        t.starts_with("effect_input.")
            && !t.starts_with("effect_input.sonar-")
            && !t.starts_with("effect_input.virtual-surround-")
            && !sinks.iter().any(|s| s.name == t)
    })
}

/// Drops the pins that lead nowhere or are about ASM's own streams; returns
/// their keys.
pub fn prune_dead_overrides(overrides: &mut Dict, sinks: &[Sink]) -> Vec<String> {
    let mut dropped = Vec::new();
    overrides.retain(|key, target| {
        let dead = is_asm_internal_stream(key) || is_dead_pin(target, sinks);
        if dead {
            dropped.push(key.clone());
        }
        !dead
    });
    dropped
}

/// The pin of an application, also under its name alone. An entry that is
/// not a string pins nothing.
pub(crate) fn pin_of<'a>(overrides: &'a Dict, key: &str, app: &str) -> Option<&'a str> {
    overrides.get(key).or_else(|| overrides.get(app))?.as_str()
}

/// The profile a headset's card should have, when that is clear.
pub fn expected_card_profile(card: &Card) -> Option<&str> {
    let names = || card.profiles.iter().map(|p| p.name.as_str()).filter(|n| *n != "off");
    let duplex = names().filter(|n| n.starts_with("output:analog-stereo") && n.contains("+input:"));
    only(duplex).or_else(|| only(names()))
}

/// The profile that adds a microphone to the outputs of the active one, when
/// there is exactly one and the active one has none.
pub fn profile_with_input(card: &Card) -> Option<&str> {
    let outputs: Vec<&str> = card.active_profile.split('+').collect();
    if !outputs.iter().all(|p| p.starts_with("output:")) {
        return None; // has an input already, or "off", "pro-audio"
    }
    only(card.profiles.iter().filter(|p| p.available).map(|p| p.name.as_str()).filter(|name| {
        let has_input = name.split('+').any(|p| p.starts_with("input:"));
        has_input && name.split('+').filter(|p| p.starts_with("output:")).eq(outputs.iter().copied())
    }))
}

/// The item, if there is just one.
fn only<T>(mut items: impl Iterator<Item = T>) -> Option<T> {
    items.next().filter(|_| items.next().is_none())
}

/// The channels that play on a device of their own (as
/// channel_output_devices.json says) which is there.
pub fn live_channels(file: &Path, sinks: &[Sink]) -> HashSet<&'static str> {
    let prefs = std::fs::read_to_string(file).ok().and_then(|t| Value::loads(&t).ok()).unwrap_or_default();
    let candidates: Vec<(String, String)> =
        sinks.iter().map(|s| (s.name.clone(), String::new())).collect();
    let mut live = HashSet::new();
    for (channel, device) in prefs.as_dict().into_iter().flatten() {
        let sink = match channel.as_str() {
            "game" => GAME,
            "chat" => CHAT,
            "media" => MEDIA,
            _ => continue,
        };
        let there = |d: &str| !is_physical_arctis(d) && resolve_device_name(d, &candidates).is_some();
        if device.as_str().is_some_and(there) {
            live.insert(sink);
        }
    }
    live
}

#[cfg(test)]
mod tests {
    use super::*;
    use asm_base::dict;

    /// #509: the card on "Analog Stereo Output", so without a microphone.
    #[test]
    fn a_card_gets_its_microphone_back() {
        let with = |active: &str, profiles: &[&str]| {
            let profiles = profiles.iter().map(|n| asm_pw::CardProfile { name: n.to_string(), available: true });
            let card = Card { active_profile: active.into(), profiles: profiles.collect(), ..Card::default() };
            profile_with_input(&card).map(String::from)
        };
        let (out, duplex) = ("output:analog-stereo", "output:analog-stereo+input:mono-fallback");
        let all = ["off", out, duplex, "input:mono-fallback", "pro-audio"];
        assert_eq!(with(out, &all).as_deref(), Some(duplex));
        for active in [duplex, "off", "pro-audio", "input:mono-fallback", ""] {
            assert_eq!(with(active, &all), None, "{active}");
        }
        assert_eq!(with(out, &[out, duplex, "output:analog-stereo+input:iec958-stereo"]), None, "no telling which");
        let pro = "output:stereo-game+output:mono-chat";
        let pro_duplex = "output:stereo-game+output:mono-chat+input:mono-chat";
        assert_eq!(with(pro, &["output:stereo-game+input:mono-chat", pro_duplex]).as_deref(), Some(pro_duplex));
    }

    /// Without DS5Dongle's rule the controller is an alsa_output like any
    /// sound card, whose streams are ours to move.
    #[test]
    fn a_stream_for_the_controller_is_pinned() {
        let sink = |name: &str, vendor: &str| Sink {
            name: name.into(),
            props: dict! {"device.vendor.id" => vendor, "device.product.id" => "0x0ce6"},
            ..Sink::default()
        };
        let sinks = [sink("alsa_output.pad", "0x054c"), sink("alsa_output.dac", "0x1234"), sink("else", "")];
        let pin = |to: &str| explicit_pin(&dict! {"target.object" => to}, &sinks).map(String::from);
        assert_eq!(pin("alsa_output.pad").as_deref(), Some("alsa_output.pad"));
        assert_eq!((pin("alsa_output.dac"), pin("gone")), (None, None));
        assert_eq!(pin("else").as_deref(), Some("else"));
    }
}
