//! The Devices page: which cards and status tiles a headset gets, and the
//! probe that helps to support a new one.

use crate::home::mix::percentages_to_bar;
use crate::store::dumps_indented;
use crate::{Answer, Call, Ctx};
use asm_base::{Dict, Value, dict, pyfmt};
use regex::Regex;
use std::collections::BTreeSet;
use std::path::Path;
use std::sync::{Arc, LazyLock};

// ── settings cards ──────────────────────────────────────────────────────────

const TRANSPARENCY: [&str; 3] = ["noise_level", "transparent_level", "transparent_noise_cancelling_level"];
/// The noise cancelling card has these.
const ANC_CARD: [&str; 6] = [
    "noise_cancelling", "noise_level", "transparent_level", "transparent_noise_cancelling_level",
    "anc_level", "noise_cancelling_level",
];
/// The Settings page has these.
const EVENTS: [&str; 3] = ["pm_shutdown", "auto_off_time_minutes", "wear_sense"];

/// `{settings}` (what GetSettings says) -> the cards to show.
fn cards(_: &Arc<Ctx>, a: &Value) -> Answer {
    static BUTTON: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(r"^(left|right)_(1_tap|2_tap|3_tap|med_hold|hold)$").expect("a valid regex")
    });
    let settings = a.get("settings");
    let configs = settings.get("settings_config").as_dict().filter(|c| !c.is_empty());
    let values = settings.get("device").as_dict();
    let config = |name| configs.and_then(|c| c.get(name)).filter(|c| c.as_dict().is_some());
    let transparency = TRANSPARENCY.into_iter().filter_map(config).any(|c| !c.get("hidden").truthy());

    // Section -> its settings, both in the profile's order.
    let mut groups: Vec<(Value, Vec<&String>)> = Vec::new();
    for (name, config) in configs.into_iter().flatten().filter(|(_, c)| c.as_dict().is_some()) {
        let section = if name == "volume_limiter" { "audio".into() } else { config.get("section").clone() };
        let elsewhere = section.as_str() == Some("station")
            || EVENTS.contains(&name.as_str())
            || ANC_CARD.contains(&name.as_str());
        let usable = values.is_some_and(|v| v.contains_key(name))
            && !config.get("hidden").truthy()
            && config.get("type").truthy();
        if elsewhere || !usable {
            continue;
        }
        match groups.iter_mut().find(|(s, _)| *s == section) {
            Some((_, names)) => names.push(name),
            None => groups.push((section, vec![name])),
        }
    }
    let group = |(section, names): (Value, Vec<&String>)| {
        let buttons = names.iter().all(|n| BUTTON.is_match(n));
        dict! {"section" => section, "names" => names, "button_map" => buttons}
    };
    Ok(dict! {
        "groups" => groups.into_iter().map(group).collect::<Vec<_>>(),
        "transparency_fallback" => !transparency,
        // Null leaves the card as it is.
        "anc_visible" => configs.map(|c| c.contains_key("noise_cancelling")),
    }
    .into())
}

/// GetSettings, where every config also says in which order its
/// `values_mapping` is: JavaScript puts keys that look like numbers first.
fn settings(ctx: &Arc<Ctx>, _: &Value) -> Answer {
    let text = ctx.daemon.call("Settings", "GetSettings", 5.0, &[])?;
    let text = text.as_str().unwrap_or_default();
    if text.trim().is_empty() {
        return Ok(Dict::new().into());
    }
    let Value::Dict(mut settings) = Value::loads(text).map_err(|e| e.to_string())? else {
        return Ok(Dict::new().into());
    };
    for section in ["settings_config", "dac_settings_config", "station_settings_config"] {
        let configs = settings.get_mut(section).and_then(Value::as_dict_mut);
        for config in configs.into_iter().flatten().filter_map(|(_, c)| c.as_dict_mut()) {
            if let Some(Value::Dict(mapping)) = config.get("values_mapping") {
                let order: Vec<_> = mapping.keys().cloned().collect();
                config.insert("_values_mapping_order".into(), order.into());
            }
        }
    }
    show_preferred(ctx, &mut settings);
    Ok(settings.into())
}

