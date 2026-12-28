//! Global shortcuts, through the GlobalShortcuts portal: the one that saves a
//! clip and those that switch devices. They share a session, as some desktops
//! forget the shortcuts that an application's latest session does not have.

use crate::bus::{Bus, Cancel, Options, PortalError, Results, Subscription, session_handle};
use crate::keys::portal_trigger;
use std::collections::{BTreeMap, HashMap};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex, MutexGuard, Weak};
use zbus::message::Message;
use zbus::zvariant::{ObjectPath, OwnedObjectPath, OwnedValue, Value};

const SHORTCUTS: &str = "org.freedesktop.portal.GlobalShortcuts";
const CLIP_ID: &str = "save-clip";
const CLIP_TRIGGER: &str = "ALT+f";

type Callback = Arc<dyn Fn() + Send + Sync>;
/// Shortcut id -> key.
type Keys = BTreeMap<String, String>;

fn lock<T>(m: &Mutex<T>) -> MutexGuard<'_, T> {
    m.lock().unwrap_or_else(|e| e.into_inner())
}

/// What a shortcut does.
#[derive(Clone)]
pub struct Action {
    pub id: String,
    /// For the desktop's shortcut settings.
    pub description: String,
    /// The key to propose, as [`portal_trigger`] gives it; the desktop
    /// decides.
    pub trigger: String,
    /// Runs on a thread of its own.
    pub run: Callback,
}

// ── one session ─────────────────────────────────────────────────────────────

#[derive(Default)]
struct State {
    session: Option<OwnedObjectPath>,
    available: bool,
    /// What the desktop bound, in its words.
    triggers: Keys,
    subscription: Option<Subscription>,
    closed: bool,
    /// The portal answered, whatever it said.
    reached: bool,
}

#[derive(Default)]
struct Session {
    state: Arc<Mutex<State>>,
    cancel: Cancel,
}

impl Session {
    /// Creates the session and binds `(id, description, trigger)`, waiting
    /// for the user if the desktop asks them. `on_event` is told the shortcut
    /// pressed, or None when keys changed; it must return promptly.
    fn bind(
        &self, shortcuts: &[(String, String, String)],
        on_event: impl Fn(Option<String>) + Send + Sync + 'static,
    ) -> bool {
        self.try_bind(shortcuts, on_event).unwrap_or_else(|e| {
            if !self.cancel.is_cancelled() {
                log::warn!("could not bind the global shortcuts: {e}");
            }
            false
        })
    }

