//! Asking the daemon over D-Bus.

use crate::cli::{Cli, json_error};
use asm_base::{Value, dict, pyfmt};
use asm_bugreport::os_error;
use std::time::Duration;
use zbus::Error;
use zbus::blocking::connection::Builder;

const NAME: &str = "name.giacomofurlan.ArctisManager.Next";

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum BusError {
    Timeout,
    Failed(String),
}

/// Calls `member` of the daemon's "Status" or "Settings"; it answers with
/// one text.
pub fn call(object: &str, member: &str, seconds: f64) -> Result<String, BusError> {
    let call = || {
        let bus = Builder::session()?.method_timeout(Duration::from_secs_f64(seconds)).build()?;
        let path = format!("/{}/{object}", NAME.replace('.', "/"));
        let interface = format!("{NAME}.{object}");
        let reply = bus.call_method(Some(NAME), path, Some(interface), member, &())?;
        reply.body().deserialize::<String>()
    };
    call().map_err(|e| match e {
        Error::InputOutput(e) if e.kind() == std::io::ErrorKind::TimedOut => BusError::Timeout,
        Error::InputOutput(e) => BusError::Failed(os_error(&e)),
        Error::MethodError(name, None, _) => BusError::Failed(name.to_string()),
        Error::MethodError(_, Some(message), _) => BusError::Failed(pyfmt::repr_strs(&[message])),
        e => BusError::Failed(e.to_string()),
    })
}

/// Whether the daemon took the setting.
pub fn set(name: &str, json: &str) -> bool {
    let call = || {
        let bus = Builder::session()?.method_timeout(Duration::from_secs(3)).build()?;
        let path = format!("/{}/Settings", NAME.replace('.', "/"));
        let interface = format!("{NAME}.Settings");
        let reply = bus.call_method(Some(NAME), path, Some(interface), "SetSetting", &(name, json))?;
        reply.body().deserialize::<bool>()
    };
    call().unwrap_or(false)
}

impl Cli {
    /// What a method of the settings answers, `{"ok": false, "error": …}`
    /// when it could not be asked.
    pub fn ask_settings(&self, member: &str, seconds: f64) -> Value {
        let error = match (self.bus)("Settings", member, seconds) {
            Ok(reply) => match Value::loads(&reply) {
                Ok(value) => return value,
                Err(e) => format!("dbus_error: {}", json_error(&reply, &e)),
            },
            Err(BusError::Timeout) => "dbus_timeout (is asm-daemon running?)".into(),
            Err(BusError::Failed(why)) => format!("dbus_error: {why}"),
        };
        Value::Dict(dict! { "ok" => false, "error" => error })
    }
}
