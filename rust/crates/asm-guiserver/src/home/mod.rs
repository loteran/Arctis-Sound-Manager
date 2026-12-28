//! The Channels page: volumes, applications and devices of every channel. It
//! asks twice a second while it is shown; nothing runs here in between.

mod apps;
mod gamepad;
mod health;
pub(crate) mod icons;
pub(crate) mod mix;
pub(crate) mod profiles;

use crate::{Answer, Call, Ctx, lock, outputs, store};
use asm_base::{Clock, Dict, RealClock, Value, dict, pyfmt};
use asm_pw::{
    NativeStream, OUTPUT_EQ_SINK, Sink, gamepad_sink, is_external_output_sink, micro_source_options, mix_stream_levels,
    native_streams, parse_sinks, volume_flat,
};
use asm_pwconf::{Env, STREAM_MIX_INPUT_NODE, stream_mix_controls};
use mix::{Balance, bar_position, bar_to_percentages, percent};
use std::collections::{BTreeSet, HashMap, HashSet};
use std::path::PathBuf;
use std::sync::{Arc, Mutex};

const MIC_EQ_SOURCE: &str = "effect_output.sonar-micro-eq";
const MIC_AUTO: &str = "__auto__";
const MIC_MANUAL: &str = "__manual__";
/// PulseAudio's raw volume of +11 dB, the desktop's limit too.
const MAX_RAW_VOLUME: f64 = 99957.0;

#[derive(Default)]
pub(crate) struct State(Mutex<Inner>, Mutex<()>);

#[derive(Default)]
struct Inner {
    /// The applications the user dismissed, once read.
    hidden: Option<BTreeSet<String>>,
    /// Card -> the sink (for "mic" the source) its slider moves.
    devices: HashMap<&'static str, String>,
    balance: Balance,
    /// A picked microphone that the settings do not have yet.
    mic_pending: Option<String>,
    polls: usize,
    native: Arc<Vec<NativeStream>>,
    /// The graph `native` was read from.
    native_graph: u64,
    /// Whether the mix for the stream is being applied, and has changed since.
    mix_applying: bool,
    mix_changed: bool,
}

/// The configured external output, or the first one there is.
fn external<'a>(sinks: &'a [Sink], setting: &str) -> Option<&'a Sink> {
    if setting.is_empty() {
        return sinks.iter().find(|s| is_external_output_sink(s, false));
    }
    outputs::named(sinks, setting)
}

fn is_headset(s: &Sink) -> bool {
    is_external_output_sink(s, true) && !is_external_output_sink(s, false)
}

fn description(s: &Sink) -> &str {
    match s.prop("node.description") {
        "" => s.prop("node.nick"),
        d => d,
    }
}

/// The sinks of `pactl list sinks` that play, and those that are muted.
struct Flags {
    running: HashSet<i64>,
    muted: HashSet<i64>,
}

impl Flags {
    fn of(json: &str) -> Flags {
        let sinks = Value::loads(json).unwrap_or_default();
        let sinks = sinks.as_list().unwrap_or_default();
        let which = |is: &dyn Fn(&Value) -> bool| {
            sinks.iter().filter(|s| is(s)).filter_map(|s| s.get("index").as_i64()).collect()
        };
        Flags {
            running: which(&|s| s.get("state").as_str().is_some_and(|s| s.eq_ignore_ascii_case("running"))),
            muted: which(&|s| s.get("mute").truthy()),
        }
    }
}

impl Ctx {
    fn pactl(&self, args: &[&str]) -> Result<String, String> {
        let out = self.run(&[&["pactl"], args].concat(), Some(10.0)).map_err(|e| e.to_string())?;
        if !out.ok() {
            return Err(format!("pactl {}: exit {}: {}", args.join(" "), out.code, pyfmt::strip(&out.err())));
        }
        Ok(out.out())
    }

    // ── applications ────────────────────────────────────────────────────────

    fn hidden_file(&self) -> PathBuf {
        self.config.join("hidden_apps.json")
    }

