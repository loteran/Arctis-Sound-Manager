//! The desktop portals' request / response protocol over the session bus.

use std::collections::HashMap;
use std::sync::mpsc::{RecvTimeoutError, Sender, channel};
use std::sync::{Arc, Mutex, MutexGuard};
use std::time::Duration;
use zbus::blocking::fdo::DBusProxy;
use zbus::blocking::{Connection, MessageIterator, connection};
use zbus::message::{Message, Type};
use zbus::names::InterfaceName;
use zbus::zvariant::{DynamicType, ObjectPath, OwnedObjectPath, OwnedValue, Value};
use zbus::{MatchRule, match_rule::Builder};

const PORTAL: &str = "org.freedesktop.portal.Desktop";
const PORTAL_PATH: &str = "/org/freedesktop/portal/desktop";
const REQUEST: &str = "org.freedesktop.portal.Request";
const SESSION: &str = "org.freedesktop.portal.Session";
/// For the calls themselves; what the user is asked is waited for apart.
const CALL_TIMEOUT: Duration = Duration::from_secs(25);

/// A portal call's `a{sv}` argument, and its results.
pub(crate) type Options<'a> = HashMap<&'a str, Value<'a>>;
pub(crate) type Results = HashMap<String, OwnedValue>;

#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) enum PortalError {
    /// The portal answered with this code: 1 is "the user said no".
    Refused(String, u32),
    Timeout(String),
    /// [`Cancel::cancel`] was called.
    Cancelled,
    Bus(String),
}

impl std::fmt::Display for PortalError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            PortalError::Refused(method, 1) => write!(f, "{method}: portal returned 1 (cancelled)"),
            PortalError::Refused(method, code) => write!(f, "{method}: portal returned {code}"),
            PortalError::Timeout(m) => f.write_str(m),
            PortalError::Cancelled => f.write_str("cancelled"),
            PortalError::Bus(m) => f.write_str(m),
        }
    }
}

impl From<zbus::Error> for PortalError {
    fn from(e: zbus::Error) -> Self {
        PortalError::Bus(e.to_string())
    }
}

enum Answer {
    Response(u32, Results),
    Malformed,
    Cancelled,
}

fn lock<T>(m: &Mutex<T>) -> MutexGuard<'_, T> {
    m.lock().unwrap_or_else(|e| e.into_inner())
}

/// Gives up on requests, the one being waited for and any later one.
#[derive(Default)]
pub(crate) struct Cancel(Mutex<(bool, Option<Sender<Answer>>)>);

impl Cancel {
    pub fn cancel(&self) {
        let mut st = lock(&self.0);
        st.0 = true;
        if let Some(tx) = st.1.take() {
            let _ = tx.send(Answer::Cancelled);
        }
    }

    pub fn is_cancelled(&self) -> bool {
        lock(&self.0).0
    }

    fn arm(&self, tx: Sender<Answer>) -> bool {
        let mut st = lock(&self.0);
        st.1 = Some(tx);
        !st.0
    }
}

type Handler = Arc<dyn Fn(&Message) + Send + Sync>;

#[derive(Default)]
struct Routes {
    /// Request path -> who waits for its Response.
    waiting: HashMap<String, Sender<Answer>>,
    handlers: Vec<(u64, Handler)>,
    next: u64,
    /// The connection's signal stream ended.
    dead: bool,
}

/// One session-bus connection shared by the portal clients.
pub(crate) struct Bus {
    conn: Connection,
    routes: Arc<Mutex<Routes>>,
}

/// A signal subscription; dropping it ends it.
pub(crate) struct Subscription {
    bus: Arc<Bus>,
    id: u64,
    rules: Vec<MatchRule<'static>>,
}

impl Drop for Subscription {
    fn drop(&mut self) {
        lock(&self.bus.routes).handlers.retain(|(id, _)| *id != self.id);
        for r in self.rules.drain(..) {
            let _ = self.bus.dbus().and_then(|d| Ok(d.remove_match_rule(r)?));
        }
    }
}

fn signal<'a>(interface: &'static str, member: &'static str) -> zbus::Result<Builder<'a>> {
    MatchRule::builder().msg_type(Type::Signal).interface(interface)?.member(member)
}