/// The picker marks the preferred headset by its id, which names the USB
/// port: on another port it is the unit the daemon takes for it.
fn show_preferred(ctx: &Ctx, settings: &mut Dict) {
    let Some(general) = settings.get_mut("general").and_then(Value::as_dict_mut) else { return };
    let Some(preferred) = general.get("preferred_device").and_then(Value::as_str).filter(|p| !p.is_empty()) else {
        return;
    };
    let list = ctx.daemon.json("Settings", "GetListOptions", 5.0, &["connected_arctis_devices".into()]);
    let list = list.unwrap_or_default();
    let ids: Vec<String> =
        list.as_list().unwrap_or_default().iter().filter_map(|o| Some(o.get("id").as_str()?.into())).collect();
    if !ids.iter().any(|id| id == preferred)
        && let Some(unit) = asm_general::same_model_unit(preferred, &ids)
    {
        general.insert("preferred_device".into(), unit.into());
    }
}

// ── status tiles ────────────────────────────────────────────────────────────

const WITH_BAR: [&str; 7] = [
    "headset_battery_charge", "charge_slot_battery_charge", "left_bud_battery", "right_bud_battery",
    "case_battery_charge", "case_left_battery_charge", "case_right_battery_charge",
];

fn tile_icon(key: &str) -> &'static str {
    match key {
        k if k.contains("battery") => "battery_icon.svg",
        k if k.contains("charging") => "charging_icon.svg",
        k if k.starts_with("bluetooth") => "bluetooth_icon.svg",
        k if k.starts_with("mic") => "mic_icon.svg",
        k if k.ends_with("power_status") => "power_icon.svg",
        _ => "headphone_icon.svg",
    }
}

/// At most six a row, the rows equally long.
fn tile_columns(count: usize) -> usize {
    count.div_ceil(count.div_ceil(6).max(1)).max(1)
}

/// `isinstance(v, int)`, where a bool is one.
fn integer(v: &Value) -> Option<i64> {
    v.as_i64().or(v.as_bool().map(i64::from))
}

/// The entries of every category of a GetStatus.
fn entries(status: &Value) -> impl Iterator<Item = (&String, &Value)> {
    status.as_dict().into_iter().flatten().filter_map(|(_, c)| c.as_dict()).flatten()
}

/// The page translates: the caption from `key`, the value from `type` and
/// `str`.
fn tiles_of(status: &Value) -> Dict {
    // One seen twice keeps its place and takes the later value.
    let flat: Dict = entries(status)
        .filter(|(_, v)| v.as_dict().is_some())
        .map(|(k, v)| (k.clone(), v.clone()))
        .collect();
    let value = |k| flat.get(k).and_then(|e| integer(e.get("value")));
    let mix = value("media_mix").zip(value("chat_mix"));
    let buds = flat.contains_key("left_bud_battery") || flat.contains_key("right_bud_battery");
    let shown = |k: &str| match k {
        "media_mix" | "chat_mix" => mix.is_none(),
        "headset_battery_charge" => !buds,
        _ => true,
    };
    let tile = |(k, e): (&String, &Value)| {
        let v = e.get("value");
        let bar = integer(v).filter(|_| WITH_BAR.contains(&k.as_str())).map(|n| n.clamp(0, 100));
        dict! {
            "key" => k, "type" => e.get("type").clone(), "str" => pyfmt::str(v),
            "icon" => tile_icon(k), "bar" => bar,
        }
    };
    let tiles: Vec<_> = flat.iter().filter(|(k, _)| shown(k)).map(tile).collect();
    dict! {
        "columns" => tile_columns(tiles.len()),
        "visible" => !tiles.is_empty() || mix.is_some(),
        "tiles" => tiles,
        "chatmix" => mix.map(|(media, chat)| percentages_to_bar(media, chat)),
    }
}

/// `{status}` -> `{tiles, keys}`
fn tiles(_: &Arc<Ctx>, a: &Value) -> Answer {
    let status = a.get("status");
    let mut keys: Vec<&String> = Vec::new();
    for (k, _) in entries(status) {
        if !keys.contains(&k) {
            keys.push(k);
        }
    }
    let keys = Some(keys).filter(|k| !k.is_empty());
    Ok(dict! {"tiles" => tiles_of(status), "keys" => keys}.into())
}

/// "on", "off" or "unknown".
fn power(status: &Value) -> &'static str {
    let mut found = entries(status).filter(|(k, v)| *k == "headset_power_status" && v.as_dict().is_some());
    let value = found.next().and_then(|(_, v)| v.get("value").as_str()).unwrap_or_default();
    match pyfmt::strip(value).to_lowercase().as_str() {
        "off" | "offline" => "off",
        "on" | "online" | "cable_charging" => "on",
        _ => "unknown",
    }
}