    /// The dismissed applications, after a change to them.
    fn hidden_apps(&self, change: impl FnOnce(&mut BTreeSet<String>)) -> BTreeSet<String> {
        let mut state = lock(&self.home_page.0);
        let hidden = state.hidden.get_or_insert_with(|| {
            let saved = store::read(&self.hidden_file()).unwrap_or_default();
            saved.as_list().unwrap_or_default().iter().map(pyfmt::str).collect()
        });
        change(hidden);
        hidden.clone()
    }

    fn save_hidden_apps(&self, change: impl FnOnce(&mut BTreeSet<String>)) -> Answer {
        let names: Vec<_> = self.hidden_apps(change).into_iter().collect();
        let path = self.hidden_file();
        store::write(&path, &Value::from(names).dumps()).map_err(|e| crate::os_error(&e, &path))?;
        Ok(Value::Null)
    }

    /// The streams outside PulseAudio. They are looked at every other second,
    /// and only when something in the graph has changed.
    fn native_streams(&self) -> Arc<Vec<NativeStream>> {
        let graph = self.tools.graph_generation();
        {
            let mut state = lock(&self.home_page.0);
            let due = state.polls.is_multiple_of(4);
            state.polls += 1;
            if !due || (graph != 0 && graph == state.native_graph) {
                return state.native.clone();
            }
        }
        let native = Arc::new(self.tools.pw_dump_or_none().map(|d| native_streams(&d)).unwrap_or_default());
        let mut state = lock(&self.home_page.0);
        state.native_graph = graph;
        state.native = native.clone();
        native
    }

    // ── presets ─────────────────────────────────────────────────────────────

    /// Per channel the favourites and the active one; Null while the
    /// headset's own equalizer is used.
    fn preset_choices(&self) -> Dict {
        let sonar = self.eq_mode() == "sonar";
        let choices = |ch: &str| {
            let names = self.favorites(ch).into_iter().filter(Value::truthy).collect();
            let active = Some(self.active_preset(ch)).filter(|p| !p.is_empty());
            dict! {"names" => Value::List(names), "active" => active.unwrap_or_else(|| "Flat".into())}
        };
        let channels = ["game", "chat", "media", "aux", "output"];
        channels.iter().map(|ch| (ch.to_string(), sonar.then(|| choices(ch)).into())).collect()
    }

    // ── microphone ──────────────────────────────────────────────────────────

    /// The chosen microphone, also while the settings do not have it yet.
    fn microphone(&self) -> String {
        let saved = self.general().get_str("micro_input_source");
        let saved = if saved.is_empty() { MIC_AUTO.into() } else { saved };
        let mut state = lock(&self.home_page.0);
        match &state.mic_pending {
            Some(p) if *p != saved => p.clone(),
            _ => {
                state.mic_pending = None;
                saved
            }
        }
    }

    fn poll_microphone(&self, out: &mut Dict) -> Result<(), String> {
        let sources = self.tools.pulse_sources().map_err(|e| e.to_string())?;
        let chosen = self.microphone();
        let label = match chosen.as_str() {
            MIC_AUTO => "\0settings_values.micro_source_auto".into(),
            MIC_MANUAL => "\0settings_values.micro_source_manual".into(),
            id => micro_source_options(&sources).shift_remove(id).unwrap_or(chosen),
        };
        out.insert("mic_label".into(), label.into());

        let named = |name: &str| sources.iter().find(|s| s.name == name);
        let source = match named(MIC_EQ_SOURCE) {
            Some(s) => Some(s),
            None => {
                let info = self.tools.pulse_server_info().map_err(|e| e.to_string())?;
                info.default_source_name.and_then(|n| named(&n))
            }
        };
        let name = source.map(|s| s.name.clone()).unwrap_or_default();
        lock(&self.home_page.0).devices.insert("mic", name);
        let Some(source) = source else { return Ok(()) };
        out.insert("mic_present".into(), true.into());
        if let Some(volumes) = out.get_mut("volumes").and_then(Value::as_dict_mut) {
            volumes.insert("mic".into(), percent(volume_flat(&source.volume)).into());
        }
        let recorders = self.tools.pulse_source_outputs().map_err(|e| e.to_string())?;
        let recorders = recorders.iter().filter(|r| r.source == Some(source.index));
        let rows: Vec<Dict> = recorders.filter_map(|r| apps::recorder_row(r.index, &r.props)).collect();
        out.insert("mic_apps".into(), rows.into());
        Ok(())
    }
}

