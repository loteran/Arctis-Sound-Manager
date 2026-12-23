//! The daemon's D-Bus API, and its signals passed on to the pages.

use crate::{Answer, Ctx, lock};
use asm_base::{Dict, Value, dict};
use futures_lite::future;
use std::sync::{Arc, Mutex};
use std::time::Duration;
use zbus::blocking::{Connection, MessageIterator, fdo::DBusProxy};
use zbus::message::Type;
use zbus::zvariant::{self, Structure, StructureBuilder};
use zbus::{MatchRule, fdo};

pub(crate) const BUS_NAME: &str = "name.giacomofurlan.ArctisManager.Next";
const BASE_PATH: &str = "/name/giacomofurlan/ArctisManager/Next";

/// What asks the daemon; replaced in tests. (interface, method, seconds,
/// arguments) -> the first value of the reply.
pub(crate) trait Daemon: Send + Sync {
    fn call(&self, iface: &str, method: &str, timeout: f64, args: &[Value]) -> Answer;
}

impl dyn Daemon {
    /// [`Daemon::call`] for the methods that return JSON as text.
    pub fn json(&self, iface: &str, method: &str, timeout: f64, args: &[Value]) -> Answer {
        match self.call(iface, method, timeout, args)? {
            Value::Str(s) => {
                Value::loads(&s).map_err(|e| format!("{iface}.{method}: bad JSON reply: {e}"))
            }
            v => Ok(v),
        }
    }
}

impl Ctx {
    /// Stores a setting through the daemon, for a page that shows how it went.
    pub fn set_setting(&self, name: &str, value: &Value) -> Result<(), String> {
        match self.daemon.call("Settings", "SetSetting", 5.0, &[name.into(), value.dumps().into()])? {
            Value::Bool(false) => Err(format!("the service refused {name}")),
            _ => Ok(()),
        }
    }

    /// The same in the background, one after the other.
    pub fn change_settings(self: &Arc<Self>, settings: Vec<(String, Value)>) {
        if settings.is_empty() {
            return;
        }
        self.in_background(move |ctx| {
            for (name, value) in settings {
                ctx.ask_daemon("Settings", "SetSetting", 5.0, &[name.into(), value.dumps().into()]);
            }
        });
    }

    /// Whether the daemon did it; the log says why not.
    pub fn ask_daemon(&self, iface: &str, method: &str, timeout: f64, args: &[Value]) -> bool {
        let answer = self.daemon.call(iface, method, timeout, args);
        answer.inspect_err(|e| log::warn!("{iface}.{method}: {e}")).is_ok()
    }

    /// The same in the background.
    pub fn tell_daemon(
        self: &Arc<Self>, iface: &'static str, method: &'static str, timeout: f64, args: Vec<Value>,
    ) {
        self.in_background(move |ctx| {
            ctx.ask_daemon(iface, method, timeout, &args);
        });
    }

    fn in_background(self: &Arc<Self>, f: impl FnOnce(&Ctx) + Send + 'static) {
        let ctx = self.clone();
        let mut running = lock(&self.background);
        running.retain(|t| !t.is_finished());
        running.push(std::thread::spawn(move || f(&ctx)));
    }

    /// Waits for what calls left running in the background.
    pub fn finish(&self) {
        for thread in std::mem::take(&mut *lock(&self.background)) {
            let _ = thread.join();
        }
    }
}

/// Over the session bus, connected at the first call and again when the
/// connection was lost.
#[derive(Default)]
pub(crate) struct SessionBus(Mutex<Option<Connection>>);

impl SessionBus {
    fn connection(&self) -> Result<Connection, String> {
        if let Some(c) = lock(&self.0).as_ref() {
            return Ok(c.clone());
        }
        // Not under the lock: the bus may take its time.
        let c = Connection::session().map_err(|e| e.to_string())?;
        *lock(&self.0) = Some(c.clone());
        Ok(c)
    }
}

/// A Go-like duration: "5s", "1m5s", "500ms".
fn duration(seconds: f64) -> String {
    match seconds {
        s if s < 1.0 => format!("{}ms", s * 1000.0),
        s if s < 60.0 => format!("{s}s"),
        s => format!("{}m{}s", (s / 60.0).floor(), s % 60.0),
    }
}

