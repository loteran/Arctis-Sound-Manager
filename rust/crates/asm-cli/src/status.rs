//! The state of the headset, for people and for status bars.

use crate::cli::Cli;
use asm_base::{Dict, Value, dict, pyfmt};
use asm_videorouter::{HeadsetPower, power_in_status};

impl Cli {
    /// Asks the daemon; None when it does not answer.
    fn ask(&self, object: &str, member: &str) -> Option<Value> {
        let reply = (self.bus)(object, member, 2.0).ok()?;
        Value::loads(&reply).ok().filter(|v| !v.is_null())
    }

    pub fn status(&self, json: bool) -> i32 {
        let status = self.ask("Status", "GetStatus");
        let channels = self.channels_by_name().ok();
        let settings = status.as_ref().and_then(|_| self.ask("Settings", "GetSettings")).unwrap_or_default();
        let text = |key| settings.as_dict().and_then(|s| s.get(key)).cloned().unwrap_or("".into());
        let device = settings.get("device_name").truthy().then(|| {
            dict! {
                "name" => text("device_name"),
                "vendor_id" => text("vendor_id"),
                "product_id" => text("product_id"),
            }
        });
        let power = match status.as_ref().map(power_in_status) {
            Some(HeadsetPower::On) => "on",
            Some(HeadsetPower::Off) => "off",
            _ => "unknown",
        };
        let mut values = Dict::new();
        let categories = status.as_ref().and_then(Value::as_dict).into_iter().flat_map(|s| s.values());
        for (name, entry) in categories.filter_map(Value::as_dict).flatten() {
            if let Some(value) = entry.as_dict().and_then(|e| e.get("value")) {
                values.insert(name.clone(), value.clone());
            }
        }

        if json {
            let channel = |(name, channel): (&str, Option<_>)| {
                let state = match channel {
                    None => dict! { "present" => false },
                    Some(c) => {
                        let c: crate::volume::Channel = c;
                        dict! { "present" => true, "volume" => c.percent(), "muted" => c.muted }
                    }
                };
                (name.to_string(), Value::Dict(state))
            };
            let channels = channels.map(|all| Value::Dict(all.into_iter().map(channel).collect()));
            let report = dict! {
                "schema" => 1,
                "daemon" => status.is_some(),
                "device" => device.map_or(Value::Null, Value::Dict),
                "power" => power,
                "status" => Value::Dict(values),
                "channels" => channels.unwrap_or_default(),
            };
            self.say(Value::Dict(report).dumps());
            return i32::from(status.is_none());
        }
        if status.is_none() {
            self.say("asm-daemon: not running");
            return 1;
        }
        let name = device.map_or("none detected".into(), |d| pyfmt::str(&d["name"]));
        self.say(format!("device  {name}\npower   {power}"));
        for (name, value) in values.iter().filter(|(name, _)| *name != "headset_power_status") {
            self.say(format!("  {name}: {}", pyfmt::str(value)));
        }
        let Some(channels) = channels else {
            self.say("channels: PipeWire unreachable");
            return 0;
        };
        for (name, channel) in channels {
            self.say(match channel {
                None => format!("{name:6}  absent"),
                Some(c) => format!("{name:6}  {:>3}%{}", c.percent(), if c.muted { "  muted" } else { "" }),
            });
        }
        0
    }
}
