//! A live copy of the PipeWire graph over one connection.
//!
//! Every reader used to run `pw-dump` (and `pw-mon` as a wake signal): a
//! process, a new client and the whole graph as JSON text each time. [`Live`]
//! keeps one connection on its own thread, follows the registry, and hands
//! out the same objects `pw-dump` prints — `{"id", "type", "version",
//! "permissions", "info": {"props", …}}` — without copying them.
//!
//! Covered: nodes, ports, links, clients and devices, without their `params`
//! contents. Everything else on the graph is left out.

use asm_base::{Dict, Value, dict};
use pipewire as pw;
use pw::spa::utils::dict::DictRef;
use pw::types::ObjectType;
use std::cell::{Cell, RefCell};
use std::collections::{BTreeMap, HashMap, HashSet};
use std::rc::Rc;
use std::sync::mpsc;
use std::sync::{Arc, Condvar, Mutex, MutexGuard};
use std::time::Duration;

/// The graph as `pw-dump` lists it, by ascending id. Cheap to clone.
pub type Dump = Vec<Arc<Value>>;

/// How long a request may wait for the server.
const REPLY: Duration = Duration::from_secs(3);
const RECONNECT: Duration = Duration::from_secs(1);

#[derive(Default)]
struct State {
    connected: bool,
    objects: BTreeMap<u32, Arc<Value>>,
    /// Bumped when a node, port or link comes, goes or changes properties,
    /// and when the connection comes or goes.
    generation: u64,
    stop: bool,
}

#[derive(Default)]
struct Shared {
    state: Mutex<State>,
    changed: Condvar,
}

impl Shared {
    fn lock(&self) -> MutexGuard<'_, State> {
        self.state.lock().unwrap_or_else(|e| e.into_inner())
    }
    fn update(&self, f: impl FnOnce(&mut State) -> bool) {
        let mut st = self.lock();
        if f(&mut st) {
            st.generation += 1;
            self.changed.notify_all();
        }
    }
}

enum Request {
    /// Answered once everything the server sent before is in the state.
    Sync(mpsc::Sender<bool>),
    /// Destroy the link between two ports; answers whether there was one.
    Unlink(u32, u32, mpsc::Sender<bool>),
    Stop,
}

pub struct Live {
    shared: Arc<Shared>,
    tx: pw::channel::Sender<Request>,
    thread: Option<std::thread::JoinHandle<()>>,
}

impl Live {
    /// Starts following the graph. The connection is retried for as long as
    /// the value lives, so a PipeWire restart is only a gap.
    pub fn start() -> Live {
        let shared = Arc::new(Shared::default());
        let (tx, rx) = pw::channel::channel();
        let s = shared.clone();
        let thread = std::thread::Builder::new()
            .name("pwlive".into())
            .spawn(move || serve(&s, rx))
            .expect("spawn thread");
        Live { shared, tx, thread: Some(thread) }
    }

    fn ask(&self, make: impl FnOnce(mpsc::Sender<bool>) -> Request) -> bool {
        let (tx, rx) = mpsc::channel();
        self.tx.send(make(tx)).is_ok() && rx.recv_timeout(REPLY).unwrap_or(false)
    }

    /// Waits up to `timeout` for the first connection.
    pub fn wait_connected(&self, timeout: Duration) -> bool {
        let st = self.shared.lock();
        let (st, _) = self
            .shared
            .changed
            .wait_timeout_while(st, timeout, |s| !s.connected)
            .unwrap_or_else(|e| e.into_inner());
        st.connected
    }

    /// The graph now: at least as new as anything done before the call.
    /// None when PipeWire cannot be reached.
    pub fn dump(&self) -> Option<Dump> {
        self.ask(Request::Sync).then(|| self.shared.lock().objects.values().cloned().collect())
    }

    /// The graph as last heard of, without asking the server.
    pub fn snapshot(&self) -> (u64, Dump) {
        let st = self.shared.lock();
        (st.generation, st.objects.values().cloned().collect())
    }