/// The API takes text, booleans, 32-bit integers and lists of those.
fn argument(v: &Value) -> Result<zvariant::Value<'static>, String> {
    let int = |v: &Value| match v {
        Value::Int(i) => i32::try_from(*i).ok(),
        Value::Float(f) if *f == f64::from(*f as i32) => Some(*f as i32),
        _ => None,
    };
    if let Some(i) = int(v) {
        return Ok(i.into());
    }
    Ok(match v {
        Value::Bool(b) => (*b).into(),
        Value::Float(f) => (*f).into(),
        Value::Int(i) => (*i).into(),
        Value::Str(s) => s.clone().into(),
        Value::List(l) => {
            let ints: Option<Vec<i32>> = l.iter().map(int).collect();
            ints.ok_or("a list may hold integers only")?.into()
        }
        _ => return Err("an argument that D-Bus cannot carry".into()),
    })
}

fn from_dbus(v: &zvariant::Value) -> Value {
    use zvariant::Value as D;
    match v {
        D::Bool(b) => (*b).into(),
        D::U8(i) => (*i).into(),
        D::I16(i) => (*i).into(),
        D::U16(i) => (*i).into(),
        D::I32(i) => (*i).into(),
        D::U32(i) => (*i).into(),
        D::I64(i) => (*i).into(),
        D::U64(i) => (*i as i64).into(),
        D::F64(f) => (*f).into(),
        D::Str(s) => s.as_str().into(),
        D::ObjectPath(p) => p.as_str().into(),
        D::Value(v) => from_dbus(v),
        D::Array(a) => Value::List(a.iter().map(from_dbus).collect()),
        D::Structure(s) => Value::List(s.fields().iter().map(from_dbus).collect()),
        D::Dict(d) => {
            let text = |v: &D| match from_dbus(v) {
                Value::Str(s) => s,
                other => other.dumps(),
            };
            Value::Dict(d.iter().map(|(k, v)| (text(k), from_dbus(v))).collect::<Dict>())
        }
        _ => Value::Null,
    }
}

fn first_value(message: &zbus::Message) -> Result<Value, String> {
    let body = message.body();
    if body.signature() == &zvariant::Signature::Unit {
        return Ok(Value::Null);
    }
    let fields: Structure = body.deserialize().map_err(|e| e.to_string())?;
    Ok(fields.fields().first().map_or(Value::Null, from_dbus))
}

impl Daemon for SessionBus {
    fn call(&self, iface: &str, method: &str, timeout: f64, args: &[Value]) -> Answer {
        let conn = self.connection()?;
        let mut body = StructureBuilder::new();
        for a in args {
            body.push_value(argument(a)?);
        }
        let path = format!("{BASE_PATH}/{iface}");
        let interface = format!("{BUS_NAME}.{iface}");
        let call = async {
            let (to, inner) = (Some(BUS_NAME), conn.inner());
            let reply = if args.is_empty() {
                inner.call_method(to, path.as_str(), Some(interface.as_str()), method, &()).await
            } else {
                let body = body.build().map_err(zbus::Error::Variant)?;
                inner.call_method(to, path.as_str(), Some(interface.as_str()), method, &body).await
            };
            reply.map(Some)
        };
        let late = async {
            async_io::Timer::after(Duration::from_secs_f64(timeout.clamp(0.0, 3600.0))).await;
            Ok(None)
        };
        match async_io::block_on(future::or(call, late)) {
            Ok(Some(reply)) => first_value(&reply),
            Ok(None) => Err(format!("{iface}.{method} timed out after {}", duration(timeout))),
            // The daemon's own words, as far as it had any.
            Err(zbus::Error::MethodError(name, text, _)) => Err(text.unwrap_or_else(|| name.to_string())),
            Err(e) => {
                if matches!(e, zbus::Error::InputOutput(_)) {
                    *lock(&self.0) = None;
                }
                Err(e.to_string())
            }
        }
    }
}

/// Passes the daemon's signals on to the pages: "status", "health" and
/// "daemon" (`{up}`).
pub(crate) fn watch(ctx: Arc<Ctx>) {
    loop {
        match watch_once(&ctx) {
            Ok(()) => log::warn!("the session bus went away"),
            Err(e) => log::warn!("cannot watch the daemon: {e}"),
        }
        std::thread::sleep(Duration::from_secs(10));
    }
}

