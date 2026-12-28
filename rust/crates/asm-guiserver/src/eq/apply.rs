//! Applying the Sonar equalizer: writes the chains' files, then gives the
//! running chains the new values or restarts filter-chain; and the switch
//! between Sonar and the headset's own equalizer.

use super::presets::{bands_arg, bands_of, macros_arg};
use super::{channel, named_channel, spatial};
use crate::{Answer, Call, Ctx, lock, store};
use asm_base::{Value, dict, pyfmt};
use asm_pw::{DEFAULT_RECONFIG_WINDOW_S, is_asm_internal_stream, pw_node_exists, reconfig_marker_path};
use asm_pwconf::{EqBand, EqParams, Env, MicroParams, hesuvi_input_node};
use asm_sonarrt::{GraphHost, Plugins, diff_filter_conf};
use asm_svc::Opts;
use indexmap::IndexMap;
use std::panic::{AssertUnwindSafe, catch_unwind};
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};

const MICRO_SOURCE: &str = "effect_output.sonar-micro-eq";
/// Between two restarts of filter-chain: asm-svc takes one within two seconds
/// of another's time stamp, set 0.3 s after its start, for the same.
const RESTART_INTERVAL_S: f64 = 2.5;
/// How long a node may take to appear.
const NODE_TIMEOUT_S: f64 = 8.0;

#[derive(Default)]
pub(crate) struct State {
    /// When filter-chain may have been restarted last.
    last_restart: Mutex<Option<f64>>,
    toggling: AtomicBool,
}

/// What a channel is to sound like.
struct Tone {
    bands: Vec<EqBand>,
    /// Bass, voice, treble in dB.
    macros: [f64; 3],
}

fn input_node(channel: &str) -> String {
    format!("effect_input.sonar-{channel}-eq")
}

fn is_spatial(channel: &str) -> bool {
    spatial::of_channel(channel).is_some()
}

/// All changes as filter-chain takes them.
fn controls(diff: IndexMap<String, asm_sonarrt::Controls>) -> Vec<(String, f64)> {
    let of_filter = |(filter, controls): (String, asm_sonarrt::Controls)| {
        controls.into_iter().map(move |(name, value)| (format!("{filter}:{name}"), value))
    };
    diff.into_iter().flat_map(of_filter).collect()
}

impl Ctx {
    /// What the files are written from. Which headset there is, only the
    /// daemon knows.
    pub(super) fn env(&self) -> Env {
        let general = self.general();
        let mut env = Env::new(&self.home);
        env.aux_enabled = general.get_bool("aux_enabled");
        env.streamer_mode = general.get_bool("streamer_mode");
        env.external_output = general.get_str("external_output_device");
        env.hrir_id = general.get_str("hrir_id");
        env.host = Arc::new(GraphHost::new(self.tools.clone(), self.plugins()));
        env
    }

    pub(super) fn plugins(&self) -> Plugins {
        Plugins::new(&self.home, self.tools.runner.clone())
    }

    fn saved_tone(&self, channel: &str) -> Tone {
        Tone { bands: self.active_bands(channel), macros: self.macro_values(channel) }
    }

    /// Writes a channel's file; its text.
    fn generate(&self, env: &Env, channel: &str, tone: Tone, target: Option<&str>) -> Result<String, String> {
        let boost = Value::from(self.boost());
        let boost_db = if boost.get("enabled").truthy() { pyfmt::float_of(boost.get("db")) } else { None };
        let boost_db = boost_db.unwrap_or(0.0);
        let [basses_db, voix_db, aigus_db] = tone.macros;
        let target = target.map(String::from);
        let text = if channel == "micro" {
            let processing = Value::from(self.processing());
            env.generate_sonar_micro_conf(&MicroParams {
                bands: tone.bands,
                basses_db,
                voix_db,
                aigus_db,
                boost_db,
                noise_canceling: processing.get("noiseCanceling").clone(),
                noise_reduction: processing,
                output_path: None,
            })
        } else if channel == "output" && self.tools.load_output_passthrough() {
            env.generate_sonar_eq_conf(channel, &EqParams { target, ..Default::default() })
        } else {
            env.generate_sonar_eq_conf(
                channel,
                &EqParams {
                    bands: tone.bands,
                    basses_db,
                    voix_db,
                    aigus_db,
                    boost_db,
                    smart_volume: self.smart_volume().into(),
                    target,
                    output_path: None,
                },
            )
        };
        text.map_err(|e| e.to_string())
    }