    /// Waits until the graph's generation differs from `seen`, at most
    /// `timeout`; returns the generation reached.
    pub fn wait_change(&self, seen: u64, timeout: Duration) -> u64 {
        let st = self.shared.lock();
        let (st, _) = self
            .shared
            .changed
            .wait_timeout_while(st, timeout, |s| s.generation == seen && !s.stop)
            .unwrap_or_else(|e| e.into_inner());
        st.generation
    }

    /// `pw-link -d <out> <in>`: destroys the link now joining two ports.
    /// Addressed by ports because ids are recycled within seconds.
    pub fn unlink(&self, out_port: u32, in_port: u32) -> bool {
        self.ask(|tx| Request::Unlink(out_port, in_port, tx))
    }

    /// Wakes whoever is in `wait_change`; safe from any thread.
    pub fn waker(&self) -> impl Fn() + Send + Sync + 'static {
        let shared = self.shared.clone();
        move || {
            shared.lock().stop = true;
            shared.changed.notify_all();
        }
    }
}

impl Drop for Live {
    fn drop(&mut self) {
        let _ = self.tx.send(Request::Stop);
        if let Some(t) = self.thread.take() {
            let _ = t.join();
        }
    }
}

/// A property as `pw-dump` types it: booleans and numbers unquoted.
fn prop_value(s: &str) -> Value {
    match s {
        "true" => return Value::Bool(true),
        "false" => return Value::Bool(false),
        _ => {}
    }
    let numeric = !s.is_empty()
        && s.bytes().all(|c| c.is_ascii_digit() || matches!(c, b'+' | b'-' | b'.' | b'e' | b'E'));
    if !numeric {
        return s.into();
    }
    if let Ok(i) = s.parse::<i64>() {
        return Value::Int(i);
    }
    match s.parse::<f32>() {
        // The shortest decimal of the f32, not its exact f64 expansion.
        Ok(f) if f.is_finite() => f.to_string().parse().map_or_else(|_| s.into(), Value::Float),
        _ => s.into(),
    }
}

fn props_value(p: Option<&DictRef>) -> Dict {
    p.map(|p| p.iter().map(|(k, v)| (k.to_string(), prop_value(v))).collect()).unwrap_or_default()
}

type Bound = (Box<dyn pw::proxy::Listener>, Box<dyn pw::proxy::ProxyT>);

/// One connection's bookkeeping (loop thread only).
#[derive(Default)]
struct Conn {
    // Listener before proxy: dropped in that order.
    bound: HashMap<u32, Bound>,
    /// Bound objects whose info has not arrived yet.
    pending: HashSet<u32>,
    /// Sync requests by the sequence number they wait for.
    syncs: Vec<(i32, u8, mpsc::Sender<bool>)>,
}

fn serve(shared: &Arc<Shared>, rx: pw::channel::Receiver<Request>) {
    pw::init();
    let main = match pw::main_loop::MainLoopRc::new(None) {
        Ok(m) => m,
        Err(e) => {
            log::error!("PipeWire loop: {e}");
            return;
        }
    };
    let stop = Rc::new(Cell::new(false));
    // The connection requests go to; None while disconnected.
    let current: Rc<RefCell<Option<Session>>> = Rc::default();

    let _rx = rx.attach(main.loop_(), {
        let (main, stop, current) = (main.clone(), stop.clone(), current.clone());
        let shared = shared.clone();
        move |req| {
            let cur = current.borrow();
            match (req, cur.as_ref()) {
                (Request::Stop, _) => {
                    stop.set(true);
                    main.quit();
                }
                (Request::Sync(tx), Some(s)) => s.sync(3, tx),
                (Request::Unlink(o, i, tx), Some(s)) => {
                    let id = find_link(&shared.lock().objects, o, i);
                    if let Some(id) = id {
                        s.registry.destroy_global(id);
                    }
                    let _ = tx.send(id.is_some());
                }
                (Request::Sync(tx) | Request::Unlink(_, _, tx), None) => {
                    let _ = tx.send(false);
                }
            }
        }
    });

    let mut logged = false;
    while !stop.get() {
        match connect(&main, shared) {
            Ok((session, listeners)) => {
                logged = false;
                // Connected once the first full picture is in.
                session.sync(3, mpsc::channel().0);
                *current.borrow_mut() = Some(session);
                main.run();
                let gone = current.borrow_mut().take();
                shared.update(|st| {
                    st.objects.clear();
                    std::mem::take(&mut st.connected)
                });
                drop(listeners);
                if let Some(s) = gone {
                    let conn = std::mem::take(&mut *s.conn.borrow_mut());
                    for (_, _, tx) in conn.syncs {
                        let _ = tx.send(false);
                    }
                }
            }
            Err(e) if !logged => {
                logged = true;
                log::warn!("PipeWire is not reachable: {e}");
            }
            Err(_) => {}
        }
        if !stop.get() {
            let m = main.clone();
            let timer = main.loop_().add_timer(move |_| m.quit());
            let _ = timer.update_timer(Some(RECONNECT), None).into_result();
            main.run();
        }
    }
}

