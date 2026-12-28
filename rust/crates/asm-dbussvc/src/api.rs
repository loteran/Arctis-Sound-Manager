//! What is on the bus: objects, methods, introspection, and which method
//! does what.

use crate::{Daemon, settings};
use asm_base::Value;
use asm_base::activity::{self, Kind};
use std::fmt::Write;
use std::sync::Arc;
use zbus::message::Message;
use zbus::zvariant::{DynamicDeserialize, DynamicType};

pub const BUS_NAME: &str = "name.giacomofurlan.ArctisManager.Next";
pub const SIGNAL_STATUS: &str = "StatusChanged";
pub const SIGNAL_HEALTH: &str = "HealthChanged";

const INTROSPECTABLE: &str = "org.freedesktop.DBus.Introspectable";
const PEER: &str = "org.freedesktop.DBus.Peer";

pub struct Object {
    pub path: &'static str,
    pub interface: &'static str,
    /// (name, arguments, result)
    methods: &'static [(&'static str, &'static str, &'static str)],
    /// Each has one text.
    signals: &'static [&'static str],
}

pub const STATUS: Object = Object {
    path: "/name/giacomofurlan/ArctisManager/Next/Status",
    interface: "name.giacomofurlan.ArctisManager.Next.Status",
    methods: &[("GetChatMix", "", "s"), ("GetHealth", "", "s"), ("GetStatus", "", "s"), ("GetWatchSummary", "", "s"), ("RepairAudio", "", "s")],
    signals: &[SIGNAL_STATUS, SIGNAL_HEALTH],
};

const SETTINGS: Object = Object {
    path: "/name/giacomofurlan/ArctisManager/Next/Settings",
    interface: "name.giacomofurlan.ArctisManager.Next.Settings",
    methods: &[
        ("GetEqBands", "", "s"),
        ("GetListOptions", "s", "s"),
        ("GetSettings", "", "s"),
        #[cfg(target_os = "macos")]
        ("GetSoftEqStatus", "", "s"),
        ("ProbeDevice", "", "s"),
        ("ReadHardwareEq", "", "s"),
        #[cfg(target_os = "macos")]
        ("ReloadSoftEq", "", "s"),
        ("RestoreDeviceSetting", "ss", "b"),
        ("SendEqCommand", "s", "b"),
        ("SetSetting", "ss", "b"),
        ("SetWeatherSettings", "bss", "s"),
        ("ShowSplash", "", "b"),
    ],
    signals: &[],
};

const CONFIG: Object = Object {
    path: "/name/giacomofurlan/ArctisManager/Next/Config",
    interface: "name.giacomofurlan.ArctisManager.Next.Config",
    methods: &[
        ("ApplyChannelOutputs", "", "b"),
        ("ApplySpatialAudio", "", "b"),
        ("RecreateLoopbackSingle", "s", "b"),
        ("RecreateLoopbacks", "", "b"),
        ("RecreateLoopbacksGameMedia", "", "b"),
        ("RegenerateHesuvi", "", "b"),
        ("ReloadConfigs", "", "b"),
        ("ResetFilterChainSafeMode", "", "b"),
    ],
    signals: &[],
};

pub const OBJECTS: [Object; 3] = [STATUS, SETTINGS, CONFIG];

