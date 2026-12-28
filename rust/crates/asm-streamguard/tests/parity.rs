//! Replays the data recorded from the Python implementation.

use asm_base::{Value, logging, singleton};
use asm_pwlive::Dump;
use asm_streamguard::service::{Graph, Guard};
use asm_streamguard::*;
use std::collections::HashSet;
use std::io::Read;
use std::path::Path;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;

fn parity() -> Value {
    let p = Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../../../go/internal/streamguard/testdata/parity.json.gz");
    let mut s = String::new();
    flate2::read::GzDecoder::new(std::fs::File::open(p).unwrap()).read_to_string(&mut s).unwrap();
    Value::loads(&s).unwrap()
}

fn list<'a>(v: &'a Value, k: &str) -> &'a [Value] {
    v.get(k).as_list().unwrap_or(&[])
}
fn strs(v: &Value, k: &str) -> Vec<String> {
    list(v, k).iter().map(|s| s.as_str().unwrap().to_string()).collect()
}
fn ints(v: &Value, k: &str) -> Vec<i64> {
    list(v, k).iter().map(|s| s.as_i64().unwrap()).collect()
}
fn dump(v: &Value) -> Dump {
    v.as_list().unwrap().iter().cloned().map(Arc::new).collect()
}

/// (Python level, message) with the exception text blanked.
fn norm(level: i64, msg: &str, home: &str) -> (i64, String) {
    let msg = msg.replace(home, "HOME");
    match (msg.starts_with("Unreadable "), msg.find(" (")) {
        (true, Some(i)) => (level, format!("{} (…)", &msg[..i])),
        _ => (level, msg),
    }
}
fn got_logs(l: Vec<(log::Level, String)>, home: &str) -> Vec<(i64, String)> {
    l.iter()
        .map(|(lv, m)| {
            let n = match lv {
                log::Level::Error => 40,
                log::Level::Warn => 30,
                log::Level::Info => 20,
                _ => 10,
            };
            norm(n, m, home)
        })
        .collect()
}
fn want_logs(v: &Value, home: &str) -> Vec<(i64, String)> {
    list(v, "logs")
        .iter()
        .map(|e| norm(e.get("level").as_i64().unwrap(), e.get("msg").as_str().unwrap(), home))
        .collect()
}

#[test]
fn channels_and_levels() {
    let p = parity();
    let want = p.get("channel_sinks").as_dict().unwrap();
    assert_eq!(want.len(), CHANNEL_SINKS.len());
    for (c, s) in CHANNEL_SINKS {
        assert_eq!(strs(p.get("channel_sinks"), c), s);
    }
    for c in list(&p, "levels") {
        let env = c.get("env").as_str().unwrap();
        assert_eq!(logging::resolve_level(env, 20), c.get("level").as_i64().unwrap(), "{env:?}");
    }
}

#[test]
fn configs() {
    let p = parity();
    let dir = tempfile::tempdir().unwrap();
    for c in list(&p, "configs") {
        let cfg = GuardConfig::new(c.get("enabled").truthy(), &strs(c, "channels"));
        assert_eq!(cfg.channels, strs(c, "kept"));
        let mut allowed: Vec<_> = cfg.allowed_sinks().into_iter().collect();
        allowed.sort();
        let mut want = strs(c, "allowed");
        want.sort();
        assert_eq!(allowed, want);
        assert_eq!(cfg.to_string(), c.get("repr").as_str().unwrap());
        let path = dir.path().join("a/b/stream_guard.json");
        cfg.save(&path).unwrap();
        assert_eq!(std::fs::read_to_string(&path).unwrap(), c.get("saved").as_str().unwrap());
        assert!(!path.with_extension("tmp").exists());
        assert_eq!(GuardConfig::load(&path), cfg);
    }
}

