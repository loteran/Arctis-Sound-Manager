//! What is playing (MPRIS) and whether the user is away (logind, the
//! screensaver).

use asm_base::{Dict, Value, pyfmt};
use std::collections::HashMap;
use std::sync::{Mutex, MutexGuard};
use std::time::{Duration, Instant};
use zbus::blocking::{Connection, connection};
use zbus::zvariant;

/// How long a query may take altogether; no call starts after that.
const CALL_TIMEOUT: Duration = Duration::from_secs(2);
const RECONNECT_BACKOFF: Duration = Duration::from_secs(30);

const MPRIS: &str = "org.mpris.MediaPlayer2.";
const MPRIS_PATH: &str = "/org/mpris/MediaPlayer2";
const MPRIS_PLAYER: &str = "org.mpris.MediaPlayer2.Player";
const LOGIN1: &str = "org.freedesktop.login1";

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub enum Bus {
    Session,
    System,
}

/// The call got no reply in time, or the connection broke: the query ends.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct CallFailed(pub String);

/// Makes one method call with string arguments. `Ok(None)` is an error
/// reply or a bus that is not there: no answer, but the query goes on.
pub trait Caller: Send + Sync {
    fn call(
        &self, bus: Bus, dest: &str, path: &str, iface: &str, member: &str, args: &[&str],
    ) -> Result<Option<Vec<Value>>, CallFailed>;
}

type Answer<T> = Result<T, CallFailed>;

/// Blocking queries that answer "nothing" and "not away" on any failure.
pub struct DesktopSession<C = DBusCaller> {
    caller: C,
    /// The graphical session's object, once known.
    session_path: Mutex<Option<String>>,
}

fn relaxed<T: Default>(r: Answer<T>) -> T {
    r.unwrap_or_else(|e| {
        log::debug!("Desktop session query failed: {}", e.0);
        T::default()
    })
}

impl<C: Caller> DesktopSession<C> {
    pub fn new(caller: C) -> Self {
        DesktopSession { caller, session_path: Mutex::default() }
    }

    /// "Artist - Title" of the first player that is playing, "" without one.
    pub fn now_playing(&self) -> String {
        relaxed(self.query_now_playing(Instant::now() + CALL_TIMEOUT))
    }

    /// Whether the session is locked or idle, or the screensaver is on.
    pub fn user_away(&self) -> bool {
        relaxed(self.query_user_away(Instant::now() + CALL_TIMEOUT))
    }

    /// The first value of the reply, Null without one.
    #[allow(clippy::too_many_arguments)]
    fn ask(
        &self, until: Instant, bus: Bus, dest: &str, path: &str, iface: &str, member: &str, args: &[&str],
    ) -> Answer<Value> {
        if Instant::now() >= until {
            return Err(CallFailed("timed out".into()));
        }
        let reply = self.caller.call(bus, dest, path, iface, member, args)?;
        Ok(reply.unwrap_or_default().into_iter().next().unwrap_or_default())
    }

    fn property(
        &self, until: Instant, bus: Bus, dest: &str, path: &str, iface: &str, name: &str,
    ) -> Answer<Value> {
        self.ask(until, bus, dest, path, "org.freedesktop.DBus.Properties", "Get", &[iface, name])
    }

    fn query_now_playing(&self, until: Instant) -> Answer<String> {
        const DBUS: &str = "org.freedesktop.DBus";
        let names = self.ask(until, Bus::Session, DBUS, "/org/freedesktop/DBus", DBUS, "ListNames", &[])?;
        let names = names.as_list().unwrap_or(&[]).iter().filter_map(Value::as_str);
        let mut players: Vec<&str> = names.filter(|n| n.starts_with(MPRIS)).collect();
        players.sort_unstable();
        for name in players {
            let get = |k| self.property(until, Bus::Session, name, MPRIS_PATH, MPRIS_PLAYER, k);
            if get("PlaybackStatus")?.as_str() != Some("Playing") {
                continue;
            }
            let meta = get("Metadata")?;
            let text = match &meta {
                Value::Dict(d) => format_now_playing(d),
                m if m.truthy() => return Err(CallFailed(format!("{name}: Metadata is not a dict"))),
                _ => String::new(),
            };
            if !text.is_empty() {
                return Ok(text);
            }
        }
        Ok(String::new())
    }

    fn session_path(&self) -> MutexGuard<'_, Option<String>> {
        self.session_path.lock().unwrap_or_else(|e| e.into_inner())
    }

    fn graphical_session(&self, until: Instant) -> Answer<Option<String>> {
        let known = self.session_path().clone();
        if known.is_some() {
            return Ok(known);
        }
        let display = self.property(
            until, Bus::System, LOGIN1, "/org/freedesktop/login1/user/self", "org.freedesktop.login1.User",
            "Display",
        )?;
        // (session id, object path)
        let path = match display.as_list() {
            Some([_, path]) => path.as_str().filter(|p| *p != "/").map(str::to_string),
            _ => None,
        };
        *self.session_path() = path.clone();
        Ok(path)
    }

    fn query_user_away(&self, until: Instant) -> Answer<bool> {
        if let Some(path) = self.graphical_session(until)? {
            for hint in ["LockedHint", "IdleHint"] {
                match self.property(
                    until, Bus::System, LOGIN1, &path, "org.freedesktop.login1.Session", hint,
                )? {
                    // The session is gone; look for the new one next time.
                    Value::Null => {
                        *self.session_path() = None;
                        break;
                    }
                    v if v.truthy() => return Ok(true),
                    _ => {}
                }
            }
        }
        const SAVER: &str = "org.freedesktop.ScreenSaver";
        let on =
            self.ask(until, Bus::Session, SAVER, "/org/freedesktop/ScreenSaver", SAVER, "GetActive", &[])?;
        Ok(on.truthy())
    }
}

