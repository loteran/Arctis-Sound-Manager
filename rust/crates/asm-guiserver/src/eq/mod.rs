//! The Equalizer page.

pub(crate) mod apply;
pub(crate) mod boost;
pub(crate) mod presets;
pub(crate) mod share;
pub(crate) mod spatial;

use crate::{Answer, Call, Ctx, os_error, outputs, store};
use asm_base::{Value, dict};
use std::path::PathBuf;
use std::sync::Arc;

const CHANNELS: [&str; 6] = ["game", "media", "aux", "chat", "micro", "output"];

fn text<'a>(a: &'a Value, key: &str) -> &'a str {
    a.get(key).as_str().unwrap_or_default()
}

/// The channel of a call. It becomes a part of file names.
fn channel(a: &Value) -> Result<&str, String> {
    let channel = text(a, "channel");
    CHANNELS.contains(&channel).then_some(channel).ok_or_else(|| format!("unknown channel {channel}"))
}

fn named_channel(a: &Value) -> Result<(&str, &str), String> {
    Ok((channel(a)?, text(a, "name")))
}

/// A number of a call, 0 when it is not given.
fn number(v: &Value) -> Result<f64, String> {
    if v.is_null() { Ok(0.0) } else { v.as_f64().ok_or_else(|| "want a number".into()) }
}

impl Ctx {
    /// Writes one of our files.
    fn try_save(&self, name: &str, text: &str) -> Result<(), String> {
        let path = self.config.join(name);
        store::write(&path, text).map_err(|e| os_error(&e, &path))
    }

    /// The same where a failure is not worth stopping for.
    fn save(&self, name: &str, text: &str) {
        if let Err(e) = self.try_save(name, text) {
            log::warn!("could not save: {e}");
        }
    }

    fn game_presets_file(&self) -> PathBuf {
        self.xdg_config.join("arctis_manager/game_presets.json")
    }

    /// Whether filter-chain runs without our chains, after it kept crashing.
    fn safe_mode(&self) -> bool {
        self.config.join("filter_chain_safe_mode.json").exists()
    }
}

/// Everything the Sonar side shows at first.
fn init(ctx: &Arc<Ctx>, _: &Value) -> Answer {
    ctx.init_tunings();
    ctx.init_output_target();
    let guard = asm_streamguard::GuardConfig::load(&asm_streamguard::config_file(&ctx.home));
    let plugins = ctx.plugins();
    Ok(dict! {
        "channels" => ctx.channel_states(),
        "guard" => guard.to_dict(),
        "auto_game_preset" => asm_gamepresets::Config::load(&ctx.game_presets_file()).enabled,
        "safe_mode" => ctx.safe_mode(),
        "has_spatial" => true,
        "micro_conf_exists" => ctx.env().micro_conf_path().exists(),
        "plugins" => dict! {
            "rnnoise" => plugins.find_ladspa_plugin("librnnoise*.so").is_some(),
            "deepfilter" => plugins.find_best_deep_filter().is_some(),
            "deepfilter_asset" => asm_sysdeps::System::new().deep_filter_asset().is_some(),
        },
    }
    .into())
}

fn install_deep_filter(_: &Arc<Ctx>, _: &Value) -> Answer {
    let path = asm_sysdeps::System::new().ensure_deep_filter();
    let path = path.inspect_err(|e| log::warn!("DeepFilterNet: {e}")).unwrap_or_default();
    Ok(dict! {"ok" => !path.is_empty(), "path" => path}.into())
}

// ── the output pickers ──────────────────────────────────────────────────────

impl Ctx {
    /// The device in the settings, or the first there is.
    fn init_output_target(&self) {
        let setting = self.general().get_str("external_output_device");
        let sinks = self.tools.pulse_sinks().unwrap_or_default();
        let target = if setting.is_empty() {
            sinks.iter().find(|s| asm_pw::is_external_output_sink(s, false))
        } else {
            outputs::named(&sinks, &setting)
        };
        if let Some(target) = target {
            self.set_output_target(&target.name);
        }
    }
}

/// `{physical_out}` -> `{output, channels, schedule_output_apply}`
fn outputs_refresh(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let sinks = ctx.tools.pulse_sinks().unwrap_or_default();
    if let Some(id) = ctx.refresh_outputs(&sinks, a.get("physical_out").as_str()) {
        ctx.move_output(&id);
    }
    Ok(dict! {
        "output" => ctx.output_view(),
        "channels" => ctx.channel_output_views(),
        "schedule_output_apply" => ctx.take_output_rebuild(),
    }
    .into())
}

/// `{id}` for the Output channel -> `{output, schedule_output_apply}`
fn outputs_pick(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let id = text(a, "id");
    if id.is_empty() {
        return Ok(dict! {"schedule_output_apply" => false}.into());
    }
    ctx.output_picked(id);
    let setting = outputs::canonical_id(&ctx.tools.pulse_sinks().unwrap_or_default(), id);
    ctx.ask_daemon(
        "Settings",
        "SetSetting",
        30.0,
        &["external_output_device".into(), Value::from(setting).dumps().into()],
    );
    ctx.set_output_target(id);
    ctx.move_output(id);
    let rebuild = ctx.take_output_rebuild();
    Ok(dict! {"output" => ctx.output_view(), "schedule_output_apply" => rebuild}.into())
}

/// `{channel, id}`
fn outputs_channel(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    ctx.set_channel_output(channel(a)?, text(a, "id")).map_err(|e| e.to_string())?;
    ctx.tell_daemon("Config", "ApplyChannelOutputs", 60.0, vec![]);
    Ok(true.into())
}

pub(crate) const CALLS: &[Call] = &[
    Call::plain("equalizer.sonar.init", init),
    Call::plain("equalizer.micro.install_deepfilter", install_deep_filter),
    Call::plain("equalizer.outputs.refresh", outputs_refresh),
    Call::with_args("equalizer.outputs.pick", outputs_pick),
    Call::with_args("equalizer.outputs.channel", outputs_channel),
];