    // ── the graph ───────────────────────────────────────────────────────────

    fn node_exists(&self, name: &str) -> bool {
        pw_node_exists(name, &self.tools.pw_dump())
    }

    fn wait_for_node(&self, name: &str) -> bool {
        let clock = &self.tools.clock;
        let end = clock.monotonic() + NODE_TIMEOUT_S;
        loop {
            let seen = self.tools.graph_generation();
            if self.node_exists(name) {
                return true;
            }
            let left = end - clock.monotonic();
            if left <= 0.0 {
                log::warn!("{name} did not appear");
                return false;
            }
            self.tools.wait_graph(seen, left.min(0.25));
        }
    }

    /// The daemon links the channels: it knows the headset.
    fn link_channels(&self) {
        self.ask_daemon("Config", "ApplyChannelOutputs", 30.0, &[]);
    }

    /// Links a chosen microphone to its chain; the daemon does the headset's.
    fn link_microphone(&self) {
        let source = self.general().get_str("micro_input_source");
        if !["", "__auto__", "__manual__"].contains(&source.as_str()) {
            self.tools.ensure_capture_link(&source, &input_node("micro"), None);
        }
    }

    fn link(&self, channel: &str) {
        if is_spatial(channel) {
            self.link_channels();
        } else if channel == "micro" {
            self.link_microphone();
        }
    }

    /// Starts filter-chain when it is down but has something to run. In safe
    /// mode that is the daemon's business.
    fn start_filter_chain(&self, env: &Env) {
        let ours = |f: &PathBuf| {
            let name = f.file_name().unwrap_or_default().to_string_lossy();
            name.starts_with("sonar-") || name.starts_with("sink-virtual-surround-7.1-hesuvi")
        };
        let none = !store::files_like(&env.conf_dir(), ".conf").iter().any(ours);
        if none || env.safe_mode_marker().exists() || self.services.is_active("filter-chain") {
            return;
        }
        log::warn!("filter-chain is not running, starting it");
        self.services.start(Opts::default(), &["filter-chain"]);
        for _ in 0..3 {
            self.tools.clock.sleep(1.0);
            if !self.services.is_active("filter-chain") {
                log::warn!("filter-chain does not stay up");
                return;
            }
        }
    }

    /// Restarts filter-chain, not too soon after the last time.
    fn restart_filter_chain(&self, timeout: f64) -> bool {
        let clock = &self.tools.clock;
        let wait = {
            let mut last = lock(&self.eq.last_restart);
            let now = clock.monotonic();
            let at = last.map_or(now, |last| now.max(last + RESTART_INTERVAL_S));
            *last = Some(at);
            at - now
        };
        if wait > 0.0 {
            clock.sleep(wait);
        }
        let restarted = self.services.restart(Opts::timeout(timeout), &["filter-chain"]);
        if !restarted {
            log::error!("filter-chain could not be restarted");
        }
        restarted
    }

    // ── recording programs ──────────────────────────────────────────────────

    /// The programs that record a microphone now.
    fn recorders(&self) -> Vec<i64> {
        let Ok(sources) = self.tools.pulse_sources() else { return Vec::new() };
        let of_microphone = |source: Option<i64>| {
            let source = sources.iter().find(|s| Some(s.index) == source);
            source.is_some_and(|s| !s.name.ends_with(".monitor") && s.prop("device.class") != "monitor")
        };
        let outputs = self.tools.pulse_source_outputs().unwrap_or_default();
        let outputs = outputs.iter().filter(|o| !is_asm_internal_stream(o.prop("node.name")));
        outputs.filter(|o| of_microphone(o.source)).map(|o| o.index).collect()
    }