// ── the poll ────────────────────────────────────────────────────────────────

/// `{general, physical_out}`, both from the daemon's settings -> everything
/// the cards show.
fn poll(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let general = a.get("general");
    if !general.is_null() {
        lock(&ctx.home_page.0).balance = Balance::of(general);
    }
    let mut out = dict! {
        "pulse" => false, "connected" => false, "volumes" => Dict::new(), "muted" => Dict::new(), "ext_name" => "",
        "ext_present" => false, "mic_present" => false, "chatmix" => Value::Null, "apps" => Dict::new(),
        "mic_apps" => Value::List(vec![]), "unassigned" => Value::List(vec![]), "hidden_count" => 0,
        "presets" => ctx.preset_choices(), "mic_label" => "", "gamepad" => Value::Null,
    };
    let json = ctx.pactl(&["--format=json", "list", "sinks"]);
    let sinks = json.as_deref().map_err(|e| e.to_string());
    let sinks = sinks.and_then(|j| parse_sinks(j).map_err(|e| e.to_string()));
    if ctx.outputs_outdated() {
        let there = sinks.as_deref().unwrap_or_default();
        if let Some(id) = ctx.refresh_outputs(there, a.get("physical_out").as_str()) {
            // It may take a while, and the page asks again soon.
            let ctx = ctx.clone();
            std::thread::spawn(move || ctx.move_output(&id));
        }
    }
    let (labels, note) = ctx.output_labels();
    out.insert("outputs".into(), labels.into());
    out.insert("output_note".into(), note.into());
    let result = sinks.and_then(|sinks| {
        poll_cards(ctx, general, &sinks, json.as_deref().unwrap_or_default(), &mut out)
    });
    if let Err(e) = result {
        out.insert("error".into(), e.into());
    }
    Ok(out.into())
}