fn find_link(objects: &BTreeMap<u32, Arc<Value>>, out: u32, input: u32) -> Option<u32> {
    objects.iter().find_map(|(id, o)| {
        let info = o.get("info");
        (o.get("type").as_str() == Some(LINK)
            && info.get("output-port-id").as_i64() == Some(out as i64)
            && info.get("input-port-id").as_i64() == Some(input as i64))
        .then_some(*id)
    })
}

const LINK: &str = "PipeWire:Interface:Link";

struct Session {
    conn: Rc<RefCell<Conn>>,
    registry: pw::registry::RegistryRc,
    core: pw::core::CoreRc,
}

impl Session {
    fn sync(&self, rounds: u8, tx: mpsc::Sender<bool>) {
        request_sync(&self.core, &self.conn, rounds, tx);
    }
}

fn request_sync(core: &pw::core::CoreRc, conn: &RefCell<Conn>, rounds: u8, tx: mpsc::Sender<bool>) {
    match core.sync(0) {
        Ok(seq) => conn.borrow_mut().syncs.push((seq.raw(), rounds, tx)),
        Err(_) => {
            let _ = tx.send(false);
        }
    }
}

type Listeners = (pw::registry::Listener, pw::core::Listener);

fn connect(
    main: &pw::main_loop::MainLoopRc, shared: &Arc<Shared>,
) -> Result<(Session, Listeners), pw::Error> {
    let props = pw::properties::properties! {
        *pw::keys::APP_NAME => "Arctis Sound Manager",
        "remote.intention" => "manager",
    };
    let context = pw::context::ContextRc::new(main, None)?;
    let core = context.connect_rc(Some(props))?;
    let registry = core.get_registry_rc()?;
    let conn: Rc<RefCell<Conn>> = Rc::default();

    let core_listener = core
        .add_listener_local()
        .done({
            let (conn, shared) = (conn.clone(), shared.clone());
            let weak = core.downgrade();
            move |id, seq| {
                if id != pw::core::PW_ID_CORE {
                    return;
                }
                let (due, settled) = {
                    let mut c = conn.borrow_mut();
                    let settled = c.pending.is_empty();
                    let all = std::mem::take(&mut c.syncs);
                    let (due, keep): (Vec<_>, Vec<_>) =
                        all.into_iter().partition(|(s, ..)| *s == seq.raw());
                    c.syncs = keep;
                    (due, settled)
                };
                for (_, rounds, tx) in due {
                    // Objects bound during this round answer in the next.
                    if !settled && rounds > 1
                        && let Some(core) = weak.upgrade()
                    {
                        request_sync(&core, &conn, rounds - 1, tx);
                        continue;
                    }
                    shared.update(|st| !std::mem::replace(&mut st.connected, true));
                    let _ = tx.send(true);
                }
            }
        })
        .error({
            let main = main.clone();
            move |id, _seq, res, msg| {
                // Anything else is about one request, mostly an object that
                // vanished as we bound it. That comes with the core's id too.
                if id == pw::core::PW_ID_CORE && res == -libc::EPIPE {
                    log::debug!("PipeWire connection lost: {msg} ({res})");
                    main.quit();
                } else {
                    log::debug!("PipeWire: {msg} ({res}, id {id})");
                }
            }
        })
        .register();

    let registry_listener = registry
        .add_listener_local()
        .global({
            let (conn, shared, weak) = (conn.clone(), shared.clone(), registry.downgrade());
            move |obj| {
                let Some(registry) = weak.upgrade() else { return };
                let id = obj.id;
                let head = head(obj);
                let sink = Sink { id, head, conn: conn.clone(), shared: shared.clone() };
                let bound = match obj.type_ {
                    ObjectType::Node => bind_node(&registry, obj, sink),
                    ObjectType::Port => bind_port(&registry, obj, sink),
                    ObjectType::Link => bind_link(&registry, obj, sink),
                    ObjectType::Client => bind_client(&registry, obj, sink),
                    ObjectType::Device => bind_device(&registry, obj, sink),
                    _ => return,
                };
                if let Ok(b) = bound {
                    let mut c = conn.borrow_mut();
                    c.pending.insert(id);
                    let old = c.bound.insert(id, b);
                    drop(c);
                    drop(old);
                }
            }
        })
        .global_remove({
            let (conn, shared) = (conn.clone(), shared.clone());
            move |id| {
                let old = {
                    let mut c = conn.borrow_mut();
                    c.pending.remove(&id);
                    c.bound.remove(&id)
                };
                drop(old);
                shared.update(|st| st.objects.remove(&id).is_some_and(|o| is_graph(&o)));
            }
        })
        .register();

    Ok((Session { conn, registry, core }, (registry_listener, core_listener)))
}