    /// Makes the microphone's chain the default and moves programs to it.
    fn use_micro_source(&self, recorders: &[i64]) {
        self.set_default("source", MICRO_SOURCE);
        let sources = self.tools.pulse_sources().unwrap_or_default();
        let Some(source) = sources.iter().find(|s| s.name == MICRO_SOURCE) else {
            return log::warn!("{MICRO_SOURCE} is not there: the recording programs stay where they are");
        };
        for stream in recorders {
            // It may take a moment until the source accepts streams.
            for wait in [0.3, 0.6, 0.0] {
                match self.tools.move_source_output(*stream, source.index) {
                    Ok(()) => break,
                    Err(e) if wait == 0.0 => log::warn!("could not move recording stream {stream}: {e}"),
                    Err(_) => self.tools.clock.sleep(wait),
                }
            }
        }
    }

    /// `kind` is "sink" or "source".
    fn set_default(&self, kind: &str, node: &str) {
        let name = Value::from(dict! {"name" => node}).dumps();
        for key in [format!("default.configured.audio.{kind}"), format!("default.audio.{kind}")] {
            if let Err(e) = self.run(&["pw-metadata", "0", &key, &name], Some(5.0)) {
                log::warn!("could not set {key}: {e}");
            }
        }
    }

    // ── one channel ─────────────────────────────────────────────────────────

    fn apply(&self, channel: &str, tone: Tone, target: Option<&str>) -> bool {
        self.try_apply(channel, tone, target)
            .inspect_err(|e| log::error!("could not apply the {channel} equalizer: {e}"))
            .is_ok()
    }

    /// The active preset with the saved macros.
    pub(crate) fn apply_saved(&self, channel: &str, target: Option<&str>) -> bool {
        self.apply(channel, self.saved_tone(channel), target)
    }

    /// Has the Mac's daemon read the equalizers again. Without one, or with
    /// its equalizer off, what is saved waits for it.
    fn reload_soft_eq(&self) {
        self.ask_daemon("Settings", "ReloadSoftEq", 10.0, &[]);
    }

    fn try_apply(&self, channel: &str, tone: Tone, target: Option<&str>) -> Result<(), String> {
        let env = self.env();
        if self.mac {
            self.generate(&env, channel, tone, target)?;
            self.reload_soft_eq();
            return Ok(());
        }
        let before = std::fs::read_to_string(env.eq_conf_path(channel)).ok();
        let after = self.generate(&env, channel, tone, target)?;
        if before.as_ref() == Some(&after) {
            if is_spatial(channel) {
                self.link_channels();
            }
            return Ok(());
        }
        if let Some(diff) = before.and_then(|b| diff_filter_conf(&b, &after, false)) {
            let node = input_node(channel);
            if self.tools.set_filter_controls(&node, &controls(diff)) {
                self.link(channel);
                return Ok(());
            }
            if !self.node_exists(&node) {
                log::warn!("{node} is not there: the new {channel} equalizer waits in its file");
                self.start_filter_chain(&env);
                self.link(channel);
                return Ok(());
            }
            log::warn!("{node} did not take the new values, restarting filter-chain");
        }

        let recorders = if channel == "micro" { self.recorders() } else { Vec::new() };
        let marker = reconfig_marker_path();
        self.tools.audio_reconfiguration(&marker, DEFAULT_RECONFIG_WINDOW_S, true, |_| {
            if !self.restart_filter_chain(15.0) {
                return Err("filter-chain could not be restarted".to_string());
            }
            let node = if channel == "micro" { MICRO_SOURCE.into() } else { input_node(channel) };
            if !self.wait_for_node(&node) {
                return Err(format!("{node} did not appear"));
            }
            if channel == "micro" {
                self.link_microphone();
                self.use_micro_source(&recorders);
            }
            if is_spatial(channel) {
                self.ask_daemon("Config", "RecreateLoopbackSingle", 120.0, &[channel.into()]);
            }
            Ok(())
        })?;
        if is_spatial(channel) {
            self.link_channels();
        }
        Ok(())
    }