/// "Artist - Title" of MPRIS metadata, the title alone, or "" without one.
pub fn format_now_playing(meta: &Dict) -> String {
    let text = |key: &str| match meta.get(key) {
        Some(Value::List(l)) if key == "xesam:artist" => {
            l.iter().filter(|v| v.truthy()).map(pyfmt::str).collect::<Vec<_>>().join(", ")
        }
        Some(v) if v.truthy() => pyfmt::str(v),
        _ => String::new(),
    };
    let (title, artist) = (text("xesam:title"), text("xesam:artist"));
    match (pyfmt::strip(&title), pyfmt::strip(&artist)) {
        ("", _) => String::new(),
        (title, "") => title.to_string(),
        (title, artist) => format!("{artist} - {title}"),
    }
}

/// A D-Bus value without its variants; structs are lists.
fn unpack(v: &zvariant::Value) -> Value {
    use zvariant::Value as V;
    match v {
        V::U8(x) => (*x as i64).into(),
        V::Bool(x) => (*x).into(),
        V::I16(x) => (*x as i64).into(),
        V::U16(x) => (*x as i64).into(),
        V::I32(x) => (*x as i64).into(),
        V::U32(x) => (*x as i64).into(),
        V::I64(x) => (*x).into(),
        V::U64(x) => i64::try_from(*x).map_or(Value::Float(*x as f64), Value::Int),
        V::F64(x) => (*x).into(),
        V::Str(x) => x.as_str().into(),
        V::Signature(x) => x.to_string().into(),
        V::ObjectPath(x) => x.as_str().into(),
        V::Value(x) => unpack(x),
        V::Array(x) => Value::List(x.inner().iter().map(unpack).collect()),
        V::Structure(x) => Value::List(x.fields().iter().map(unpack).collect()),
        V::Dict(x) => {
            let entries = x.iter().map(|(k, v)| (pyfmt::str(&unpack(k)), unpack(v)));
            Value::Dict(entries.collect())
        }
        _ => Value::Null,
    }
}

/// The real buses, connected to when first needed; after a failure not
/// again for a while.
#[derive(Default)]
pub struct DBusCaller {
    buses: Mutex<HashMap<Bus, Link>>,
}

enum Link {
    Up(Connection),
    DownUntil(Instant),
}

impl DBusCaller {
    fn buses(&self) -> MutexGuard<'_, HashMap<Bus, Link>> {
        self.buses.lock().unwrap_or_else(|e| e.into_inner())
    }

    fn connection(&self, bus: Bus) -> Option<Connection> {
        match self.buses().get(&bus) {
            Some(Link::Up(c)) => return Some(c.clone()),
            Some(Link::DownUntil(t)) if Instant::now() < *t => return None,
            _ => {}
        }
        let connect = || {
            asm_base::activity::note(asm_base::activity::Kind::DbusOpen, "session");
            match bus {
                Bus::Session => connection::Builder::session()?,
                Bus::System => connection::Builder::system()?,
            }
            .method_timeout(CALL_TIMEOUT)
            .build()
        };
        match connect() {
            Ok(c) => {
                self.buses().insert(bus, Link::Up(c.clone()));
                Some(c)
            }
            Err(e) => {
                let name = if bus == Bus::System { "system" } else { "session" };
                log::info!("Desktop session: {name} bus unavailable ({e})");
                self.buses().insert(bus, Link::DownUntil(Instant::now() + RECONNECT_BACKOFF));
                None
            }
        }
    }
}

impl Caller for DBusCaller {
    fn call(
        &self, bus: Bus, dest: &str, path: &str, iface: &str, member: &str, args: &[&str],
    ) -> Result<Option<Vec<Value>>, CallFailed> {
        let Some(conn) = self.connection(bus) else { return Ok(None) };
        let reply = match args {
            [] => conn.call_method(Some(dest), path, Some(iface), member, &()),
            [a] => conn.call_method(Some(dest), path, Some(iface), member, a),
            [a, b, ..] => conn.call_method(Some(dest), path, Some(iface), member, &(a, b)),
        };
        match reply {
            Ok(m) => {
                let body = m.body();
                if body.signature() == &zvariant::Signature::Unit {
                    return Ok(Some(Vec::new()));
                }
                let fields = body
                    .deserialize::<zvariant::Structure>()
                    .map_err(|e| CallFailed(e.to_string()))?;
                Ok(Some(fields.fields().iter().map(unpack).collect()))
            }
            Err(zbus::Error::MethodError(..)) => Ok(None),
            Err(e) => {
                // A slow player is no reason to reconnect.
                let slow = matches!(&e, zbus::Error::InputOutput(io) if io.kind() == std::io::ErrorKind::TimedOut);
                if !slow {
                    self.buses().remove(&bus);
                }
                Err(CallFailed(e.to_string()))
            }
        }
    }
}