/// Whether an object is part of the wiring (its changes bump the generation).
fn is_graph(o: &Value) -> bool {
    matches!(
        o.get("type").as_str(),
        Some("PipeWire:Interface:Node" | "PipeWire:Interface:Port" | "PipeWire:Interface:Link")
    )
}

type Global<'a> = pw::registry::GlobalObject<&'a DictRef>;

/// Everything of a dump entry but its info.
fn head(obj: &Global) -> Dict {
    use pw::permissions::PermissionFlags as P;
    let perms: Vec<&str> = [(P::R, "r"), (P::W, "w"), (P::X, "x"), (P::M, "m"), (P::L, "l")]
        .into_iter()
        .filter(|(f, _)| obj.permissions.contains(*f))
        .map(|(_, n)| n)
        .collect();
    dict! {
        "id" => obj.id, "type" => obj.type_.to_str(), "version" => obj.version, "permissions" => perms,
    }
}

/// Where an object's info events go.
struct Sink {
    id: u32,
    head: Dict,
    conn: Rc<RefCell<Conn>>,
    shared: Arc<Shared>,
}

impl Sink {
    /// `props` is None when this event did not carry them: keep the old.
    fn put(&self, mut info: Dict, props: Option<Dict>) {
        self.conn.borrow_mut().pending.remove(&self.id);
        self.shared.update(|st| {
            let old = st.objects.get(&self.id);
            let old_props = old.map(|o| o.get("info").get("props"));
            let props = match props {
                Some(p) => Value::Dict(p),
                None => old_props.cloned().unwrap_or_else(|| Value::Dict(Dict::new())),
            };
            let rewired = old_props != Some(&props);
            info.insert("props".into(), props);
            let mut o = self.head.clone();
            o.insert("info".into(), Value::Dict(info));
            let o = Value::Dict(o);
            let bump = rewired && is_graph(&o);
            st.objects.insert(self.id, Arc::new(o));
            bump
        });
    }
}

fn state_value(name: &str, error: Option<&str>) -> (Value, Value) {
    (name.into(), error.into())
}