    // ── all of them ─────────────────────────────────────────────────────────

    /// Every chain's input node with its file.
    fn chains(&self, env: &Env) -> Vec<(String, PathBuf)> {
        let equalizers = self.eq_channels(env).into_iter().chain(["micro"]);
        let equalizers = equalizers.map(|ch| (input_node(ch), env.eq_conf_path(ch)));
        let surround = env.spatial_channels().iter();
        equalizers.chain(surround.map(|ch| (hesuvi_input_node(ch), env.hesuvi_conf_path(ch)))).collect()
    }

    fn eq_channels(&self, env: &Env) -> Vec<&'static str> {
        let aux = env.aux_enabled.then_some("aux");
        ["game", "media"].into_iter().chain(aux).chain(["chat", "output"]).collect()
    }

    fn try_apply_all(self: &Arc<Self>) -> Result<(), String> {
        let env = self.env();
        if self.mac {
            for ch in ["game", "micro"] {
                self.generate(&env, ch, self.saved_tone(ch), None)?;
            }
            self.reload_soft_eq();
            return Ok(());
        }
        let read = |path: &PathBuf| std::fs::read_to_string(path).ok();
        let before: Vec<_> =
            self.chains(&env).into_iter().map(|(node, path)| (node, read(&path), path)).collect();
        for ch in self.eq_channels(&env).into_iter().chain(["micro"]) {
            self.generate(&env, ch, self.saved_tone(ch), None)?;
        }
        self.ask_daemon("Config", "RegenerateHesuvi", 120.0, &[]);

        // The values to set, None when one of the files needs a restart.
        let changed = before.iter().map(|(node, old, path)| (node, old, read(path)));
        let changed = changed.filter(|(_, old, new)| *old != new);
        let live: Option<Vec<_>> = changed
            .map(|(node, old, new)| Some((node, controls(diff_filter_conf(old.as_ref()?, &new?, true)?))))
            .collect();
        let set = |(node, controls): &(&String, Vec<(String, f64)>)| {
            controls.is_empty() || self.tools.set_filter_controls(node, controls)
        };
        if live.is_some_and(|l| l.iter().all(set)) {
            self.tell_daemon("Config", "ApplySpatialAudio", 120.0, vec![]);
            self.link_microphone();
            return Ok(());
        }
        let marker = reconfig_marker_path();
        self.tools.audio_reconfiguration(&marker, DEFAULT_RECONFIG_WINDOW_S, true, |_| {
            if !self.restart_filter_chain(15.0) {
                return Err("filter-chain could not be restarted".to_string());
            }
            for ch in ["game", "media", "chat"] {
                self.wait_for_node(&input_node(ch));
            }
            self.ask_daemon("Config", "RecreateLoopbacksGameMedia", 120.0, &[]);
            Ok(())
        })?;
        self.link_channels();
        self.link_microphone();
        Ok(())
    }

    pub(crate) fn apply_all(self: &Arc<Self>) -> bool {
        self.try_apply_all().inspect_err(|e| log::error!("could not apply the equalizers: {e}")).is_ok()
    }

    // ── Sonar or the headset's own ──────────────────────────────────────────

    /// "sonar" or "custom".
    pub fn eq_mode(&self) -> String {
        store::read_line(&self.config.join(".eq_mode")).unwrap_or_else(|| "custom".into())
    }

    /// Rewrites the commands in the device files that turn the headset's own
    /// equalizer on or off.
    pub(crate) fn switch_device_files(&self, sonar: bool) -> bool {
        const COMMANDS: [(&str, &str); 3] = [
            ("[0x06, 0x3b, 0x01]", "[0x06, 0x3b, 0x00]"),
            ("[0x06, 0x8d, 0x00]", "[0x06, 0x8d, 0x01]"),
            ("[0x06, 0x49, 0x00]", "[0x06, 0x49, 0x01]"),
        ];
        let switch = |text: String, (off, on): &(&str, &str)| {
            if sonar { text.replace(off, on) } else { text.replace(on, off) }
        };
        store::files_like(&self.config.join("devices"), ".yaml").iter().all(|path| {
            let result = std::fs::read_to_string(path).and_then(|text| {
                let new = COMMANDS.iter().fold(text.clone(), switch);
                if new == text { Ok(()) } else { store::write(path, &new) }
            });
            result.inspect_err(|e| log::error!("could not rewrite {}: {e}", path.display())).is_ok()
        })
    }

    /// Pins to a chain go to its channel: the chain comes and goes.
    fn repair_overrides(&self) {
        let path = self.tools.overrides_path();
        let Some(mut pins) = store::read_dict(&path) else { return };
        let mut changed = false;
        for target in pins.values_mut() {
            let channel = match target.as_str() {
                Some("effect_input.sonar-game-eq") => "Arctis_Game",
                Some("effect_input.sonar-chat-eq") => "Arctis_Chat",
                _ => continue,
            };
            *target = channel.into();
            changed = true;
        }
        if changed && let Err(e) = store::write(&path, &Value::from(pins).dumps_indent2()) {
            log::warn!("could not save the routing overrides: {e}");
        }
    }

    fn switch_mode(&self, new: &str, old: &str) -> bool {
        let sonar = new == "sonar";
        if !self.switch_device_files(sonar) {
            return false;
        }
        if sonar {
            self.env().ensure_sonar_eq_configs();
        }
        self.save(".eq_mode", new);
        if self.mac {
            // The daemon sends the headset its new commands.
            self.ask_daemon("Config", "ReloadConfigs", 30.0, &[]);
            self.reload_soft_eq();
            return true;
        }
        let recorders = if sonar { self.recorders() } else { Vec::new() };
        // Afterwards every application is back on its own channel.
        let window = 2.0 * DEFAULT_RECONFIG_WINDOW_S;
        let switched = self.tools.audio_reconfiguration(&reconfig_marker_path(), window, true, |_| {
            if !self.restart_filter_chain(20.0) {
                self.switch_device_files(old == "sonar");
                self.save(".eq_mode", old);
                return false;
            }
            self.tools.clock.sleep(1.5);
            self.ask_daemon("Config", "RecreateLoopbacksGameMedia", 120.0, &[]);
            for left in (1..=5).rev() {
                self.hub.publish("equalizer", dict! {"kind" => "toggle", "countdown" => left});
                self.tools.clock.sleep(1.0);
            }
            let game = if sonar { input_node("game") } else { "Arctis_Game".into() };
            if self.wait_for_node(&game) {
                self.set_default("sink", &game);
                if sonar && self.wait_for_node(MICRO_SOURCE) {
                    self.use_micro_source(&recorders);
                }
            }
            self.repair_overrides();
            true
        });
        if switched && (self.which)("notify-send").is_some() {
            let text = if sonar { "Sonar mode enabled" } else { "Custom EQ mode enabled" };
            let _ = self.run(&["notify-send", "-a", "Arctis EQ", "Arctis EQ", text], Some(5.0));
        }
        switched
    }
}