    fn try_bind(
        &self, shortcuts: &[(String, String, String)],
        on_event: impl Fn(Option<String>) + Send + Sync + 'static,
    ) -> Result<bool, PortalError> {
        static SERIAL: AtomicU64 = AtomicU64::new(1);
        let token =
            || format!("asm_sc_{}_{}", std::process::id(), SERIAL.fetch_add(1, Ordering::Relaxed));
        let bus = Bus::session()?;
        let made = bus.request((SHORTCUTS, "CreateSession"), token(), None, &self.cancel, |mut o| {
            o.insert("session_handle_token", token().into());
            o
        });
        lock(&self.state).reached = !matches!(made, Err(PortalError::Bus(_)));
        let session = session_handle(&made?)
            .ok_or_else(|| PortalError::Bus("the portal gave no session".into()))?;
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
                Some(Event::Activated(id)) => on_event(Some(id)),
                Some(Event::Changed(triggers)) => {
                    let Some(state) = state.upgrade() else { return };
                    lock(&state).triggers.extend(triggers);
                    on_event(None);
                }
                None => {}
            }
        })?;
        lock(&self.state).subscription = Some(subscription);

        let r = bus.request((SHORTCUTS, "BindShortcuts"), token(), None, &self.cancel, |o| {
            let entry = |(id, description, trigger): &(String, String, String)| {
                let mut about: Options = HashMap::from([("description", description.clone().into())]);
                if !trigger.is_empty() {
                    about.insert("preferred_trigger", trigger.clone().into());
                }
                (id.clone(), about)
            };
            (&session, shortcuts.iter().map(entry).collect::<Vec<_>>(), "", o)
        })?;
        let mut st = lock(&self.state);
        st.triggers.extend(bound_triggers(&r));
        st.available = !st.closed;
        log::info!("global shortcuts bound: {:?}", st.triggers);
        Ok(st.available)
    }

    fn available(&self) -> bool {
        lock(&self.state).available
    }

    /// The key the desktop bound, "" if it has not said.
    fn trigger(&self, id: &str) -> String {
        lock(&self.state).triggers.get(id).cloned().unwrap_or_default()
    }

    fn configure(&self) -> bool {
        let Some(session) = lock(&self.state).session.clone() else { return false };
        let ask = Bus::session().map_err(|e| e.to_string()).and_then(|b| {
            b.call(SHORTCUTS, "ConfigureShortcuts", &(session, "", Options::new()))
                .map_err(|e| e.to_string())
        });
        ask.inspect_err(|e| log::warn!("could not open the shortcut editor: {e}")).is_ok()
    }

    /// The portal went away, and the session with it.
    fn forget(&self) {
        lock(&self.state).session = None;
        self.close();
    }

    /// Gives the shortcuts back, or stops asking for them.
    fn close(&self) {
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

impl Drop for Session {
    fn drop(&mut self) {
        self.close();
    }
}

enum Event {
    Activated(String),
    /// The keys of the shortcuts that say theirs.
    Changed(Keys),
}

type Listed = Vec<(String, HashMap<String, OwnedValue>)>;

/// What a signal says about our session.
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
            (s == *session).then(|| Event::Activated(id.into()))
        }
        "ShortcutsChanged" => {
            let (s, all): (ObjectPath, Listed) = body.deserialize().ok()?;
            let key = |(id, about): (String, HashMap<String, OwnedValue>)| {
                let text = |k: &str| match about.get(k).map(|v| &**v) {
                    Some(Value::Str(s)) => Some(s.to_string()),
                    _ => None,
                };
                Some((id, trigger(text)?))
            };
            (s == *session).then(|| Event::Changed(all.into_iter().filter_map(key).collect()))
        }
        _ => None,
    }
}

/// The key from a shortcut's properties, whichever way they name it.
fn trigger(text: impl Fn(&str) -> Option<String>) -> Option<String> {
    text("trigger_description").filter(|t| !t.is_empty()).or_else(|| text("trigger"))
}

/// The keys in a BindShortcuts answer: `shortcuts` is `a(sa{sv})`.
fn bound_triggers(r: &Results) -> Keys {
    let Some(Value::Array(all)) = r.get("shortcuts").map(|v| &**v) else { return Keys::new() };
    let key = |entry: &Value| {
        let Value::Structure(entry) = entry else { return None };
        let [Value::Str(id), Value::Dict(about)] = entry.fields() else { return None };
        let text = |k: &str| about.get::<&str, String>(&k).ok().flatten();
        Some((id.to_string(), trigger(text)?))
    };
    all.iter().filter_map(key).collect()
}

// ── all shortcuts of the process ────────────────────────────────────────────

struct Clip {
    pressed: Callback,
    changed: Callback,
}

#[derive(Default)]
struct Inner {
    clip: Option<Clip>,
    others: Vec<Action>,
    on_change: Option<Callback>,
    /// The session in use, and the keys that were asked for with it.
    current: Option<Arc<Session>>,
    keys: Keys,
    /// The one that waits for the user's answer.
    pending: Option<Arc<Session>>,
    /// What is wanted now.
    requested: Keys,
    owner: Option<Subscription>,
    waiting_for_portal: bool,
    closed: bool,
}

impl Inner {
    /// A shortcut whose wanted key changed is no longer in use, even while
    /// the desktop still asks about the new one.
    fn registered(&self, id: &str) -> Option<&Arc<Session>> {
        let key = self.keys.get(id)?;
        self.current.as_ref().filter(|s| self.requested.get(id) == Some(key) && s.available())
    }

    fn trigger(&self, id: &str) -> String {
        self.registered(id).map_or(String::new(), |s| s.trigger(id))
    }