impl Object {
    fn introspect(&self) -> String {
        let mut x = String::from(concat!(
            "<!DOCTYPE node PUBLIC \"-//freedesktop//DTD D-BUS Object Introspection 1.0//EN\"\n",
            "\t \"http://www.freedesktop.org/standards/dbus/1.0/introspect.dtd\">",
        ));
        let _ = write!(
            x,
            r#"<node name="{}"><interface name="{INTROSPECTABLE}"><method name="Introspect"><arg name="out" type="s" direction="out"></arg></method></interface><interface name="{}">"#,
            self.path, self.interface
        );
        for (name, args, result) in self.methods {
            let _ = write!(x, r#"<method name="{name}">"#);
            // Only basic types: one letter each.
            for (types, direction) in [(args, "in"), (result, "out")] {
                for t in types.chars() {
                    let _ = write!(x, r#"<arg type="{t}" direction="{direction}"></arg>"#);
                }
            }
            x.push_str("</method>");
        }
        for name in self.signals {
            let _ = write!(x, r#"<signal name="{name}"><arg name="payload" type="s"></arg></signal>"#);
        }
        let _ = write!(
            x,
            r#"</interface><interface name="{PEER}"><method name="Ping"></method><method name="GetMachineId"><arg name="machine_uuid" type="s" direction="out"></arg></method></interface></node>"#
        );
        x
    }
}

/// The objects below `path`, for a browser of the bus.
fn introspect_parent(objects: &[Object], path: &str) -> String {
    let base = if path == "/" { "/".to_string() } else { format!("{path}/") };
    let mut children: Vec<&str> =
        objects.iter().filter_map(|o| o.path.strip_prefix(&base)?.split('/').next()).collect();
    children.dedup();
    let children: String = children.iter().map(|c| format!("\n\t<node name=\"{c}\"/>")).collect();
    format!("<node>{children}\n</node>")
}

pub enum Reply {
    Text(String),
    Flag(bool),
    Nothing,
}

pub struct Failure {
    pub name: &'static str,
    pub message: String,
}

fn failure(name: &'static str, message: String) -> Failure {
    Failure { name, message }
}

fn unknown_method(name: &str) -> Failure {
    failure("org.freedesktop.DBus.Error.UnknownMethod", format!("Unknown / invalid method '{name}'"))
}

fn args<T: for<'d> DynamicDeserialize<'d> + DynamicType>(m: &Message) -> Result<T, Failure> {
    m.body().deserialize().map_err(|_| {
        failure("org.freedesktop.DBus.Error.InvalidArgs", "Invalid type / number of args".into())
    })
}

fn no_args(m: &Message) -> Result<(), Failure> {
    args::<()>(m)
}

pub fn call(d: &Arc<dyn Daemon>, objects: &[Object], m: &Message) -> Result<Reply, Failure> {
    let header = m.header();
    let member = header.member().map(|n| n.as_str()).unwrap_or_default();
    let path = header.path().map(|p| p.as_str()).unwrap_or_default();
    let interface = header.interface().map(|i| i.as_str());

    if interface == Some(PEER) {
        return match member {
            "Ping" => Ok(Reply::Nothing),
            "GetMachineId" => {
                let id = std::fs::read_to_string("/etc/machine-id");
                Ok(Reply::Text(id.unwrap_or_default().trim().into()))
            }
            _ => Err(unknown_method(member)),
        };
    }
    let object = objects.iter().find(|o| o.path == path);
    if member == "Introspect" && interface.is_none_or(|i| i == INTROSPECTABLE) {
        no_args(m)?;
        return Ok(Reply::Text(object.map_or_else(|| introspect_parent(objects, path), Object::introspect)));
    }
    // Every path can be introspected; nothing else is on one without an object.
    if let Some(i) = interface.filter(|i| *i != INTROSPECTABLE && object.is_none_or(|o| o.interface != *i)) {
        return Err(failure(
            "org.freedesktop.DBus.Error.UnknownInterface",
            format!("Object does not implement the interface '{i}'"),
        ));
    }
    let methods = object.filter(|_| interface != Some(INTROSPECTABLE)).map_or(&[][..], |o| o.methods);
    let Some((_, takes, _)) = methods.iter().find(|(name, ..)| *name == member) else {
        return Err(unknown_method(member));
    };
    if takes.is_empty() {
        no_args(m)?;
    }
    run(d, member, m)
}

fn run(d: &Arc<dyn Daemon>, member: &str, m: &Message) -> Result<Reply, Failure> {
    // Asking explains nothing.
    if !member.starts_with("Get") {
        activity::note(Kind::User, format!("dbus:{member}"));
    }
    match member {
        "GetWatchSummary" => Ok(Reply::Text(d.watch_summary())),
        "GetStatus" => Ok(Reply::Text(d.status_json())),
        "GetChatMix" => Ok(Reply::Text(d.chat_mix_json())),
        "GetHealth" => {
            d.health_seen();
            Ok(Reply::Text(d.health_json()))
        }
        "RepairAudio" => Ok(Reply::Text(d.repair_audio())),

        "GetSettings" => Ok(Reply::Text(settings::all(d.as_ref()))),
        "GetSoftEqStatus" => Ok(Reply::Text(Value::from(d.soft_eq(false)).dumps())),
        "ReloadSoftEq" => Ok(Reply::Text(Value::from(d.soft_eq(true)).dumps())),
        "GetEqBands" => Ok(Reply::Text(settings::eq_bands())),
        "GetListOptions" => Ok(Reply::Text(settings::list_options(d.as_ref(), &args::<String>(m)?))),
        "ReadHardwareEq" => Ok(Reply::Text(settings::read_hardware_eq(d.as_ref()))),
        "ProbeDevice" => Ok(Reply::Text(settings::probe_device(d.as_ref()))),
        "SendEqCommand" => Ok(Reply::Flag(settings::send_eq(d.as_ref(), &args::<String>(m)?))),
        "ShowSplash" => Ok(Reply::Flag(d.show_splash())),
        "SetSetting" => {
            let (name, value) = args::<(String, String)>(m)?;
            Ok(Reply::Flag(settings::set(d, &name, &value)))
        }
        "RestoreDeviceSetting" => {
            let (name, request) = args::<(String, String)>(m)?;
            Ok(Reply::Flag(settings::restore_device(d.as_ref(), &name, &request)))
        }
        "SetWeatherSettings" => {
            let (enabled, location, units) = args::<(bool, String, String)>(m)?;
            Ok(Reply::Text(settings::set_weather(d, enabled, &location, &units)))
        }

        "RegenerateHesuvi" => Ok(Reply::Flag(d.regenerate_hesuvi())),
        _ => order(d, member, m).map(|()| Reply::Flag(true)),
    }
}

/// The methods that always answer true.
fn order(d: &Arc<dyn Daemon>, member: &str, m: &Message) -> Result<(), Failure> {
    match member {
        "ReloadConfigs" => d.reload_configs(),
        "ApplyChannelOutputs" => d.apply_channel_outputs(),
        "RecreateLoopbacks" => d.recreate_loopbacks(),
        "RecreateLoopbacksGameMedia" => d.recreate_game_media(),
        "RecreateLoopbackSingle" => d.recreate_single(&args::<String>(m)?),
        "ResetFilterChainSafeMode" => d.reset_filter_chain_safe_mode(),
        "ApplySpatialAudio" => d.apply_spatial_audio(),
        _ => return Err(unknown_method(member)),
    }
    Ok(())
}