#[test]
fn loads() {
    let p = parity();
    let py_home = p.get("home").as_str().unwrap();
    let (mut n, mut tolerated) = (0, 0);
    for c in list(&p, "loads") {
        let home = tempfile::tempdir().unwrap();
        let h = home.path().to_str().unwrap();
        let path = c.get("path").as_str().unwrap().replacen(py_home, h, 1);
        let path = Path::new(&path);
        std::fs::create_dir_all(path.parent().unwrap()).unwrap();
        match c.get("text").as_str() {
            None => {}
            Some("DIR") => std::fs::create_dir(path).unwrap(),
            Some(t) if c.get("bytes").truthy() => {
                std::fs::write(path, t.chars().map(|c| c as u8).collect::<Vec<_>>()).unwrap()
            }
            Some(t) => std::fs::write(path, t).unwrap(),
        }
        let (cfg, logs) = logging::capture(|| GuardConfig::load(path));
        let want = c.get("result");
        if want.get("error").truthy() {
            // Python (and Go) raised on a list among the channels, which
            // left the share unguarded. Here the entry is skipped.
            assert!(cfg.enabled);
            tolerated += 1;
            continue;
        }
        assert_eq!((cfg.enabled, cfg.channels), (want.get("enabled").truthy(), strs(want, "channels")), "{c:?}");
        assert_eq!(got_logs(logs, h), want_logs(c, py_home), "{c:?}");
        n += 1;
    }
    assert!(n > 10 && tolerated > 0, "{n} {tolerated}");
}

#[test]
fn decisions() {
    let p = parity();
    let mut n = 0;
    for c in list(&p, "decisions") {
        let d = dump(c.get("dump"));
        let allowed = strs(c, "allowed");
        let allowed: HashSet<&str> = allowed.iter().map(String::as_str).collect();
        let cut = links_to_cut(&d, &allowed);
        if c.get("error").is_null() {
            assert_eq!(cut, ints(c, "cut"), "{}", c.get("dump").dumps());
        }
        let ids = ints(c, "ids");
        // Object ids that are floats or booleans never occur on a graph.
        let odd = d.iter().any(|o| matches!(o.get("id"), Value::Float(_) | Value::Bool(_)));
        if !odd {
            let ports: Vec<_> = list(c, "ports")
                .iter()
                .map(|p| (p.as_list().unwrap()[0].as_i64().unwrap(), p.as_list().unwrap()[1].as_i64().unwrap()))
                .collect();
            assert_eq!(link_ports(&d, &ids), ports);
        }
        assert_eq!(describe_cut(&d, &ids), strs(c, "describe"));
        assert_eq!(capture_node_present(&d), c.get("present").truthy());
        n += 1;
    }
    assert!(n > 20);
}

#[test]
fn single_instance() {
    let p = parity();
    let me = p.get("self_pid").as_i64().unwrap();
    for (i, c) in list(&p, "singleton").iter().enumerate() {
        let tmp = tempfile::tempdir().unwrap();
        let pid_file = tmp.path().join("run/x.pid");
        if let Some(t) = c.get("content").as_str() {
            std::fs::create_dir_all(pid_file.parent().unwrap()).unwrap();
            std::fs::write(&pid_file, t).unwrap();
        }
        let proc = tmp.path().join("proc");
        if let Some(t) = c.get("cmdline").as_str() {
            for pid in ["4242", "-1"] {
                std::fs::create_dir_all(proc.join(pid)).unwrap();
                std::fs::write(proc.join(pid).join("cmdline"), t).unwrap();
            }
        }
        let (ok, logs) = logging::capture(|| {
            singleton::acquire(&pid_file, &["asm-stream-guard"], &proc, me).unwrap()
        });
        assert_eq!(ok, c.get("ok").truthy(), "case {i}");
        let after = std::fs::read_to_string(&pid_file).ok().map(|s| s.replace(&me.to_string(), "SELF"));
        assert_eq!(after.as_deref(), c.get("after").as_str(), "case {i}");
        assert_eq!(got_logs(logs, "\0"), want_logs(c, "\0"), "case {i}");
    }
}

