//! The save-clip shortcut, through the GlobalShortcuts portal.

use crate::bus::{Bus, Cancel, Options, Results, Subscription, session_handle};
use std::collections::HashMap;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex, MutexGuard};
use zbus::message::Message;
use zbus::zvariant::{ObjectPath, OwnedObjectPath, OwnedValue, Value};

const SHORTCUTS: &str = "org.freedesktop.portal.GlobalShortcuts";
const ID: &str = "save-clip";
const DEFAULT_TRIGGER: &str = "ALT+f";

#[derive(Default)]
struct State {
    session: Option<OwnedObjectPath>,
    available: bool,
    /// What the desktop bound, in its words.
    trigger: String,
    subscription: Option<Subscription>,
    closed: bool,
}

/// One global shortcut, bound for as long as the value lives.
#[derive(Default)]
pub struct ClipShortcut {
    state: Arc<Mutex<State>>,
    cancel: Cancel,
}

fn lock(m: &Mutex<State>) -> MutexGuard<'_, State> {
    m.lock().unwrap_or_else(|e| e.into_inner())
}

impl ClipShortcut {
    /// Creates the session and binds the shortcut, waiting for the user if
    /// the desktop asks them. `on_activate` runs at every press, `on_changed`
    /// when the desktop reports another key; both must return promptly.
    pub fn bind(
        &self, on_activate: impl Fn() + Send + Sync + 'static,
        on_changed: impl Fn() + Send + Sync + 'static,
    ) -> bool {
        match self.try_bind(on_activate, on_changed) {
            Ok(true) => {
                let t = self.current_trigger();
                log::info!("clip shortcut bound: {}", if t.is_empty() { "(pending)" } else { &t });
                true
            }
            Ok(false) => false, // closed meanwhile
            Err(e) => {
                if !self.cancel.is_cancelled() {
                    log::warn!("could not bind the clip shortcut: {e}");
                }
                false
            }
        }
    }

    fn try_bind(
        &self, on_activate: impl Fn() + Send + Sync + 'static,
        on_changed: impl Fn() + Send + Sync + 'static,
    ) -> Result<bool, crate::bus::PortalError> {
        static SERIAL: AtomicU64 = AtomicU64::new(1);
        let token =
            || format!("asm_sc_{}_{}", std::process::id(), SERIAL.fetch_add(1, Ordering::Relaxed));
        let bus = Bus::session()?;
        let r = bus.request((SHORTCUTS, "CreateSession"), token(), None, &self.cancel, |mut o| {
            o.insert("session_handle_token", token().into());
            o
        })?;
        let session = session_handle(&r)
            .ok_or_else(|| crate::bus::PortalError::Bus("the portal gave no session".into()))?;
        {
            let mut st = lock(&self.state);
            if st.closed {
                drop(st);
                bus.close_session(&session);
                return Ok(false);
            }
            st.session = Some(session.clone());
        }
        let subscription = bus.subscribe(SHORTCUTS, &["Activated", "ShortcutsChanged"], None, {
            let (state, session) = (Arc::downgrade(&self.state), session.clone());
            move |m| match event(m, &session) {
                Some(Event::Activated) => on_activate(),
                Some(Event::Changed(trigger)) => {
                    let Some(state) = state.upgrade() else { return };
                    if let Some(t) = trigger {
                        log::info!("clip shortcut rebound to {t}");
                        lock(&state).trigger = t;
                    }
                    on_changed();
                }
                None => {}
            }
        })?;
        lock(&self.state).subscription = Some(subscription);

        let r = bus.request((SHORTCUTS, "BindShortcuts"), token(), None, &self.cancel, |o| {
            let about: Options = HashMap::from([
                ("description", "Save the last seconds as a clip".into()),
                ("preferred_trigger", DEFAULT_TRIGGER.into()),
            ]);
            (&session, vec![(ID, about)], "", o)
        })?;
        let mut st = lock(&self.state);
        if let Some(t) = bound_trigger(&r) {
            st.trigger = t;
        }
        st.available = !st.closed;
        Ok(st.available)
    }

    /// Whether the binding succeeded.
    pub fn available(&self) -> bool {
        lock(&self.state).available
    }

    /// The key the desktop bound, "" if it has not said.
    pub fn current_trigger(&self) -> String {
        lock(&self.state).trigger.clone()
    }

    /// Opens the desktop's shortcut editor; false when it has none.
    pub fn configure(&self) -> bool {
        let Some(session) = lock(&self.state).session.clone() else { return false };
        let ask = Bus::session().map_err(|e| e.to_string()).and_then(|b| {
            b.call(SHORTCUTS, "ConfigureShortcuts", &(session, "", Options::new()))
                .map_err(|e| e.to_string())
        });
        ask.inspect_err(|e| log::warn!("could not open the shortcut editor: {e}")).is_ok()
    }

    /// Gives the shortcut back, or stops asking for it.
    pub fn close(&self) {
        let (session, subscription) = {
            let mut st = lock(&self.state);
            st.closed = true;
            st.available = false;
            (st.session.take(), st.subscription.take())
        };
        self.cancel.cancel();
        drop(subscription);
        if let (Some(session), Ok(bus)) = (session, Bus::session()) {
            bus.close_session(&session);
        }
    }
}

impl Drop for ClipShortcut {
    fn drop(&mut self) {
        self.close();
    }
}

enum Event {
    Activated,
    /// The shortcuts changed; ours is now on this key, when it says so.
    Changed(Option<String>),
}

type Shortcuts = Vec<(String, HashMap<String, OwnedValue>)>;

/// The part of a signal that is about our shortcut.
fn event(m: &Message, session: &ObjectPath) -> Option<Event> {
    let h = m.header();
    if h.interface()? != SHORTCUTS {
        return None;
    }
    let body = m.body();
    match h.member()?.as_str() {
        "Activated" => {
            let (s, id, _, _): (ObjectPath, &str, u64, HashMap<&str, Value>) =
                body.deserialize().ok()?;
            (s == *session && id == ID).then_some(Event::Activated)
        }
        "ShortcutsChanged" => {
            let (s, all): (ObjectPath, Shortcuts) = body.deserialize().ok()?;
            let ours = |(id, about): (String, HashMap<String, OwnedValue>)| {
                let text = |k: &str| match about.get(k).map(|v| &**v) {
                    Some(Value::Str(s)) => Some(s.to_string()),
                    _ => None,
                };
                (id == ID).then(|| trigger(text)).flatten()
            };
            (s == *session).then(|| Event::Changed(all.into_iter().find_map(ours)))
        }
        _ => None,
    }
}

/// The key from a shortcut's properties, whichever way they name it.
fn trigger(text: impl Fn(&str) -> Option<String>) -> Option<String> {
    text("trigger_description").filter(|t| !t.is_empty()).or_else(|| text("trigger"))
}

/// Our key in a BindShortcuts answer: `shortcuts` is `a(sa{sv})`.
fn bound_trigger(r: &Results) -> Option<String> {
    let Value::Array(all) = &**r.get("shortcuts")? else { return None };
    all.iter().find_map(|entry| {
        let Value::Structure(entry) = entry else { return None };
        let [Value::Str(id), Value::Dict(about)] = entry.fields() else { return None };
        let text = |k: &str| about.get::<&str, String>(&k).ok().flatten();
        (id.as_str() == ID).then(|| trigger(text)).flatten()
    })
}