fn probe_power(_: &Arc<Ctx>, a: &Value) -> Answer {
    Ok(power(a.get("status")).into())
}

// ── probing ─────────────────────────────────────────────────────────────────

struct Holder {
    pid: u32,
    name: String,
    node: String,
}

/// The other programs with a /dev/hidraw* open, which would get the answers.
fn hidraw_holders(proc_root: &Path, own: &[u32]) -> Vec<Holder> {
    let entries = std::fs::read_dir(proc_root).into_iter().flatten().flatten();
    let mut pids: Vec<u32> = entries.filter_map(|e| e.file_name().to_str()?.parse().ok()).collect();
    pids.sort_unstable();
    let holds = |pid: u32| {
        let dir = proc_root.join(pid.to_string());
        let read = |name| std::fs::read(dir.join(name)).map(|b| String::from_utf8_lossy(&b).into_owned());
        let (name, cmdline) = (read("comm").ok()?.trim().to_string(), read("cmdline").ok()?);
        let program = cmdline.split(['\0', ' ']).next().unwrap_or_default();
        let ours = name.contains("asm-")
            || name.to_lowercase().contains("arctis")
            || program.contains("asm-")
            || cmdline.contains("arctis_sound_manager")
            || cmdline.contains("arctis-sound-manager");
        if ours {
            return None;
        }
        let open = std::fs::read_dir(dir.join("fd")).ok()?.flatten();
        let targets = open.filter_map(|f| std::fs::read_link(f.path()).ok());
        let nodes: BTreeSet<String> = targets
            .map(|t| t.to_string_lossy().into_owned())
            .filter(|t| t.starts_with("/dev/hidraw"))
            .collect();
        Some(nodes.into_iter().map(move |node| Holder { pid, name: name.clone(), node }))
    };
    pids.into_iter().filter(|p| !own.contains(p)).filter_map(holds).flatten().collect()
}

fn holder_names(holders: &[Holder]) -> String {
    let names: BTreeSet<_> = holders.iter().map(|h| format!("{} (pid {})", h.name, h.pid)).collect();
    names.into_iter().collect::<Vec<_>>().join(", ")
}

fn probe_holders(_: &Arc<Ctx>, _: &Value) -> Answer {
    let holders = hidraw_holders(Path::new("/proc"), &[std::process::id()]);
    let names = holder_names(&holders);
    let view = |h: Holder| dict! {"pid" => h.pid, "name" => h.name, "node" => h.node};
    Ok(dict! {"holders" => holders.into_iter().map(view).collect::<Vec<_>>(), "names" => names}.into())
}

fn replied(entry: &Value) -> bool {
    entry.get("frames").truthy() || entry.get("feature").truthy()
}

/// For a query whose answer has known fields: whether a frame carries its
/// opcode, first or after the report id.
fn replied_to_query(entry: &Value) -> bool {
    let bytes = |s: &str| -> Option<Vec<u32>> {
        s.split_whitespace().map(|b| u32::from_str_radix(b, 16).ok()).collect()
    };
    let sent = entry.get("sent").as_str().unwrap_or_default();
    let last = sent.split_whitespace().last();
    let Some(opcode) = last.and_then(|b| u32::from_str_radix(b, 16).ok()) else { return false };
    let frames = entry.get("frames").as_list().unwrap_or_default().iter();
    frames
        .chain([entry.get("feature")])
        .filter_map(|f| bytes(f.as_str()?))
        .any(|f| f.iter().take(2).any(|b| *b == opcode))
}

/// Every query's name, and whether it was answered.
fn probe_summary(result: &Value) -> Vec<(String, bool)> {
    let replies = result.get("replies").as_list().unwrap_or_default();
    let entry = |e: &Value| {
        let answered = if e.get("fields").truthy() { replied_to_query(e) } else { replied(e) };
        let name = e.as_dict()?.get("name").map_or("?".into(), pyfmt::str);
        Some((name, answered))
    };
    replies.iter().filter_map(entry).collect()
}

/// The key of a text that explains what went wrong, "" for none.
fn probe_hint(result: &Value) -> &'static str {
    let failed = result.as_dict().and_then(|r| r.get("ok")).is_some_and(|ok| !ok.truthy());
    let replies = result.get("replies");
    if failed && !replies.truthy() {
        return "probe_failed";
    }
    let replies = replies.as_list().unwrap_or_default();
    if !replies.is_empty() && !replies.iter().any(replied) { "probe_none_answered" } else { "" }
}