fn poll_cards(
    ctx: &Ctx, general: &Value, sinks: &[Sink], json: &str, out: &mut Dict,
) -> Result<(), String> {
    let flags = Flags::of(json);
    // A duplicate of a sink may be left over: the one that plays counts.
    let pick = |fits: &dyn Fn(&Sink) -> bool| {
        let found: Vec<&Sink> = sinks.iter().filter(|s| fits(s)).collect();
        let first = found.first().copied()?;
        if found.len() == 1 {
            return Some(first);
        }
        found.into_iter().find(|s| flags.running.contains(&s.index)).or(Some(first))
    };
    let cards = apps::CARDS.map(|(card, name)| (card, pick(&|s: &Sink| s.name == name)));
    let no_channels = cards.iter().all(|(card, sink)| *card == "aux" || sink.is_none());
    let pad = gamepad_sink(sinks);
    out.insert("gamepad_present".into(), pad.is_some().into());
    let pad = pad.filter(|_| gamepad::is_shown(ctx));
    if no_channels && pad.is_none() {
        out.insert("pulse".into(), true.into());
        return Ok(());
    }
    let inputs = ctx.tools.pulse_sink_inputs().map_err(|e| e.to_string())?;
    let native = ctx.native_streams();
    if let Some(pad) = pad {
        out.insert("gamepad".into(), gamepad::view(ctx, pad, &flags, &inputs, &native).into());
    }
    if no_channels {
        out.insert("pulse".into(), true.into());
        return Ok(());
    }
    out.insert("pulse".into(), true.into());
    out.insert("connected".into(), true.into());

    let headset = pick(&is_headset);
    let ext = external(sinks, general.get("external_output_device").as_str().unwrap_or_default());
    let (balance, external_name) = {
        let mut state = lock(&ctx.home_page.0);
        for (card, sink) in cards.iter().copied().chain([("master", headset), ("ext", ext)]) {
            if let Some(s) = sink {
                state.devices.insert(card, s.name.clone());
            }
        }
        (state.balance, state.devices.get("ext").cloned().unwrap_or_default())
    };
    let mut volumes: Dict = cards
        .iter()
        .chain([&("ext", ext)])
        .filter_map(|(card, s)| Some((card.to_string(), percent(volume_flat(&(*s)?.volume)).into())))
        .collect();
    if let Some(s) = headset {
        volumes.insert("master".into(), percent(balance.volume_of(s)).into());
    }
    out.insert("volumes".into(), volumes.into());
    let muted = cards.into_iter().chain([("master", headset), ("ext", ext)]);
    let muted: Dict =
        muted.filter_map(|(card, s)| Some((card.to_string(), flags.muted.contains(&s?.index).into()))).collect();
    out.insert("muted".into(), muted.into());

    let levels = mix_stream_levels(&inputs, ctx.tools.ducking());
    let level = |ch: &str| levels.get(ch).copied().flatten();
    let channels = ctx.general().chatmix_channels();
    out.insert("chatmix".into(), bar_position(channels.iter().map(|c| level(c)), level("chat")).into());

    let mut rows: HashMap<&str, Vec<Dict>> = HashMap::new();
    for (card, name) in apps::CARDS {
        let sinks: Vec<_> = sinks.iter().filter(|s| s.name == name).collect();
        rows.insert(card, apps::on_sinks(&inputs, &sinks));
    }
    rows.insert("ext", Vec::new());
    if let Some(ext) = ext {
        out.insert("ext_name".into(), description(ext).into());
        out.insert("ext_present".into(), true.into());
        let eq = sinks.iter().find(|s| s.name == OUTPUT_EQ_SINK);
        let ext: Vec<_> = [ext].into_iter().chain(eq).collect();
        rows.insert("ext", apps::on_sinks(&inputs, &ext));
    }
    let shown: HashSet<&str> = inputs.iter().map(|si| si.prop("application.name")).collect();
    for (card, row) in apps::native(&native, &shown, &external_name, None) {
        rows.entry(card).or_default().push(row);
    }
    let cards = apps::CARDS.iter().map(|(card, _)| *card).chain(["ext"]);
    let rows: Dict =
        cards.map(|c| (c.to_string(), rows.remove(c).unwrap_or_default().into())).collect();
    out.insert("apps".into(), rows.into());

    let hidden = ctx.hidden_apps(|_| {});
    let others: Vec<&Sink> = ext.into_iter().chain(pad).collect();
    out.insert("unassigned".into(), apps::unassigned(&inputs, sinks, &others, &hidden).into());
    out.insert("hidden_count".into(), hidden.len().into());
    if let Err(e) = ctx.poll_microphone(out) {
        log::debug!("could not look at the microphone: {e}");
    }
    Ok(())
}

// ── volumes and streams ─────────────────────────────────────────────────────

/// `{card, value}`: a slider was moved.
fn set_volume(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let card = a.get("card").as_str().unwrap_or_default();
    let value = pyfmt::int_of(a.get("value")).unwrap_or(0);
    let cards = ["game", "chat", "media", "aux", "ext", "master", "mic"];
    if !cards.contains(&card) {
        return Err(format!("unknown card {card}"));
    }
    let (name, balance) = {
        let state = lock(&ctx.home_page.0);
        (state.devices.get(card).cloned().unwrap_or_default(), state.balance)
    };
    if name.is_empty() {
        return Ok(Value::Null);
    }
    let volume = value.max(0) as f64 / 100.0;
    let set = || -> Result<(), asm_base::RunError> {
        let devices = if card == "mic" { ctx.tools.pulse_sources()? } else { ctx.tools.pulse_sinks()? };
        let Some(device) = devices.iter().find(|d| d.name == name) else { return Ok(()) };
        let same = vec![volume; device.volume.len().max(1)];
        match card {
            "mic" => {
                let raw = pyfmt::round_even(volume * 65536.0).min(MAX_RAW_VOLUME) as i64;
                let mut argv = vec!["pactl".to_string(), "set-source-volume".into(), device.index.to_string()];
                argv.extend(same.iter().map(|_| raw.to_string()));
                let out = ctx.run(&argv, Some(10.0))?;
                if !out.ok() {
                    log::warn!("could not set the microphone's volume: {}", pyfmt::strip(&out.err()));
                }
                Ok(())
            }
            "master" => ctx.tools.set_sink_volumes(device, &balance.volumes(device, volume.min(1.0))),
            _ => ctx.tools.set_sink_volumes(device, &same),
        }
    };
    if let Err(e) = set() {
        log::warn!("could not set the volume of {name}: {e}");
    } else if ["game", "chat", "media"].contains(&card) {
        ctx.save_channel_volume(&name, value);
    }
    Ok(Value::Null)
}

