//! The DualSense's card: its speaker and its vibrations each have a level.
//! No application is put on it: WirePlumber would remember the controller as
//! where the application plays, also when it is gone.

use super::{Flags, apps};
use crate::{Answer, Ctx, lock, store};
use asm_base::{Dict, Value, dict, pyfmt};
use asm_pw::{
    GamepadLevel, NativeStream, Sink, SinkInput, gamepad_file_with, gamepad_levels, gamepad_sink, gamepad_volumes,
    parse_sinks,
};
use std::collections::HashSet;
use std::sync::Arc;

/// In `hidden_channels`, with the hidden cards of the channels.
const CARD: &str = "gamepad";

pub(super) fn is_shown(ctx: &Ctx) -> bool {
    !ctx.general().get("hidden_channels").as_list().unwrap_or_default().iter().any(|c| c.as_str() == Some(CARD))
}

/// What the card shows: `{name, parts: [{part, volume, muted}], apps}`.
pub(super) fn view(ctx: &Ctx, pad: &Sink, flags: &Flags, inputs: &[SinkInput], native: &[NativeStream]) -> Dict {
    let silent = flags.muted.contains(&pad.index);
    let part = |l: &GamepadLevel| {
        dict! {"part" => l.part.name(), "volume" => l.percent, "muted" => l.muted || silent}
    };
    let levels = gamepad_levels(pad, &ctx.tools.saved_gamepad_levels());
    let parts: Vec<Dict> = levels.iter().map(part).collect();
    let mut rows = apps::on_sinks(inputs, &[pad]);
    let shown: HashSet<&str> = inputs.iter().map(|si| si.prop("application.name")).collect();
    let native = apps::native(native, &shown, "", Some(&pad.name));
    rows.extend(native.filter(|(card, _)| *card == CARD).map(|(_, row)| row));
    dict! {"name" => super::description(pad), "parts" => parts, "apps" => rows}
}

/// `{part, volume}` or `{part, muted}`: a slider or a mute button of the card.
pub(super) fn set(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    // Both sliders write all the channels and the file.
    let _one_at_a_time = lock(&ctx.home_page.1);
    let json = ctx.pactl(&["--format=json", "list", "sinks"])?;
    let sinks = parse_sinks(&json).map_err(|e| e.to_string())?;
    let Some(pad) = gamepad_sink(&sinks) else { return Ok(Value::Null) };
    let silent = Flags::of(&json).muted.contains(&pad.index);
    let saved = ctx.tools.saved_gamepad_levels();
    let name = a.get("part").as_str().unwrap_or_default();
    let (mut set, others): (Vec<_>, Vec<_>) =
        gamepad_levels(pad, &saved).into_iter().partition(|l| l.part.name() == name);
    let Some(level) = set.first_mut() else { return Err(format!("the controller has no {name:?} now")) };
    if let Some(volume) = pyfmt::int_of(a.get("volume")) {
        level.percent = volume.clamp(0, 100);
    }
    let muted = a.get("muted").as_bool();
    if let Some(muted) = muted {
        level.muted = muted;
    }
    // The desktop muted all of it: hearing one part again is not the others.
    let unmute = silent && muted == Some(false);
    if unmute {
        set.extend(others.into_iter().map(|l| GamepadLevel { muted: true, ..l }));
    }
    let done = ctx.tools.set_sink_volumes(pad, &gamepad_volumes(pad, &set)).map_err(|e| e.to_string());
    let done = done.and_then(|()| match unmute {
        true => ctx.pactl(&["set-sink-mute", &pad.index.to_string(), "0"]).map(drop),
        false => Ok(()),
    });
    done.inspect_err(|e| log::warn!("could not set the controller's {name}: {e}"))?;
    let path = ctx.tools.gamepad_file();
    let text = Value::from(gamepad_file_with(saved, &set)).dumps();
    store::write(&path, &text).map_err(|e| crate::os_error(&e, &path))?;
    Ok(Value::Null)
}