// ── calls ───────────────────────────────────────────────────────────────────

fn mode(ctx: &Arc<Ctx>, _: &Value) -> Answer {
    Ok(dict! {"mode" => ctx.eq_mode()}.into())
}

/// `{from, to}`, or false while it is still at it. "equalizer" events tell
/// how it goes: `{kind: "toggle", countdown}`, `{kind: "toggle-done", ok, mode}`.
fn mode_toggle(ctx: &Arc<Ctx>, _: &Value) -> Answer {
    if ctx.eq.toggling.swap(true, Ordering::SeqCst) {
        return Ok(false.into());
    }
    let old = ctx.eq_mode();
    let new = if old == "custom" { "sonar" } else { "custom" };
    let answer = dict! {"from" => &old, "to" => new};
    let ctx = ctx.clone();
    std::thread::spawn(move || {
        let ok = catch_unwind(AssertUnwindSafe(|| ctx.switch_mode(new, &old))).unwrap_or(false);
        ctx.eq.toggling.store(false, Ordering::SeqCst);
        let mode = if ok { new } else { &old };
        ctx.hub.publish("equalizer", dict! {"kind" => "toggle-done", "ok" => ok, "mode" => mode});
    });
    Ok(answer.into())
}

/// For headsets without an equalizer of their own.
fn force_sonar(ctx: &Arc<Ctx>, _: &Value) -> Answer {
    if ctx.eq_mode() != "sonar" {
        ctx.try_save(".eq_mode", "sonar")?;
    }
    Ok(true.into())
}