/// The result as a comment for GitHub.
fn probe_markdown(result: &Value) -> String {
    let mut text = String::from("### Probe result\n\n| Query | Answered |\n|---|---|\n");
    for (name, answered) in probe_summary(result) {
        text += &format!("| {name} | {} |\n", if answered { "yes" } else { "no answer" });
    }
    text + &format!("\n```json\n{}\n```", dumps_indented(result))
}

/// Asks the headset every known question; takes up to a minute.
fn probe(ctx: &Arc<Ctx>, _: &Value) -> Answer {
    let failed = |e: String| Value::from(dict! {"ok" => false, "error" => e});
    let result = match ctx.daemon.call("Settings", "ProbeDevice", 65.0, &[]) {
        Err(e) if e.contains("timed out") => failed("dbus_timeout (is asm-daemon running?)".into()),
        Err(e) => failed(format!("dbus_error: {e}")),
        Ok(v) => Value::loads(v.as_str().unwrap_or_default())
            .ok()
            .filter(|v| v.as_dict().is_some())
            .unwrap_or_else(|| failed("invalid_reply".into())),
    };
    let summary = probe_summary(&result).into_iter();
    let error = result.get("error");
    Ok(dict! {
        "summary" => summary.map(|(n, a)| dict! {"name" => n, "answered" => a}).collect::<Vec<_>>(),
        "hint" => probe_hint(&result),
        "markdown" => probe_markdown(&result),
        "error" => if error.truthy() { pyfmt::str(error) } else { String::new() },
        "has_replies" => result.get("replies").truthy(),
        "result" => result,
    }
    .into())
}

pub(crate) const CALLS: &[Call] = &[
    Call::plain("headset.settings", settings),
    Call::plain("headset.cards", cards),
    Call::plain("headset.tiles", tiles),
    Call::plain("headset.probe_holders", probe_holders),
    Call::plain("headset.probe_power", probe_power),
    Call::plain("headset.probe", probe),
];

#[cfg(test)]
mod tests {
    use super::*;
    use crate::testing::{self, parity, sorted};

    #[test]
    fn cards_parity() {
        let t = testing::ctx();
        for (i, c) in parity("headset").get("cards").as_list().unwrap().iter().enumerate() {
            let got = t.call("headset.cards", dict! {"settings" => c.get("settings").clone()}).unwrap();
            assert_eq!(sorted(got.get("groups")), sorted(c.get("groups")), "case {i}");
            assert_eq!(got.get("transparency_fallback"), c.get("transparency_fallback"), "case {i}");
            // A new page hides the card until it is told.
            assert_eq!(got.get("anc_visible").truthy(), c.get("anc_visible").truthy(), "case {i}");
        }
        let none = t.call("headset.cards", Dict::new()).unwrap();
        assert_eq!(none, dict! {
            "groups" => Vec::<i64>::new(), "transparency_fallback" => true, "anc_visible" => Value::Null
        }.into());
    }

    #[test]
    fn tiles_parity() {
        let parity = parity("headset");
        for (i, c) in parity.get("tiles").as_list().unwrap().iter().enumerate() {
            let got = tiles_of(c.get("status"));
            let shown = |t: &Value| {
                let percent = if t.get("type").as_str() == Some("percentage") { "%" } else { "" };
                let value = format!("{}{percent}", t.get("str").as_str().unwrap());
                dict! {
                    "caption" => t.get("key").clone(), "value" => value,
                    "icon" => t.get("icon").clone(), "bar" => t.get("bar").clone(),
                }
            };
            let tiles: Vec<_> = got["tiles"].as_list().unwrap().iter().map(shown).collect();
            assert_eq!(sorted(&tiles.into()), sorted(c.get("tiles")), "case {i}");
            if !c.get("columns").is_null() {
                assert_eq!(&got["columns"], c.get("columns"), "case {i}");
            }
            assert_eq!(&got["chatmix"], c.get("chatmix"), "case {i}");
            assert_eq!(&got["visible"], c.get("visible"), "case {i}");
            assert_eq!(Some(power(c.get("status"))), c.get("power").as_str(), "case {i}");
        }
        for (n, want) in parity.get("columns").as_list().unwrap().iter().enumerate() {
            assert_eq!(Some(tile_columns(n) as i64), want.as_i64(), "{n} tiles");
        }
    }