fn bind_node(
    r: &pw::registry::RegistryRc, obj: &Global, sink: Sink,
) -> Result<Bound, pw::Error> {
    use pw::node::{NodeChangeMask, NodeState};
    let p: pw::node::Node = r.bind(obj)?;
    let l = p
        .add_listener_local()
        .info(move |i| {
            let (state, error) = match i.state() {
                NodeState::Error(e) => state_value("error", Some(e)),
                NodeState::Creating => state_value("creating", None),
                NodeState::Suspended => state_value("suspended", None),
                NodeState::Idle => state_value("idle", None),
                NodeState::Running => state_value("running", None),
            };
            let props =
                i.change_mask().contains(NodeChangeMask::PROPS).then(|| props_value(i.props()));
            sink.put(
                dict! {
                    "max-input-ports" => i.max_input_ports(), "max-output-ports" => i.max_output_ports(),
                    "n-input-ports" => i.n_input_ports(), "n-output-ports" => i.n_output_ports(),
                    "state" => state, "error" => error,
                },
                props,
            );
        })
        .register();
    Ok((Box::new(l), Box::new(p)))
}

fn bind_port(
    r: &pw::registry::RegistryRc, obj: &Global, sink: Sink,
) -> Result<Bound, pw::Error> {
    use pw::port::PortChangeMask;
    let p: pw::port::Port = r.bind(obj)?;
    let l = p
        .add_listener_local()
        .info(move |i| {
            let dir = if i.direction() == pw::spa::utils::Direction::Input { "input" } else { "output" };
            let props =
                i.change_mask().contains(PortChangeMask::PROPS).then(|| props_value(i.props()));
            sink.put(dict! {"direction" => dir}, props);
        })
        .register();
    Ok((Box::new(l), Box::new(p)))
}

fn bind_link(
    r: &pw::registry::RegistryRc, obj: &Global, sink: Sink,
) -> Result<Bound, pw::Error> {
    use pw::link::{LinkChangeMask, LinkState};
    let p: pw::link::Link = r.bind(obj)?;
    let l = p
        .add_listener_local()
        .info(move |i| {
            let (state, error) = match i.state() {
                LinkState::Error(e) => state_value("error", Some(e)),
                LinkState::Unlinked => state_value("unlinked", None),
                LinkState::Init => state_value("init", None),
                LinkState::Negotiating => state_value("negotiating", None),
                LinkState::Allocating => state_value("allocating", None),
                LinkState::Paused => state_value("paused", None),
                LinkState::Active => state_value("active", None),
            };
            let props =
                i.change_mask().contains(LinkChangeMask::PROPS).then(|| props_value(i.props()));
            sink.put(
                dict! {
                    "output-node-id" => i.output_node_id(), "output-port-id" => i.output_port_id(),
                    "input-node-id" => i.input_node_id(), "input-port-id" => i.input_port_id(),
                    "state" => state, "error" => error,
                },
                props,
            );
        })
        .register();
    Ok((Box::new(l), Box::new(p)))
}

fn bind_client(
    r: &pw::registry::RegistryRc, obj: &Global, sink: Sink,
) -> Result<Bound, pw::Error> {
    use pw::client::ClientChangeMask;
    let p: pw::client::Client = r.bind(obj)?;
    let l = p
        .add_listener_local()
        .info(move |i| {
            let props =
                i.change_mask().contains(ClientChangeMask::PROPS).then(|| props_value(i.props()));
            sink.put(Dict::new(), props);
        })
        .register();
    Ok((Box::new(l), Box::new(p)))
}

fn bind_device(
    r: &pw::registry::RegistryRc, obj: &Global, sink: Sink,
) -> Result<Bound, pw::Error> {
    use pw::device::DeviceChangeMask;
    let p: pw::device::Device = r.bind(obj)?;
    let l = p
        .add_listener_local()
        .info(move |i| {
            let props =
                i.change_mask().contains(DeviceChangeMask::PROPS).then(|| props_value(i.props()));
            sink.put(Dict::new(), props);
        })
        .register();
    Ok((Box::new(l), Box::new(p)))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn typed_props() {
        assert_eq!(prop_value("12"), Value::Int(12));
        assert_eq!(prop_value("0.3"), Value::Float(0.3));
        assert_eq!(prop_value("true"), Value::Bool(true));
        for s in ["", "nan", "inf", "1/48000", "Arctis_Game", "hw:1"] {
            assert_eq!(prop_value(s), Value::from(s));
        }
    }
}