impl Bus {
    /// The shared connection, made again if the last one broke.
    pub fn session() -> Result<Arc<Bus>, PortalError> {
        static SHARED: Mutex<Option<Arc<Bus>>> = Mutex::new(None);
        if let Some(b) = lock(&SHARED).as_ref().filter(|b| !lock(&b.routes).dead) {
            return Ok(b.clone());
        }
        let bus = Bus::connect()?;
        *lock(&SHARED) = Some(bus.clone());
        Ok(bus)
    }

    fn connect() -> Result<Arc<Bus>, PortalError> {
        let conn = connection::Builder::session()?.method_timeout(CALL_TIMEOUT).build()?;
        let routes = Arc::new(Mutex::new(Routes::default()));
        let (messages, r) = (MessageIterator::from(&conn), routes.clone());
        std::thread::Builder::new()
            .name("portal-signals".into())
            .spawn(move || {
                for m in messages.flatten().filter(|m| m.message_type() == Type::Signal) {
                    dispatch(&r, &m);
                }
                let mut r = lock(&r);
                r.dead = true;
                r.waiting.clear(); // whoever waits sees its channel close
            })
            .map_err(|e| PortalError::Bus(e.to_string()))?;
        Ok(Arc::new(Bus { conn, routes }))
    }

    fn dbus(&self) -> zbus::Result<DBusProxy<'static>> {
        DBusProxy::new(&self.conn)
    }

    /// Calls `f` with every signal of these kinds, on the thread that
    /// delivers portal answers: `f` must not wait for one.
    pub fn subscribe(
        self: &Arc<Self>, interface: &'static str, members: &[&'static str], path: Option<&str>,
        f: impl Fn(&Message) + Send + Sync + 'static,
    ) -> Result<Subscription, PortalError> {
        let mut sub = Subscription { bus: self.clone(), id: 0, rules: Vec::new() };
        for m in members {
            let mut rule = signal(interface, m)?;
            if let Some(p) = path {
                rule = rule.path(p.to_string())?;
            }
            let rule = rule.build();
            self.dbus()?.add_match_rule(rule.clone()).map_err(zbus::Error::from)?;
            sub.rules.push(rule);
        }
        let mut r = lock(&self.routes);
        r.next += 1;
        sub.id = r.next;
        r.handlers.push((sub.id, Arc::new(f)));
        Ok(sub)
    }

    /// Calls `f` when the portal's process ends or starts, with whether there
    /// was one and whether there is one now. On the same thread.
    pub fn watch_portal(
        self: &Arc<Self>, f: impl Fn(bool, bool) + Send + Sync + 'static,
    ) -> Result<Subscription, PortalError> {
        const OWNER: &str = "NameOwnerChanged";
        let mut sub = Subscription { bus: self.clone(), id: 0, rules: Vec::new() };
        let rule = signal("org.freedesktop.DBus", OWNER)?.arg(0, PORTAL)?.build();
        self.dbus()?.add_match_rule(rule.clone()).map_err(zbus::Error::from)?;
        sub.rules.push(rule);
        let handler = move |m: &Message| {
            if m.header().member().is_some_and(|n| n.as_str() == OWNER)
                && let Ok((PORTAL, was, is)) = m.body().deserialize::<(&str, &str, &str)>()
            {
                f(!was.is_empty(), !is.is_empty());
            }
        };
        let mut r = lock(&self.routes);
        r.next += 1;
        sub.id = r.next;
        r.handlers.push((sub.id, Arc::new(handler)));
        drop(r);
        Ok(sub)
    }

    /// Calls a portal method that answers at once.
    pub fn call<B>(&self, interface: &str, method: &str, body: &B) -> zbus::Result<Message>
    where
        B: serde_body::Body,
    {
        self.conn.call_method(Some(PORTAL), PORTAL_PATH, Some(interface), method, body)
    }

    /// Calls a portal method that answers through a Request object, and
    /// waits for that answer, for ever without a `timeout`. `body` builds the
    /// arguments from an options dictionary naming the request.
    pub fn request<B: serde_body::Body>(
        &self, (interface, method): (&str, &str), token: String, timeout: Option<Duration>,
        cancel: &Cancel, body: impl FnOnce(Options<'static>) -> B,
    ) -> Result<Results, PortalError> {
        let me = self.conn.unique_name().map(|n| n.trim_start_matches(':').replace('.', "_"));
        let path = format!("{PORTAL_PATH}/request/{}/{token}", me.unwrap_or_default());
        // Listening before asking: the answer may come first.
        let rule = signal(REQUEST, "Response")?.path(path.clone())?.build();
        self.dbus()?.add_match_rule(rule.clone()).map_err(zbus::Error::from)?;
        let (tx, rx) = channel();
        lock(&self.routes).waiting.insert(path.clone(), tx.clone());

        let ask = || {
            if !cancel.arm(tx) {
                return Err(PortalError::Cancelled);
            }
            let options = HashMap::from([("handle_token", Value::from(token))]);
            self.call(interface, method, &body(options))?;
            let answer = match timeout {
                Some(t) => rx.recv_timeout(t),
                None => rx.recv().map_err(|_| RecvTimeoutError::Disconnected),
            };
            match answer {
                Ok(Answer::Response(0, results)) => return Ok(results),
                Ok(Answer::Response(code, _)) => return Err(PortalError::Refused(method.into(), code)),
                Ok(Answer::Malformed) => {
                    return Err(PortalError::Bus(format!("{method}: malformed portal response")));
                }
                Err(RecvTimeoutError::Disconnected) => {
                    return Err(PortalError::Bus(format!("{method}: the session bus went away")));
                }
                Ok(Answer::Cancelled) | Err(RecvTimeoutError::Timeout) => {}
            }
            // Nobody is listening any more: take the dialog down with us.
            let close = self.conn.call_method(Some(PORTAL), path.as_str(), Some(REQUEST), "Close", &());
            if let Err(e) = close {
                log::debug!("could not close the portal request: {e}");
            }
            if cancel.is_cancelled() {
                return Err(PortalError::Cancelled);
            }
            let s = timeout.unwrap_or_default().as_secs();
            Err(PortalError::Timeout(format!(
                "{method}: no answer from the portal in {s}s (picker dismissed?)"
            )))
        };
        let out = ask();
        lock(&self.routes).waiting.remove(&path);
        let _ = self.dbus().and_then(|d| Ok(d.remove_match_rule(rule)?));
        out
    }

    /// Ends a portal session.
    pub fn close_session(&self, session: &ObjectPath) {
        if let Err(e) = self.conn.call_method(Some(PORTAL), session, Some(SESSION), "Close", &()) {
            log::debug!("could not close the portal session: {e}");
        }
    }

    /// Reads a property, waiting for at most `timeout`.
    pub fn has_property(
        self: &Arc<Self>, interface: &'static str, name: &'static str, timeout: Duration,
    ) -> Result<(), PortalError> {
        let (tx, rx) = channel();
        let bus = self.clone();
        std::thread::spawn(move || {
            let _ = tx.send(bus.call("org.freedesktop.DBus.Properties", "Get", &(interface, name)));
        });
        match rx.recv_timeout(timeout) {
            Ok(r) => Ok(r.map(drop)?),
            Err(_) => Err(PortalError::Timeout("the desktop portal does not answer".into())),
        }
    }
}