/// `{card, muted}`: mutes the card's sink, as the desktop's own mute does.
fn set_mute(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let card = a.get("card").as_str().unwrap_or_default();
    if !["game", "chat", "media", "aux", "ext", "master"].contains(&card) {
        return Err(format!("unknown card {card}"));
    }
    let Some(name) = lock(&ctx.home_page.0).devices.get(card).cloned() else { return Ok(Value::Null) };
    let mute = if a.get("muted").truthy() { "1" } else { "0" };
    // A leftover duplicate goes along: the poll may be showing either.
    for sink in ctx.tools.pulse_sinks().map_err(|e| e.to_string())?.iter().filter(|s| s.name == name) {
        ctx.pactl(&["set-sink-mute", &sink.index.to_string(), mute])
            .inspect_err(|e| log::warn!("could not mute {name}: {e}"))?;
    }
    Ok(Value::Null)
}

impl Ctx {
    /// The volume a channel gets when its sink is made again.
    fn save_channel_volume(&self, sink: &str, percent: i64) {
        let path = self.config.join("channel_volumes.json");
        let saved = store::read_dict(&path).unwrap_or_default();
        let number = |v: &Value| v.as_f64().and_then(|_| pyfmt::int_of(v)).map(|v| v.clamp(0, 100));
        let mut volumes: Dict =
            saved.iter().filter_map(|(k, v)| Some((k.clone(), number(v)?.into()))).collect();
        volumes.insert(sink.into(), percent.clamp(0, 100).into());
        if let Err(e) = store::write(&path, &Value::from(volumes).dumps()) {
            log::warn!("could not save the volume of {sink}: {e}");
        }
    }
}

/// `{si, app, pid, target}`: a stream was dropped on a card, and stays there
/// from now on. The target is a sink, or "@ext" for the Output card.
fn move_stream(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let text = |k| a.get(k).as_str().unwrap_or_default();
    let stream = pyfmt::int_of(a.get("si")).unwrap_or(0);
    let app = text("app");
    let sinks = ctx.tools.pulse_sinks().map_err(|e| e.to_string())?;
    let named = |name: &str| sinks.iter().find(|s| s.name == name);
    let target = match text("target") {
        "@ext" => named(OUTPUT_EQ_SINK).or_else(|| {
            let ext = lock(&ctx.home_page.0).devices.get("ext").cloned();
            named(&ext?)
        }),
        name => named(name),
    };
    let Some(target) = target else {
        log::warn!("no sink {} to move {app} to", text("target"));
        return Ok(Value::Null);
    };
    let inputs = ctx.tools.pulse_sink_inputs().map_err(|e| e.to_string())?;
    let key = apps::override_key(inputs.iter().find(|si| si.index == stream), app);
    if let Err(e) = ctx.tools.move_sink_input(stream, target.index) {
        log::warn!("could not move {app} to {}: {e}", target.name);
        return Ok(Value::Null);
    }
    log::info!("moved {app} to {}, remembered for {key:?}", target.name);
    let path = ctx.tools.overrides_path();
    let mut overrides = store::read_dict(&path).unwrap_or_default();
    overrides.insert(key, target.name.as_str().into());
    if let Err(e) = store::write(&path, &Value::from(overrides).dumps()) {
        log::warn!("could not remember it: {e}");
    }
    Ok(Value::Null)
}