// ── the loop ────────────────────────────────────────────────────────────────

/// A graph that plays steps: each wait takes the next one.
struct Script {
    steps: Mutex<Vec<Option<Dump>>>,
    now: Mutex<(u64, Dump)>,
    log: Mutex<Vec<String>>,
    stop: Arc<AtomicBool>,
}
#[derive(Clone)]
struct Player(Arc<Script>);
impl std::ops::Deref for Player {
    type Target = Script;
    fn deref(&self) -> &Script {
        &self.0
    }
}
impl Graph for Player {
    fn snapshot(&self) -> (u64, Dump) {
        self.now.lock().unwrap().clone()
    }
    fn wait_change(&self, seen: u64, t: Duration) -> u64 {
        self.log.lock().unwrap().push(format!("wait {}", t.as_millis()));
        let mut steps = self.steps.lock().unwrap();
        if steps.is_empty() {
            self.stop.store(true, Ordering::Relaxed);
            return seen;
        }
        let mut now = self.now.lock().unwrap();
        if let Some(d) = steps.remove(0) {
            *now = (now.0 + 1, d);
        }
        now.0
    }
    fn unlink(&self, o: u32, i: u32) -> bool {
        self.log.lock().unwrap().push(format!("unlink {o} {i}"));
        true
    }
}

fn graph(nodes: &[(i64, &str)], links: &[(i64, i64, i64)]) -> Dump {
    let mut out = String::from("[");
    for (id, n) in nodes {
        out += &format!(r#"{{"id":{id},"type":"PipeWire:Interface:Node","info":{{"props":{{"node.name":"{n}"}}}}}},"#);
    }
    for (id, o, i) in links {
        out += &format!(
            r#"{{"id":{id},"type":"PipeWire:Interface:Link","info":{{"props":{{"link.output.node":{o},"link.input.node":{i},"link.output.port":{o}1,"link.input.port":{i}1}}}}}},"#
        );
    }
    dump(&Value::loads(&(out.trim_end_matches(',').to_string() + "]")).unwrap())
}

fn play(config: Option<&str>, steps: Vec<Option<Dump>>) -> Vec<String> {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("stream_guard.json");
    if let Some(c) = config {
        std::fs::write(&path, c).unwrap();
    }
    let stop = Arc::new(AtomicBool::new(false));
    let g = Player(Arc::new(Script {
        steps: Mutex::new(steps),
        now: Mutex::new((0, graph(&[], &[]))),
        log: Mutex::default(),
        stop: stop.clone(),
    }));
    logging::capture(|| Guard::new(g.clone(), path).run(&stop));
    std::mem::take(&mut *g.log.lock().unwrap())
}

const NODES: [(i64, &str); 4] = [(1, "Arctis_Game"), (2, "discord_capture"), (3, "game"), (4, "firefox")];

#[test]
fn cuts_only_what_is_not_allowed_after_settling() {
    // The game's link into the share comes before the one into its channel.
    let early = graph(&NODES, &[(10, 3, 2), (11, 4, 2)]);
    let full = graph(&NODES, &[(10, 3, 2), (11, 4, 2), (12, 3, 1)]);
    let log = play(None, vec![Some(early), Some(full), None]);
    assert_eq!(log, ["wait 60000", "wait 80", "wait 80", "unlink 41 21", "wait 5000"]);
}

#[test]
fn idle_without_a_share_and_off_when_disabled() {
    let calm = graph(&NODES[2..], &[]);
    assert_eq!(play(None, vec![Some(calm)]), ["wait 60000", "wait 60000"]);
    let leak = graph(&NODES, &[(11, 4, 2)]);
    let log = play(Some(r#"{"enabled": false}"#), vec![Some(leak), None]);
    assert!(!log.iter().any(|l| l.starts_with("unlink")), "{log:?}");
}