fn dispatch(routes: &Mutex<Routes>, m: &Message) {
    let h = m.header();
    let interface = h.interface().map(InterfaceName::as_str);
    if let (Some(REQUEST), Some(path)) = (interface, h.path()) {
        if let Some(tx) = lock(routes).waiting.remove(path.as_str()) {
            let answer = match m.body().deserialize::<(u32, Results)>() {
                Ok((code, results)) => Answer::Response(code, results),
                Err(_) => Answer::Malformed,
            };
            let _ = tx.send(answer);
        }
        return;
    }
    let handlers: Vec<Handler> = lock(routes).handlers.iter().map(|(_, f)| f.clone()).collect();
    for f in handlers {
        f(m);
    }
}

/// The session a CreateSession answered with (a string or an object path).
pub(crate) fn session_handle(results: &Results) -> Option<OwnedObjectPath> {
    let path = match &**results.get("session_handle")? {
        Value::Str(s) => s.to_string(),
        Value::ObjectPath(p) => p.to_string(),
        _ => return None,
    };
    path.try_into().ok()
}

/// What zbus takes as a message body.
mod serde_body {
    use super::DynamicType;
    pub trait Body: zbus::export::serde::Serialize + DynamicType {}
    impl<T: zbus::export::serde::Serialize + DynamicType> Body for T {}
}