/// `{key}`
fn dismiss_app(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let key = a.get("key").as_str().unwrap_or_default().to_string();
    ctx.save_hidden_apps(|h| {
        h.insert(key);
    })
}

fn unhide_all(ctx: &Arc<Ctx>, _: &Value) -> Answer {
    ctx.save_hidden_apps(BTreeSet::clear)
}

/// `{position}` of the ChatMix bar.
fn chatmix_apply(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let (channels, chat) = bar_to_percentages(pyfmt::int_of(a.get("position")).unwrap_or(0));
    if let Err(e) = ctx.tools.set_mix(channels, chat, &ctx.general().chatmix_channels()) {
        log::warn!("could not apply the ChatMix bar: {e}");
    }
    Ok(Value::Null)
}

// ── settings ────────────────────────────────────────────────────────────────

impl Ctx {
    /// Stores a setting and tells the open pages.
    fn store_setting(&self, name: &str, value: &Value) {
        if let Err(e) = self.general().set(name, value.clone()) {
            log::warn!("could not save {name}: {e}");
        }
        self.hub.publish("settings", dict! {"name" => name, "value" => value.clone()});
    }

    fn setting_list(&self, name: &str) -> Vec<Value> {
        self.general().get(name).as_list().unwrap_or_default().to_vec()
    }
}

/// `{channel, enabled}` -> the channels the ChatMix moves now; never none.
fn chatmix_toggle(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let channel = a.get("channel");
    let mut channels = ctx.setting_list("chatmix_channels");
    let at = channels.iter().position(|c| c == channel);
    match (a.get("enabled").truthy(), at) {
        (true, None) => channels.push(channel.clone()),
        (false, Some(i)) => {
            channels.remove(i);
        }
        _ => {}
    }
    if channels.is_empty() {
        channels.push("game".into());
    }
    let channels = Value::List(channels);
    ctx.store_setting("chatmix_channels", &channels);
    ctx.change_settings(vec![("chatmix_channels".into(), channels.clone())]);
    Ok(channels)
}

const PAGE_SETTINGS: [&str; 5] =
    ["aux_enabled", "streamer_mode", "output_channel_visible", "ducking_enabled", "ducking_amount_db"];

/// `{name, value, notify}`: with `notify` the daemon acts on it too.
fn set_setting(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let name = a.get("name").as_str().unwrap_or_default();
    if !PAGE_SETTINGS.contains(&name) {
        return Err(format!("home.set_setting: {name} is not a Channels page setting"));
    }
    let value = a.get("value");
    ctx.store_setting(name, value);
    if a.get("notify").truthy() {
        ctx.change_settings(vec![(name.into(), value.clone())]);
    }
    Ok(Value::Null)
}

/// `{channel, visible}` -> the hidden channels.
fn set_channel_visible(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let channel = a.get("channel");
    let mut hidden = ctx.setting_list("hidden_channels");
    hidden.retain(|c| c != channel);
    if !a.get("visible").truthy() {
        hidden.push(channel.clone());
    }
    let hidden = Value::List(hidden);
    ctx.store_setting("hidden_channels", &hidden);
    Ok(hidden)
}

// ── the mix for a stream ────────────────────────────────────────────────────

fn stream_state(ctx: &Arc<Ctx>, _: &Value) -> Answer {
    let mix = Env::new(&ctx.home).load_stream_mix();
    let state = |(ch, s): (&str, asm_pwconf::StreamChannelState)| {
        (ch.to_string(), dict! {"volume" => s.volume, "muted" => s.muted}.into())
    };
    Ok(Value::Dict(mix.into_iter().map(state).collect()))
}

/// `{channel, volume, muted}`. A moving slider sends many: the running mix
/// follows ten times a second, and ends with the last.
fn stream_set(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let channel = a.get("channel").as_str().unwrap_or_default();
    let volume = pyfmt::int_of(a.get("volume")).unwrap_or(0);
    Env::new(&ctx.home).save_stream_mix_channel(channel, Some(volume), Some(a.get("muted").truthy()));
    let mut state = lock(&ctx.home_page.0);
    state.mix_changed = true;
    if !std::mem::replace(&mut state.mix_applying, true) {
        let ctx = ctx.clone();
        std::thread::spawn(move || ctx.apply_stream_mix());
    }
    Ok(Value::Null)
}