    fn clip_trigger(&self) -> Option<String> {
        self.clip.as_ref()?;
        // Desktops describe the key in words, which may not be understood.
        let bound = portal_trigger(&self.trigger(CLIP_ID));
        Some(if bound.is_empty() { CLIP_TRIGGER.into() } else { bound })
    }
}

/// The global shortcuts of this process. Nothing here waits for the user.
pub struct Shortcuts {
    inner: Mutex<Inner>,
    me: Weak<Shortcuts>,
}

impl Shortcuts {
    pub fn new() -> Arc<Shortcuts> {
        Arc::new_cyclic(|me| Shortcuts { inner: Mutex::default(), me: me.clone() })
    }

    /// Adds the shortcut that saves a clip. `changed`: its key, or whether it
    /// has one.
    pub(crate) fn set_clip(
        &self, pressed: impl Fn() + Send + Sync + 'static, changed: impl Fn() + Send + Sync + 'static,
    ) {
        let clip = Clip { pressed: Arc::new(pressed), changed: Arc::new(changed) };
        lock(&self.inner).clip = Some(clip);
        self.reload(false);
    }

    pub(crate) fn remove_clip(&self) {
        lock(&self.inner).clip = None;
        self.reload(false);
    }

    /// Replaces the other shortcuts. `retry`: also asks again for those the
    /// user or the desktop refused.
    pub fn set(&self, actions: Vec<Action>, retry: bool) {
        lock(&self.inner).others = actions;
        self.reload(retry);
    }

    /// Calls `f` when a key may have changed; it must return promptly.
    pub fn on_change(&self, f: impl Fn() + Send + Sync + 'static) {
        lock(&self.inner).on_change = Some(Arc::new(f));
    }

    /// Whether the desktop took any.
    pub fn available(&self) -> bool {
        lock(&self.inner).current.as_ref().is_some_and(|s| s.available())
    }

    /// The key the desktop gave a shortcut, in its words; "" without one.
    pub fn trigger(&self, id: &str) -> String {
        lock(&self.inner).trigger(id)
    }

    /// The key that saves clips as [`portal_trigger`] has it, None without
    /// that shortcut.
    pub fn clip_trigger(&self) -> Option<String> {
        lock(&self.inner).clip_trigger()
    }

    /// The clip shortcut's key in the desktop's words, and whether it is
    /// bound.
    pub(crate) fn clip(&self) -> (String, bool) {
        let inner = lock(&self.inner);
        (inner.trigger(CLIP_ID), inner.registered(CLIP_ID).is_some())
    }

    /// Opens the desktop's shortcut editor; false when it has none.
    pub fn configure(&self) -> bool {
        let session = lock(&self.inner).current.clone();
        session.is_some_and(|s| s.configure())
    }

    fn changed(&self) {
        let (clip, others) = {
            let inner = lock(&self.inner);
            (inner.clip.as_ref().map(|c| c.changed.clone()), inner.on_change.clone())
        };
        clip.into_iter().chain(others).for_each(|f| f());
    }

    fn reload(&self, retry: bool) {
        let mut inner = lock(&self.inner);
        if inner.closed {
            return;
        }
        let mut wanted = Vec::new();
        let mut keys = Keys::new();
        let clip = inner.clip_trigger();
        if let Some(trigger) = &clip {
            keys.insert(CLIP_ID.into(), CLIP_TRIGGER.into());
            wanted.push((CLIP_ID.into(), "Save the last seconds as a clip".into(), trigger.clone()));
        }
        for a in &inner.others {
            keys.insert(a.id.clone(), a.trigger.clone());
            // The user turned clips on later: the desktop is to offer
            // another key.
            let taken = clip.as_ref() == Some(&a.trigger);
            let trigger = if taken { String::new() } else { a.trigger.clone() };
            wanted.push((a.id.clone(), a.description.clone(), trigger));
        }
        if keys == inner.requested && !retry {
            return;
        }
        inner.requested = keys.clone();
        let mut unused = vec![inner.pending.take()];
        if keys == inner.keys && keys.keys().all(|id| !inner.trigger(id).is_empty()) {
            drop(inner);
            return close(unused);
        }
        // A session cannot give back one of its shortcuts. It stays until the
        // next one is bound, if it has any that is still wanted.
        if !inner.keys.iter().any(|(id, key)| keys.get(id) == Some(key)) {
            unused.push(inner.current.take());
            inner.keys.clear();
        }
        if wanted.is_empty() {
            inner.waiting_for_portal = false;
            let owner = inner.owner.take();
            drop(inner);
            drop(owner);
            close(unused);
            return self.changed();
        }
        let session = Arc::new(Session::default());
        inner.pending = Some(session.clone());
        drop(inner);
        close(unused);
        let Some(me) = self.me.upgrade() else { return };
        std::thread::spawn(move || me.bind(&session, &wanted, keys));
    }