    #[test]
    fn probe_parity() {
        for (i, c) in parity("headset").get("probe").as_list().unwrap().iter().enumerate() {
            let result = Value::loads(c.get("raw").as_str().unwrap()).unwrap();
            let summary: Vec<Value> =
                probe_summary(&result).into_iter().map(|(n, a)| vec![Value::from(n), a.into()].into()).collect();
            assert_eq!(&Value::from(summary), c.get("summary"), "case {i}");
            assert_eq!(probe_hint(&result), c.get("hint").as_str().unwrap_or_default(), "case {i}");
            assert_eq!(probe_markdown(&result), c.get("markdown").as_str().unwrap(), "case {i}");
        }
    }

    #[test]
    fn holders_parity() {
        let parity = parity("headset");
        let holders = parity.get("holders");
        let root = tempfile::tempdir().unwrap();
        for p in holders.get("spec").as_list().unwrap() {
            let dir = root.path().join(pyfmt::str(p.get("pid")));
            std::fs::create_dir(&dir).unwrap();
            if let Some(comm) = p.get("comm").as_str() {
                std::fs::write(dir.join("comm"), format!("{comm}\n")).unwrap();
            }
            let args = p.get("cmdline").as_list().unwrap().iter().map(|a| format!("{}\0", a.as_str().unwrap()));
            std::fs::write(dir.join("cmdline"), args.collect::<String>()).unwrap();
            for (i, fd) in p.get("fds").as_list().into_iter().flatten().enumerate() {
                std::fs::create_dir_all(dir.join("fd")).unwrap();
                std::os::unix::fs::symlink(fd.as_str().unwrap(), dir.join("fd").join(i.to_string())).unwrap();
            }
        }
        let own: Vec<u32> =
            holders.get("own").as_list().unwrap().iter().map(|p| p.as_i64().unwrap() as u32).collect();
        let got = hidraw_holders(root.path(), &own);
        assert_eq!(Some(holder_names(&got).as_str()), holders.get("names").as_str());
        let got: Vec<Value> = got
            .into_iter()
            .map(|h| vec![Value::from(h.pid), h.name.into(), h.node.into()].into())
            .collect();
        assert_eq!(&Value::from(got), holders.get("holders"));
    }

    #[test]
    fn from_the_daemon() {
        let t = testing::ctx();
        let answer = |method: &str, a: Answer| t.daemon.answers.lock().unwrap().insert(method.into(), a);
        answer("Settings.GetSettings", Ok(r#"{"device":{},"settings_config":{"a":{"values_mapping":{"b":1,"0":2}}}}"#.into()));
        let got = t.call("headset.settings", Value::Null).unwrap();
        let order = got.get("settings_config").get("a").get("_values_mapping_order");
        assert_eq!(order, &vec!["b", "0"].into());

        let saved = r#"{"general":{"preferred_device":"1038:2202@3-1"}}"#;
        answer("Settings.GetSettings", Ok(saved.into()));
        for (connected, shown) in [
            (Err("gone".into()), "1038:2202@3-1"),
            (Ok(r#"[{"id":"1038:2202@1-4","name":"Nova"}]"#.into()), "1038:2202@1-4"),
            (Ok(r#"[{"id":"1038:2202@1-4"},{"id":"1038:2202@3-1"}]"#.into()), "1038:2202@3-1"),
        ] {
            answer("Settings.GetListOptions", connected);
            let got = t.call("headset.settings", Value::Null).unwrap();
            assert_eq!(got.get("general").get("preferred_device").as_str(), Some(shown));
        }

        let probe = || t.call("headset.probe", Value::Null).unwrap();
        for (reply, error) in [
            (Err("Settings.ProbeDevice timed out after 65s".into()), "dbus_timeout (is asm-daemon running?)"),
            (Err("gone".into()), "dbus_error: gone"),
            (Ok("[1]".into()), "invalid_reply"),
        ] {
            answer("Settings.ProbeDevice", reply);
            let got = probe();
            assert_eq!((got.get("error").as_str(), got.get("hint").as_str()), (Some(error), Some("probe_failed")));
        }
        answer("Settings.ProbeDevice", Ok(r#"{"ok":true,"replies":[{"name":"q","frames":["01 b0"]}]}"#.into()));
        let got = probe();
        assert_eq!((got.get("hint").as_str(), got.get("has_replies").as_bool()), (Some(""), Some(true)));
        assert_eq!(got.get("summary"), &vec![dict! {"name" => "q", "answered" => true}].into());
    }
}