impl Ctx {
    fn apply_stream_mix(&self) {
        loop {
            self.tools.clock.sleep(0.1);
            lock(&self.home_page.0).mix_changed = false;
            let controls = stream_mix_controls(&Env::new(&self.home).load_stream_mix());
            if !self.tools.set_filter_controls(STREAM_MIX_INPUT_NODE, &controls) {
                log::debug!("the stream mix is not running");
            }
            let mut state = lock(&self.home_page.0);
            if !state.mix_changed {
                state.mix_applying = false;
                return;
            }
        }
    }
}

// ── pickers ─────────────────────────────────────────────────────────────────

fn mic_options(ctx: &Arc<Ctx>, _: &Value) -> Answer {
    let synthetic = |id: &str, key: &str| dict! {"id" => id, "label" => "", "tkey" => key};
    let mut options = vec![
        synthetic(MIC_AUTO, "settings_values.micro_source_auto"),
        synthetic(MIC_MANUAL, "settings_values.micro_source_manual"),
    ];
    let sources = micro_source_options(&ctx.tools.pulse_sources().unwrap_or_default());
    options.extend(sources.into_iter().map(|(id, label)| dict! {"id" => id, "label" => label}));
    Ok(dict! {"options" => options, "current" => ctx.microphone()}.into())
}

/// Whether a pick took effect; the log says why not.
fn picked(what: &str, result: Result<(), String>) -> Answer {
    if let Err(e) = &result {
        log::error!("could not switch {what}: {e}");
    }
    Ok(dict! {"ok" => result.is_ok()}.into())
}

/// `{id}`
fn mic_pick(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let id = a.get("id");
    let result = ctx.set_setting("micro_input_source", id);
    if result.is_ok() {
        lock(&ctx.home_page.0).mic_pending = id.as_str().map(String::from);
    }
    picked("the microphone", result)
}

/// `{channel}` -> `{options, current}`
fn output_options(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let channel = a.get("channel").as_str().unwrap_or_default();
    if let Some(id) = ctx.refresh_outputs(&ctx.tools.pulse_sinks().unwrap_or_default(), None) {
        let ctx = ctx.clone();
        std::thread::spawn(move || ctx.move_output(&id));
    }
    let options = ctx.output_options(channel);
    let (options, current) = options.ok_or_else(|| format!("unknown channel {channel:?}"))?;
    Ok(dict! {"options" => options, "current" => current}.into())
}

impl Ctx {
    fn pick_output(&self, id: &str) -> Result<(), String> {
        let sinks = self.tools.pulse_sinks().map_err(|e| e.to_string())?;
        if !sinks.iter().any(|s| s.name == id && is_external_output_sink(s, true)) {
            return Err(format!("output {id:?} is no longer there"));
        }
        self.set_setting("external_output_device", &outputs::canonical_id(&sinks, id).into())?;
        self.output_picked(id);
        self.switch_output(id)
    }

    /// Moves the Output channel; when the running chain cannot be, it is
    /// built anew as the Equalizer page does.
    fn switch_output(&self, id: &str) -> Result<(), String> {
        self.set_output_target(id);
        // In the other mode there is no chain yet: it will be built for this.
        if self.move_output(id) || self.eq_mode() != "sonar" {
            return Ok(());
        }
        if !self.apply_saved("output", Some(id)) {
            return Err("rebuilding the Output chain failed".into());
        }
        // One that did not change was not restarted: does it play there?
        for _ in 0..5 {
            if self.move_output(id) {
                return Ok(());
            }
            self.tools.clock.sleep(0.5);
        }
        if self.move_output(id) { Ok(()) } else { Err("the Output chain is not running".into()) }
    }

