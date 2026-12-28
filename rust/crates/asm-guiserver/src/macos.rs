//! What only the Mac's pages call: the equalizer the daemon runs on the Mac's
//! sound, and the daemon itself, which no service manager looks after.

use crate::{Answer, Call, Ctx};
use asm_base::{Value, dict};
use asm_macos::coreaudio::{AudioSystem, CoreAudio, Side};
use asm_macos::softeq::Config;
use asm_macos::{routing, service};
use std::sync::Arc;

/// The devices of a picker, the chosen one also while it is away.
fn devices(ca: &dyn AudioSystem, side: Side, wanted: &str) -> Vec<Value> {
    let devices = routing::choices(ca, side);
    let away = (!wanted.is_empty() && routing::pick(&devices, side, wanted).is_none_or(|d| !is(d, wanted)))
        .then(|| dict! {"id" => wanted, "name" => wanted}.into());
    let found = devices.iter().map(|d| {
        // The setting as it was written stays the one selected.
        let id = if is(d, wanted) { wanted } else { d.uid.as_str() };
        dict! {"id" => id, "name" => &d.name}.into()
    });
    found.chain(away).collect()
}

fn is(d: &asm_macos::coreaudio::AudioDevice, wanted: &str) -> bool {
    d.uid == wanted || d.name == wanted
}

fn view(ctx: &Ctx, status: Answer) -> Value {
    let config = Config::load(&ctx.config);
    dict! {
        "outputs" => devices(&CoreAudio, Side::Output, &config.output_device),
        "inputs" => devices(&CoreAudio, Side::Input, &config.mic_input_device),
        "config" => config.to_dict(),
        "status" => status.unwrap_or_else(|_| dict! {"available" => false}.into()),
    }
    .into()
}

/// `{config, outputs, inputs, status}`
fn soft_eq(ctx: &Arc<Ctx>, _: &Value) -> Answer {
    Ok(view(ctx, ctx.daemon.json("Settings", "GetSoftEqStatus", 5.0, &[])))
}

/// `{enabled, output_device, mic_enabled, mic_input_device, surround}`, those
/// that change -> as "softeq.get" has it
fn set_soft_eq(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let mut c = Config::load(&ctx.config);
    for (key, field) in [
        ("enabled", &mut c.enabled),
        ("mic_enabled", &mut c.mic_enabled),
        ("surround", &mut c.surround),
    ] {
        if let Value::Bool(on) = a.get(key) {
            *field = *on;
        }
    }
    for (key, field) in [("output_device", &mut c.output_device), ("mic_input_device", &mut c.mic_input_device)] {
        if let Some(device) = a.get(key).as_str() {
            *field = device.into();
        }
    }
    c.save(&ctx.config).map_err(|e| e.to_string())?;
    Ok(view(ctx, ctx.daemon.json("Settings", "ReloadSoftEq", 15.0, &[])))
}

/// Whether the daemon runs older code than what is installed.
fn stale(ctx: &Arc<Ctx>, _: &Value) -> Answer {
    let settings = ctx.daemon.json("Settings", "GetSettings", 5.0, &[]).unwrap_or_default();
    Ok(service::daemon_is_stale(&settings).into())
}

fn restart(_: &Arc<Ctx>, _: &Value) -> Answer {
    Ok(service::restart_daemon().into())
}

pub(crate) const CALLS: &[Call] = &[
    Call::plain("softeq.get", soft_eq),
    Call::with_args("softeq.set", set_soft_eq),
    Call::plain("daemon.stale", stale),
    Call::plain("daemon.restart", restart),
];

#[cfg(test)]
mod tests {
    use super::*;
    use crate::testing;
    use asm_base::Dict;

    #[test]
    fn soft_eq_settings() {
        let t = testing::mac();
        let r = t.call("softeq.get", Dict::new()).unwrap();
        assert_eq!(r.get("status").get("available"), &Value::Bool(false), "no daemon");
        t.daemon.answers.lock().unwrap().insert("Settings.ReloadSoftEq".into(), Ok(r#"{"running": true}"#.into()));
        let r = t.call("softeq.set", dict! {"enabled" => true, "output_device" => "Gone", "x" => 1}).unwrap();
        assert!(r.get("status").get("running").truthy() && r.get("config").get("enabled").truthy());
        assert!(!r.get("config").get("mic_enabled").truthy());
        let outputs = r.get("outputs").as_list().unwrap();
        assert_eq!(outputs.last().unwrap().get("id").as_str(), Some("Gone"));
        assert!(Config::load(&t.ctx.config).enabled);
    }

    #[test]
    fn equalizers_go_to_the_daemon() {
        let t = testing::mac();
        let args = dict! {"channel" => "game", "bands" => Vec::<Value>::new(), "basses" => 3.0};
        assert_eq!(t.call("equalizer.apply", args).unwrap(), true.into());
        assert!(t.config("sonar_eq_state_game.json").contains("3.0"));
        assert_eq!(t.call("equalizer.apply_all", Dict::new()).unwrap(), true.into());
        let calls = t.daemon.calls.lock().unwrap();
        let names: Vec<_> = calls.iter().map(|c| c.0.as_str()).collect();
        assert_eq!(names, ["Settings.ReloadSoftEq"; 2]);
        assert!(t.runner.commands().iter().all(|c| !c.contains("systemctl")));
    }

    #[test]
    fn files_are_picked_in_the_macs_panel() {
        let t = testing::mac();
        t.runner.on("/usr/bin/osascript", 0, "/x/y.ini\n");
        let args = dict! {"mode" => "save", "title" => "T", "path" => "~/a.ini", "filter" => "F (*.ini)"};
        assert_eq!(t.call("settings.pick_file", args.clone()).unwrap().get("path").as_str(), Some("/x/y.ini"));
        assert!(t.runner.commands()[0].ends_with(&format!("T {} a.ini ini", t.ctx.home.display())));
    }
}
