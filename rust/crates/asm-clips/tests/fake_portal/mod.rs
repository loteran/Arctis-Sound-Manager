//! A stand-in for the desktop portal, on the sandbox's own session bus.

use std::collections::HashMap;
use std::os::fd::OwnedFd;
use std::os::unix::net::UnixStream;
use std::path::Path;
use std::process::{Child, Command, Stdio};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};
use zbus::blocking::{Connection, MessageIterator, connection};
use zbus::message::{Message, Type};
use zbus::zvariant::{Fd, ObjectPath, OwnedValue, Value};

type Options = HashMap<String, OwnedValue>;
type Results<'a> = HashMap<&'a str, Value<'a>>;

/// How the portal behaves; tests change it as they go.
pub struct Script {
    /// The answer to what asks the user, or None for a dialog left open.
    pub answer: Option<u32>,
    pub restore_token: &'static str,
    /// The stream Start hands out, and the PipeWire connection to it.
    pub node: u32,
    pub remote: Box<dyn Fn() -> OwnedFd + Send>,
    /// Every call: its name, with the options that matter.
    pub calls: Vec<String>,
    pub shortcut_session: String,
    /// What BindShortcuts was given: `id=preferred key`.
    pub shortcuts: Vec<String>,
}

pub struct Portal {
    conn: Connection,
    pub script: Arc<Mutex<Script>>,
}

fn shown(v: &Value) -> String {
    match v {
        Value::Str(s) => s.to_string(),
        Value::Bool(b) => b.to_string(),
        Value::U32(n) => n.to_string(),
        v => format!("{v:?}"),
    }
}

impl Portal {
    pub fn start() -> Portal {
        let name = "org.freedesktop.portal.Desktop";
        let conn = connection::Builder::session().unwrap().name(name).unwrap().build().unwrap();
        let script = Arc::new(Mutex::new(Script {
            answer: Some(0),
            restore_token: "tok",
            node: 9999, // which there is not
            remote: Box::new(|| {
                let run = std::env::var("XDG_RUNTIME_DIR").unwrap();
                UnixStream::connect(Path::new(&run).join("pipewire-0")).unwrap().into()
            }),
            calls: Vec::new(),
            shortcut_session: String::new(),
            shortcuts: Vec::new(),
        }));
        let (messages, c, s) = (MessageIterator::from(&conn), conn.clone(), script.clone());
        std::thread::spawn(move || {
            for m in messages.flatten().filter(|m| m.message_type() == Type::MethodCall) {
                serve(&c, &mut s.lock().unwrap(), &m);
            }
        });
        Portal { conn, script }
    }

    /// The calls since the last time.
    pub fn calls(&self) -> Vec<String> {
        std::mem::take(&mut self.script.lock().unwrap().calls)
    }

    #[track_caller]
    pub fn wait_call(&self, name: &str) {
        let t = Instant::now();
        while !self.script.lock().unwrap().calls.iter().any(|c| c.starts_with(name)) {
            assert!(t.elapsed() < Duration::from_secs(5), "no call of {name}");
            std::thread::sleep(Duration::from_millis(5));
        }
    }

    pub fn signal<B>(&self, member: &str, body: &B)
    where
        B: zbus::export::serde::Serialize + zbus::zvariant::DynamicType,
    {
        let path = "/org/freedesktop/portal/desktop";
        let interface = "org.freedesktop.portal.GlobalShortcuts";
        self.conn.emit_signal(None::<&str>, path, interface, member, body).unwrap();
    }
}