/// `{channel, bands, basses, voix, aigus}` -> whether it is applied
fn apply(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let channel = channel(a)?;
    let tone = Tone { bands: bands_arg(a)?, macros: macros_arg(a)? };
    let target = if channel == "output" { ctx.output_target() } else { None };
    Ok(ctx.apply(channel, tone, target.as_deref()).into())
}

fn apply_all(ctx: &Arc<Ctx>, _: &Value) -> Answer {
    Ok(ctx.apply_all().into())
}

fn done(ok: bool) -> Answer {
    Ok(if ok { dict! {"ok" => true} } else { dict! {"ok" => false, "error" => "apply failed"} }.into())
}

/// After a change of the profile.
fn apply_all_from_files(ctx: &Arc<Ctx>, _: &Value) -> Answer {
    done(ctx.apply_all())
}

/// `{channel, name}` -> `{ok, error?}`: a preset picked outside the
/// Equalizer page.
fn apply_preset(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let (channel, name) = named_channel(a)?;
    let failed = |e: String| Ok(dict! {"ok" => false, "error" => e}.into());
    let presets = ctx.presets(channel);
    let Some(preset) = presets.get(name) else {
        log::warn!("there is no preset {name:?} for {channel}");
        return failed("preset not found".into());
    };
    let bands = match store::read(&preset.path) {
        Ok(file) => bands_of(&file),
        Err(e) => return failed(e),
    };
    ctx.set_active_preset(channel, name);
    if spatial::of_channel(channel).is_some_and(|s| ctx.load_preset_tuning(s, channel, name)) {
        ctx.tell_daemon("Config", "ApplySpatialAudio", 120.0, vec![]);
    }
    done(ctx.apply(channel, Tone { bands, macros: ctx.macro_values(channel) }, None))
}

fn safe_mode(ctx: &Arc<Ctx>, _: &Value) -> Answer {
    Ok(ctx.safe_mode().into())
}

/// `{ok, armed}`: tries the chains again after a crash.
fn safe_mode_reset(ctx: &Arc<Ctx>, _: &Value) -> Answer {
    let ok = ctx.ask_daemon("Config", "ResetFilterChainSafeMode", 180.0, &[]);
    Ok(dict! {"ok" => ok, "armed" => ctx.safe_mode()}.into())
}

/// `{timeout}` -> how many streams went back to where they are pinned
fn reapply_overrides(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let timeout = a.get("timeout").as_f64().filter(|t| *t > 0.0).unwrap_or(6.0);
    Ok(ctx.tools.reapply_routing_overrides(timeout.min(60.0)).into())
}

pub(crate) const CALLS: &[Call] = &[
    Call::plain("equalizer.mode", mode),
    Call::plain("equalizer.mode.toggle", mode_toggle),
    Call::plain("equalizer.mode.force_sonar", force_sonar),
    Call::with_args("equalizer.apply", apply),
    Call::plain("equalizer.apply_all", apply_all),
    Call::plain("equalizer.apply_all_from_files", apply_all_from_files),
    Call::with_args("equalizer.apply_preset", apply_preset),
    Call::plain("equalizer.safemode", safe_mode),
    Call::plain("equalizer.safemode.reset", safe_mode_reset),
    Call::plain("equalizer.reapply_overrides", reapply_overrides),
];

#[cfg(test)]
mod tests;