fn watch_once(ctx: &Ctx) -> zbus::Result<()> {
    let conn = Connection::session()?;
    let bus = DBusProxy::new(&conn)?;
    let status = format!("{BUS_NAME}.Status");
    let messages = MessageIterator::from(&conn);
    let signal = |interface: &str, member: &'static str| -> zbus::Result<_> {
        MatchRule::builder().msg_type(Type::Signal).interface(interface.to_string())?.member(member)
    };
    let rules = [
        signal(&status, "StatusChanged")?.build(),
        signal(&status, "HealthChanged")?.build(),
        signal("org.freedesktop.DBus", "NameOwnerChanged")?.add_arg(BUS_NAME)?.build(),
    ];
    for rule in rules {
        bus.add_match_rule(rule).map_err(|e: fdo::Error| zbus::Error::from(e))?;
    }
    for message in messages {
        let message = message?;
        if message.message_type() != Type::Signal {
            continue;
        }
        let header = message.header();
        let interface = header.interface().map(|i| i.as_str()).unwrap_or_default();
        let member = header.member().map(|m| m.as_str()).unwrap_or_default();
        match (interface, member) {
            (i, "StatusChanged" | "HealthChanged") if i == status => {
                let Ok(text) = message.body().deserialize::<String>() else { continue };
                let Ok(v) = Value::loads(&text) else { continue };
                let name = if member == "StatusChanged" { "status" } else { "health" };
                ctx.hub.publish(name, v);
            }
            ("org.freedesktop.DBus", "NameOwnerChanged") => {
                let Ok((name, _, new)) = message.body().deserialize::<(String, String, String)>() else {
                    continue;
                };
                if name == BUS_NAME {
                    ctx.hub.publish("daemon", dict! {"up" => !new.is_empty()});
                }
            }
            _ => {}
        }
    }
    Ok(())
}

/// `{iface, method, args, json, timeout}` -> the daemon's reply.
pub(crate) fn dbus(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let iface = a.get("iface").as_str().unwrap_or_default();
    if !matches!(iface, "Settings" | "Status" | "Config") {
        return Err(format!("unknown interface {}", Value::from(iface).dumps_js()));
    }
    let method = a.get("method").as_str().unwrap_or_default();
    let timeout = a.get("timeout").as_f64().filter(|t| *t > 0.0).unwrap_or(5.0);
    let args = a.get("args").as_list().unwrap_or_default();
    if a.get("json").truthy() {
        ctx.daemon.json(iface, method, timeout, args)
    } else {
        ctx.daemon.call(iface, method, timeout, args)
    }
}

/// `{enabled, location, units}` -> `{ok, …}`; finding the place may take long.
pub(crate) fn weather(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let text = |k: &str| Value::from(a.get(k).as_str().unwrap_or_default());
    let args = [a.get("enabled").truthy().into(), text("location"), text("units")];
    let failed = |e: String| dict! {"ok" => false, "error" => e};
    Ok(match ctx.daemon.call("Settings", "SetWeatherSettings", 120.0, &args) {
        Err(e) => failed(e).into(),
        Ok(Value::Str(s)) if !s.is_empty() => {
            Value::loads(&s).unwrap_or_else(|e| failed(e.to_string()).into())
        }
        Ok(_) => dict! {"ok" => false}.into(),
    })
}

/// A daemon that answers from a table and remembers what it was asked.
#[cfg(test)]
#[derive(Default)]
pub(crate) struct FakeDaemon {
    pub answers: Mutex<std::collections::HashMap<String, Answer>>,
    pub calls: Mutex<Vec<(String, Vec<Value>)>>,
}

#[cfg(test)]
impl Daemon for FakeDaemon {
    fn call(&self, iface: &str, method: &str, _: f64, args: &[Value]) -> Answer {
        let name = format!("{iface}.{method}");
        lock(&self.calls).push((name.clone(), args.to_vec()));
        lock(&self.answers).get(&name).cloned().unwrap_or(Err("no daemon".into()))
    }
}