fn serve(conn: &Connection, script: &mut Script, m: &Message) {
    let h = m.header();
    let method = h.member().unwrap().to_string();
    let sender = h.sender().unwrap().to_string();
    let body = m.body();
    let options: Options = match method.as_str() {
        "CreateSession" => body.deserialize().unwrap(),
        "SelectSources" => body.deserialize::<(ObjectPath, Options)>().unwrap().1,
        "Start" => body.deserialize::<(ObjectPath, &str, Options)>().unwrap().2,
        "OpenFile" => body.deserialize::<(&str, &str, Options)>().unwrap().2,
        "BindShortcuts" => {
            let (session, all, _, o): (ObjectPath, Vec<(String, Options)>, &str, Options) =
                body.deserialize().unwrap();
            script.shortcut_session = session.to_string();
            let key = |about: &Options| about.get("preferred_trigger").map(|v| shown(v)).unwrap_or_default();
            script.shortcuts = all.iter().map(|(id, about)| format!("{id}={}", key(about))).collect();
            o
        }
        _ => Options::new(),
    };
    let mut told: Vec<String> = options
        .iter()
        .filter(|(k, _)| !k.contains("handle_token") && *k != "current_folder")
        .map(|(k, v)| format!("{k}={}", shown(v)))
        .collect();
    told.sort();
    let interface = h.interface().map(|i| i.to_string()).unwrap_or_default();
    let interface = interface.rsplit('.').next().unwrap_or_default();
    script.calls.push(format!("{interface}.{method} {}", told.join(" ")).trim().to_string());

    let me = sender.trim_start_matches(':').replace('.', "_");
    let object = |kind: &str, token: &str| {
        format!("/org/freedesktop/portal/desktop/{kind}/{me}/{}", shown(&options[token]))
    };
    let mut results = Results::new();
    let mut code = script.answer;
    match method.as_str() {
        "Get" => return conn.reply(&h, &Value::from(5u32)).unwrap(),
        "Close" | "ConfigureShortcuts" => return conn.reply(&h, &()).unwrap(),
        "OpenPipeWireRemote" => return conn.reply(&h, &Fd::from((script.remote)())).unwrap(),
        "CreateSession" => {
            results.insert("session_handle", object("session", "session_handle_token").into());
            code = Some(0);
        }
        "Start" => {
            let stream = (script.node, HashMap::<String, Value>::new());
            results.insert("streams", vec![stream].into());
            results.insert("restore_token", script.restore_token.into());
        }
        "OpenFile" => drop(results.insert("uris", vec!["file:///tmp/a%20b"].into())),
        "BindShortcuts" => {
            let bound = |s: &String| {
                let id = s.split('=').next().unwrap().to_string();
                let key = if id == "save-clip" { "Alt+F" } else { "F9" };
                (id, HashMap::from([("trigger_description".to_string(), Value::from(key))]))
            };
            results.insert("shortcuts", script.shortcuts.iter().map(bound).collect::<Vec<_>>().into());
        }
        _ => code = Some(0),
    }
    let request = object("request", "handle_token");
    let path = ObjectPath::try_from(request.as_str()).unwrap();
    // The answer first: a client has to be listening before it asks.
    if let Some(code) = code {
        let interface = "org.freedesktop.portal.Request";
        conn.emit_signal(Some(&*sender), &path, interface, "Response", &(code, results)).unwrap();
    }
    conn.reply(&h, &path).unwrap();
}

/// The sandbox has process ids of its own, the first one bubblewrap's; and
/// the bus must be one that cannot start the real portal.
pub fn in_sandbox() -> bool {
    let bwrap = std::fs::read_to_string("/proc/1/comm").is_ok_and(|c| c.trim() == "bwrap");
    let activatable = || {
        let bus = zbus::blocking::Connection::session().unwrap();
        let bus = zbus::blocking::fdo::DBusProxy::new(&bus).unwrap();
        bus.list_activatable_names().unwrap()
    };
    bwrap && activatable().iter().all(|n| !n.contains("portal"))
}

/// A gst-launch that ends with the test.
pub struct Playing(Child);
impl Playing {
    pub fn launch(pipeline: &str) -> Self {
        let mut c = Command::new("gst-launch-1.0");
        c.arg("-q").args(pipeline.split(' ')).stdout(Stdio::null());
        Playing(c.spawn().unwrap())
    }
}
impl Drop for Playing {
    fn drop(&mut self) {
        let _ = self.0.kill();
        let _ = self.0.wait();
    }
}

pub fn output(program: &str, args: &[&str]) -> String {
    let out = Command::new(program).args(args).output().unwrap();
    assert!(out.status.success(), "{program}: {}", String::from_utf8_lossy(&out.stderr));
    String::from_utf8(out.stdout).unwrap()
}

/// The id of a PipeWire node.
fn node(name: &str) -> Option<u32> {
    let dump = asm_base::Value::loads(&output("pw-dump", &[])).ok()?;
    let named = |o: &&asm_base::Value| {
        o.get("info").get("props").get("node.name").as_str() == Some(name)
    };
    dump.as_list()?.iter().find(named)?.get("id").as_i64().map(|i| i as u32)
}

/// A moving picture as a PipeWire node, in place of a window; and its id.
pub fn test_screen() -> (Playing, u32) {
    let playing = Playing::launch(
        "videotestsrc is-live=true ! video/x-raw,format=BGRx,width=640,height=480,framerate=30/1 \
         ! pipewiresink mode=provide stream-properties=p,node.name=test-screen,media.class=Video/Source",
    );
    let t = Instant::now();
    loop {
        if let Some(id) = node("test-screen") {
            return (playing, id);
        }
        assert!(t.elapsed() < Duration::from_secs(10), "no test screen");
        std::thread::sleep(Duration::from_millis(50));
    }
}