    fn bind(&self, session: &Arc<Session>, wanted: &[(String, String, String)], keys: Keys) {
        self.watch_portal();
        let (me, own) = (self.me.clone(), Arc::downgrade(session));
        let bound = session.bind(wanted, move |pressed| {
            let Some(me) = me.upgrade() else { return };
            match pressed {
                Some(id) => me.pressed(&own, &id),
                None => me.changed(),
            }
        });
        let mut inner = lock(&self.inner);
        if !inner.pending.as_ref().is_some_and(|p| Arc::ptr_eq(p, session)) {
            drop(inner);
            return session.close(); // no longer wanted
        }
        inner.pending = None;
        let unused = if bound {
            inner.waiting_for_portal = false;
            inner.keys = keys;
            inner.current.replace(session.clone())
        } else {
            // ASM can start before the portal does.
            inner.waiting_for_portal = !lock(&session.state).reached;
            Some(session.clone())
        };
        drop(inner);
        close(vec![unused]);
        self.changed();
    }

    fn pressed(&self, session: &Weak<Session>, id: &str) {
        let run = {
            let inner = lock(&self.inner);
            if !inner.registered(id).is_some_and(|s| std::ptr::eq(Arc::as_ptr(s), session.as_ptr())) {
                return;
            }
            match id {
                CLIP_ID => inner.clip.as_ref().map(|c| c.pressed.clone()),
                _ => inner.others.iter().find(|a| a.id == id).map(|a| a.run.clone()),
            }
        };
        // Off the thread of the portal's signals: this must not hold those up.
        if let Some(run) = run {
            std::thread::spawn(move || run());
        }
    }

    fn watch_portal(&self) {
        if lock(&self.inner).owner.is_some() {
            return;
        }
        let me = self.me.clone();
        let watch = Bus::session().and_then(|bus| {
            bus.watch_portal(move |was, is| {
                if let Some(me) = me.upgrade() {
                    me.portal_changed(was, is);
                }
            })
        });
        match watch {
            Ok(w) => lock(&self.inner).owner = Some(w),
            Err(e) => log::debug!("could not watch the desktop portal: {e}"),
        }
    }

    /// Asks a portal that was restarted, or only starts now, again.
    fn portal_changed(&self, was: bool, is: bool) {
        let mut inner = lock(&self.inner);
        if inner.closed {
            return;
        }
        let mut lost = Vec::new();
        if was && (inner.current.is_some() || inner.pending.is_some()) {
            inner.waiting_for_portal = true;
            lost.extend([inner.current.take(), inner.pending.take()]);
            inner.keys.clear();
        }
        let again = is && std::mem::take(&mut inner.waiting_for_portal) && inner.pending.is_none();
        if again {
            inner.requested.clear();
        }
        drop(inner);
        if !lost.is_empty() {
            lost.into_iter().flatten().for_each(|s| s.forget());
            self.changed();
        }
        if again {
            self.reload(false);
        }
    }

    /// Gives all of them back, for good.
    pub fn close(&self) {
        let (sessions, owner) = {
            let mut inner = lock(&self.inner);
            inner.closed = true;
            inner.clip = None;
            inner.others.clear();
            (vec![inner.current.take(), inner.pending.take()], inner.owner.take())
        };
        drop(owner);
        close(sessions);
    }
}

fn close(sessions: Vec<Option<Arc<Session>>>) {
    sessions.into_iter().flatten().for_each(|s| s.close());
}