    fn pick_channel_output(&self, channel: &str, id: &str) -> Result<(), String> {
        if !outputs::CHANNELS.contains(&channel) {
            return Err(format!("unknown channel {channel:?}"));
        }
        let sinks = self.tools.pulse_sinks().map_err(|e| e.to_string())?;
        if !id.is_empty() && !sinks.iter().any(|s| s.name == id && is_external_output_sink(s, false)) {
            return Err(format!("output {id:?} is no longer there"));
        }
        self.set_channel_output(channel, id).map_err(|e| e.to_string())?;
        self.refresh_outputs(&sinks, None).map(|id| self.move_output(&id));
        self.daemon.call("Config", "ApplyChannelOutputs", 30.0, &[]).map(drop)
    }
}

/// `{channel, id}`
fn output_pick(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let text = |k| a.get(k).as_str().unwrap_or_default();
    let (channel, id) = (text("channel"), text("id"));
    let (what, result) = match channel {
        "output" => ("the output".into(), ctx.pick_output(id)),
        _ => (format!("the {channel} output"), ctx.pick_channel_output(channel, id)),
    };
    if result.is_ok() {
        ctx.hub.publish("home-output", dict! {"channel" => channel, "id" => id});
    }
    picked(&what, result)
}

/// `{channel, items}` -> the presets with where they come from: the user's,
/// then the community's, then the rest as they are.
fn preset_entries(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let presets = ctx.presets(a.get("channel").as_str().unwrap_or_default());
    let names = a.get("items").as_list().unwrap_or_default().iter().filter_map(Value::as_str);
    let mut entries: Vec<(&str, &str)> = names
        .map(|n| match presets.get(n).map_or("", |p| p.origin) {
            "custom" => ("own", n),
            "community" => ("community", n),
            _ => ("", n),
        })
        .collect();
    // A stable sort: what is bundled keeps its order.
    entries.sort_by_key(|(origin, name)| match *origin {
        "own" => (0, *name),
        "community" => (1, *name),
        _ => (2, ""),
    });
    let entry = |(origin, name)| dict! {"name" => name, "origin" => origin};
    Ok(entries.into_iter().map(entry).collect::<Vec<_>>().into())
}

// ── health ──────────────────────────────────────────────────────────────────

/// Null when the daemon does not say.
fn health(ctx: &Arc<Ctx>, _: &Value) -> Answer {
    let raw = ctx.daemon.json("Status", "GetHealth", 5.0, &[]).unwrap_or_default();
    if raw.as_dict().is_none_or(Dict::is_empty) {
        return Ok(Value::Null);
    }
    Ok(dict! {"view" => health::view(&raw, RealClock.wall()), "raw" => raw}.into())
}

/// `{ok, steps, error}`; takes up to 40 seconds.
fn repair(ctx: &Arc<Ctx>, _: &Value) -> Answer {
    let result = ctx.daemon.json("Status", "RepairAudio", 40.0, &[]).unwrap_or_default();
    if result.as_dict().is_some() {
        return Ok(result);
    }
    Ok(dict! {"ok" => false, "steps" => Value::List(vec![]), "error" => "unavailable"}.into())
}

pub(crate) const CALLS: &[Call] = &[
    Call::plain("home.poll", poll),
    Call::plain("home.set_volume", set_volume),
    Call::plain("home.set_mute", set_mute),
    Call::plain("home.gamepad_set", gamepad::set),
    Call::plain("home.move_stream", move_stream),
    Call::plain("home.dismiss_app", dismiss_app),
    Call::plain("home.unhide_all", unhide_all),
    Call::plain("home.chatmix_apply", chatmix_apply),
    Call::plain("home.chatmix_toggle", chatmix_toggle),
    Call::plain("home.set_setting", set_setting),
    Call::plain("home.set_channel_visible", set_channel_visible),
    Call::plain("home.stream_state", stream_state),
    Call::plain("home.stream_set", stream_set),
    Call::plain("home.mic_options", mic_options),
    Call::plain("home.mic_pick", mic_pick),
    Call::plain("home.output_options", output_options),
    Call::plain("home.output_pick", output_pick),
    Call::plain("home.preset_entries", preset_entries),
    Call::plain("home.health", health),
    Call::plain("home.repair", repair),
    Call::plain("home.icon", icons::icon),
];

#[cfg(test)]
mod tests;
