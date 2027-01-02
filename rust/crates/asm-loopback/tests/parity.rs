//! Replays the data recorded from the Python implementation.

use anyhow::{Result, bail};
use asm_base::{Clock, Value};
use asm_loopback::*;
use std::collections::HashMap;
use std::io;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex, MutexGuard};

fn parity() -> Value {
    let p = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../../go/internal/loopback/testdata/parity.json");
    // The program always exists in reality, so its path can be resolved.
    let text = std::fs::read_to_string(p).unwrap().replace("/bin/../bin/", "/bin/");
    Value::loads(&text).unwrap()
}
fn list<'a>(v: &'a Value, k: &str) -> &'a [Value] {
    v.get(k).as_list().unwrap_or(&[])
}
fn text(v: &Value) -> String {
    v.as_str().unwrap_or("").to_string()
}
fn strs(v: &Value) -> Vec<String> {
    v.as_list().unwrap_or(&[]).iter().map(text).collect()
}
fn bytes(v: &Value) -> Vec<u8> {
    v.as_list().unwrap().iter().map(|b| b.as_i64().unwrap() as u8).collect()
}
fn row<const N: usize>(v: [Value; N]) -> Value {
    Value::List(v.into())
}
fn ns(seconds: f64) -> Value {
    ((seconds * 1e9).round() as i64).into()
}
fn seconds(v: &Value) -> f64 {
    v.as_i64().unwrap() as f64 / 1e9
}
fn spec(v: &Value) -> Spec {
    let s = |k: &str| text(v.get(k));
    Spec {
        channel: s("channel"),
        capture_name: s("capture_name"),
        playback_name: s("playback_name"),
        target: s("target"),
        description: s("description"),
        surround: v.get("surround").truthy(),
    }
}
fn specs(v: &Value) -> Vec<Spec> {
    v.as_list().unwrap_or(&[]).iter().map(spec).collect()
}

#[test]
fn specs_and_argv() {
    for c in list(&parity(), "make_specs") {
        let s = |k: &str| text(c.get(k));
        let got = make_specs(c.get("sonar").truthy(), &s("game"), &s("chat"), &s("dev"), c.get("aux").truthy());
        assert_eq!(got, specs(c.get("specs")));
        for (spec, argv) in got.iter().zip(list(c, "argv")) {
            assert_eq!(build_argv(&s("exe"), spec), strs(argv));
        }
    }
}

#[test]
fn capture_names() {
    for c in list(&parity(), "capture_name") {
        assert_eq!(capture_node_name(&strs(c.get("argv"))), c.get("name").as_str());
    }
}

// ── a fake operating system ─────────────────────────────────────────────

#[derive(Clone, Default)]
struct FakeProc {
    cmdline: Option<Vec<u8>>,
    exe: Option<String>,
    uid: Option<i64>,
    behavior: String,
    dead: bool,
    rc: i32,
    termed: bool,
    countdown: Option<i64>,
}

#[derive(Default)]
struct State {
    entries: Vec<String>,
    procs: HashMap<i32, FakeProc>,
    now: i64,
    events: Vec<Value>,
    next_pid: i32,
    next_behavior: Vec<String>,
    spawn_fail: i64,
}

#[derive(Clone)]
struct World {
    json: Value,
    m: Arc<Mutex<State>>,
}

fn errno(n: i32) -> io::Error {
    io::Error::from_raw_os_error(n)
}

fn fake_proc(v: &Value) -> FakeProc {
    FakeProc {
        cmdline: (!v.get("cmdline").is_null()).then(|| bytes(v.get("cmdline"))),
        exe: v.get("exe").as_str().map(str::to_string),
        uid: v.get("uid").as_i64(),
        behavior: v.get("behavior").as_str().unwrap_or("term").into(),
        ..Default::default()
    }
}

impl State {
    fn die(&mut self, pid: i32, rc: i32) {
        if let Some(p) = self.procs.get_mut(&pid) {
            (p.dead, p.rc) = (true, rc);
        }
    }
    fn signal(&mut self, pid: i32, sig: i32) -> io::Result<()> {
        let Some(p) = self.procs.get_mut(&pid).filter(|p| !p.dead) else { return Err(errno(libc::ESRCH)) };
        let b = p.behavior.clone();
        match (b.as_str(), sig) {
            ("eperm", _) => return Err(errno(libc::EPERM)),
            ("esrch", _) => {
                self.die(pid, -sig);
                return Err(errno(libc::ESRCH));
            }
            ("probe_eperm", 0) if p.termed => return Err(errno(libc::EPERM)),
            ("probe_eio", 0) if p.termed => return Err(errno(libc::EIO)),
            (_, 0) => match &mut p.countdown {
                Some(n) if *n <= 0 => {
                    self.die(pid, -15);
                    return Err(errno(libc::ESRCH));
                }
                Some(n) => *n -= 1,
                None => {}
            },
            (_, libc::SIGTERM) => {
                p.termed = true;
                if b == "term" {
                    self.die(pid, -15);
                } else if let Some(n) = b.strip_prefix("slow:") {
                    p.countdown = n.parse().ok();
                } else if b == "replace" {
                    p.cmdline = Some(b"/usr/bin/bash\0".to_vec());
                }
            }
            ("immortal", libc::SIGKILL) => {}
            ("eio_kill", libc::SIGKILL) => return Err(errno(libc::EIO)),
            _ => self.die(pid, -9),
        }
        Ok(())
    }
}

impl World {
    fn new(json: &Value) -> World {
        let procs = json.get("procs").as_dict().into_iter().flatten();
        let s = State {
            entries: strs(json.get("entries")),
            procs: procs.map(|(k, v)| (k.parse().unwrap(), fake_proc(v))).collect(),
            now: 1_000_000_000_000,
            next_pid: 4000,
            ..Default::default()
        };
        World { json: json.clone(), m: Arc::new(Mutex::new(s)) }
    }
    fn s(&self) -> MutexGuard<'_, State> {
        self.m.lock().unwrap()
    }
    fn environ(&self) -> Vec<(String, String)> {
        let l = list(&self.json, "environ").iter();
        l.map(|kv| (strs(kv)[0].clone(), strs(kv)[1].clone())).collect()
    }
    fn live<T>(&self, pid: i32, get: impl Fn(&FakeProc) -> Option<T>) -> io::Result<T> {
        let s = self.s();
        let p = s.procs.get(&pid).filter(|p| !p.dead).ok_or(errno(libc::ENOENT))?;
        get(p).ok_or(errno(libc::EACCES))
    }
    /// The environment a child with these variables gets; Null for ours.
    fn child_env(&self, env: &[(&str, String)]) -> Value {
        if env.is_empty() {
            return Value::Null;
        }
        let mut all = self.environ();
        for (k, v) in env {
            match all.iter_mut().find(|(k2, _)| k2 == k) {
                Some(e) => e.1 = v.clone(),
                None => all.push((k.to_string(), v.clone())),
            }
        }
        Value::List(all.into_iter().map(|(k, v)| row([k.into(), v.into()])).collect())
    }
}

impl Host for World {
    fn env(&self, key: &str) -> Option<String> {
        self.environ().into_iter().rfind(|(k, _)| k == key).map(|(_, v)| v)
    }
    fn uid(&self) -> u32 {
        self.json.get("uid").as_i64().unwrap_or(1000) as u32
    }
    fn pid(&self) -> i32 {
        self.json.get("pid").as_i64().unwrap_or(1) as i32
    }
    fn exists(&self, path: &str) -> bool {
        strs(self.json.get("exists")).iter().any(|p| p == path)
    }
    fn pids(&self) -> io::Result<Vec<i32>> {
        if self.json.get("list_error").truthy() {
            return Err(errno(libc::EACCES));
        }
        let s = self.s();
        let pids = s.entries.iter().filter_map(|e| e.parse().ok());
        Ok(pids.filter(|p| !s.procs.get(p).is_some_and(|p| p.dead)).collect())
    }
    fn cmdline(&self, pid: i32) -> io::Result<Vec<u8>> {
        self.live(pid, |p| p.cmdline.clone())
    }
    fn exe(&self, pid: i32) -> io::Result<PathBuf> {
        self.live(pid, |p| p.exe.clone().map(PathBuf::from))
    }
    fn owner(&self, pid: i32) -> io::Result<u32> {
        self.live(pid, |p| p.uid.map(|u| u as u32))
    }
    fn signal(&self, pid: i32, signal: i32) -> io::Result<()> {
        let mut s = self.s();
        s.events.push(row(["kill".into(), pid.into(), signal.into()]));
        s.signal(pid, signal)
    }
    fn spawn(&self, argv: &[String], env: &[(&str, String)]) -> io::Result<Box<dyn Process>> {
        let event = row(["spawn".into(), argv.to_vec().into(), self.child_env(env)]);
        let mut s = self.s();
        s.events.push(event);
        if s.spawn_fail > 0 {
            s.spawn_fail -= 1;
            return Err(errno(libc::ENOENT));
        }
        let pid = s.next_pid;
        s.next_pid += 1;
        let behavior = if s.next_behavior.is_empty() { "term".into() } else { s.next_behavior.remove(0) };
        let exe = self.json.get("child_exe").as_str().unwrap_or("/usr/bin/pw-loopback");
        let p = FakeProc {
            cmdline: Some((argv.join("\0") + "\0").into_bytes()),
            exe: Some(exe.into()),
            uid: Some(self.uid() as i64),
            behavior,
            ..Default::default()
        };
        s.procs.insert(pid, p);
        s.entries.push(pid.to_string());
        Ok(Box::new(Child { w: self.clone(), pid }))
    }
}

impl Clock for World {
    fn monotonic(&self) -> f64 {
        self.s().now as f64 / 1e9
    }
    fn sleep(&self, seconds: f64) {
        let mut s = self.s();
        s.events.push(row(["sleep".into(), ns(seconds)]));
        s.now += ns(seconds).as_i64().unwrap();
    }
    fn wall(&self) -> f64 {
        0.0
    }
}

struct Child {
    w: World,
    pid: i32,
}

impl Child {
    fn send(&mut self, event: &str, sig: i32) -> io::Result<()> {
        self.w.s().events.push(row([event.into(), self.pid.into()]));
        match self.w.s().signal(self.pid, sig) {
            Err(e) if e.raw_os_error() != Some(libc::ESRCH) => Err(e),
            _ => Ok(()),
        }
    }
}

impl Process for Child {
    fn pid(&self) -> i32 {
        self.pid
    }
    fn exit_code(&mut self) -> Option<i32> {
        let s = self.w.s();
        let p = &s.procs[&self.pid];
        p.dead.then_some(p.rc)
    }
    fn terminate(&mut self) -> io::Result<()> {
        self.send("terminate", libc::SIGTERM)
    }
    fn kill(&mut self) -> io::Result<()> {
        self.send("pkill", libc::SIGKILL)
    }
    fn wait(&mut self, seconds: f64) -> bool {
        self.w.s().events.push(row(["wait".into(), self.pid.into(), ns(seconds)]));
        self.exit_code().is_some()
    }
}

#[test]
fn sockets() {
    for c in list(&parity(), "socket") {
        let w = World::new(c);
        assert_eq!(resolve_pipewire_socket(&w).as_deref(), c.get("socket").as_str());
        assert_eq!(&w.child_env(&socket_env(&w)), c.get("env"), "{}", c.dumps());
    }
}

#[test]
fn orphans() {
    for c in list(&parity(), "orphans") {
        let w = World::new(c.get("world"));
        let exclude: Vec<i32> = list(c, "exclude").iter().map(|p| p.as_i64().unwrap() as i32).collect();
        let name = text(c.get("capture"));
        let got = find_orphans(&w, &text(c.get("exe")), &name, &exclude);
        let got: Vec<Value> = got.into_iter().map(|p| row([p.into(), name.clone().into()])).collect();
        assert_eq!(got, list(c, "found"));
    }
}

#[test]
fn ending_an_orphan() {
    for c in list(&parity(), "terminate") {
        let w = World::new(c.get("world"));
        let r = terminate_orphan(&w, &w, "/nonexistent/asm-parity/bin/pw-loopback", 77, &text(c.get("node")));
        assert_eq!(r.err().and_then(|e| e.raw_os_error()).map(i64::from), c.get("errno").as_i64());
        assert_eq!(w.s().events, list(c, "events"), "{}", c.dumps());
    }
}

#[test]
fn manager() {
    let p = parity();
    for (n, c) in list(&p, "manager").iter().enumerate() {
        let w = World::new(c.get("world"));
        let m = Manager::new(Arc::new(w.clone()), Arc::new(w.clone()), text(c.get("exe")));
        let done = |r: io::Result<()>| -> Value {
            r.map_or_else(|e| format!("error:{}", e.raw_os_error().unwrap()), |()| "ok".into()).into()
        };
        let mut pids: HashMap<String, i32> = HashMap::new();
        for (op, want) in list(c, "ops").iter().zip(list(c, "results")) {
            let op = op.as_list().unwrap();
            let arg = op.get(1).unwrap_or(&Value::Null);
            let name = arg.as_str().unwrap_or("");
            let first_new = w.s().next_pid;
            let got: Value = match op[0].as_str().unwrap() {
                "start" | "recreate" => done(m.start(spec(arg))),
                "stop" => {
                    m.stop(name);
                    "ok".into()
                }
                "stop_all" => {
                    m.stop_all();
                    "ok".into()
                }
                "recreate_all" => done(m.recreate_all(specs(arg))),
                "is_running" => m.is_running(name).into(),
                "restart_dead" => {
                    let skip = strs(arg);
                    m.restart_dead(&skip.iter().map(String::as_str).collect::<Vec<_>>()).into()
                }
                "specs" => {
                    assert_eq!(m.specs(), specs(want));
                    continue;
                }
                "die" => {
                    if m.is_running(name) {
                        w.s().die(pids[name], 3);
                    }
                    "ok".into()
                }
                "add_orphan" => {
                    let pid = arg.as_i64().unwrap() as i32;
                    let mut s = w.s();
                    s.procs.insert(pid, fake_proc(&op[2]));
                    if !s.entries.contains(&pid.to_string()) {
                        s.entries.push(pid.to_string());
                    }
                    "ok".into()
                }
                "behavior_next" => {
                    w.s().next_behavior.push(name.into());
                    "ok".into()
                }
                "spawn_fail_next" => {
                    w.s().spawn_fail += 1;
                    "ok".into()
                }
                o => panic!("unknown op {o}"),
            };
            assert_eq!(&got, want, "scenario {n}: {}", op[0].dumps());
            // Which channels got the children made just now, in order.
            let started = match op[0].as_str() {
                Some("start" | "recreate") => vec![text(arg.get("channel"))],
                Some("recreate_all") => specs(arg).into_iter().map(|s| s.channel).collect(),
                Some("restart_dead") => strs(&got),
                _ => vec![],
            };
            pids.extend(started.into_iter().zip(first_new..w.s().next_pid));
        }
        let (got, want) = (w.s().events.clone(), list(c, "events"));
        for (i, (g, w)) in got.iter().zip(want).enumerate() {
            assert_eq!(g, w, "scenario {n}, event {i}");
        }
        assert_eq!(got.len(), want.len(), "scenario {n}");
        assert_eq!(m.specs(), specs(c.get("final_specs")));
    }
}

#[test]
fn eq_mode() {
    for c in list(&parity(), "eq_mode") {
        let dir = tempfile::tempdir().unwrap();
        let f = dir.path().join(".eq_mode");
        match c.get("content") {
            Value::Null => {}
            Value::Str(_) => std::fs::create_dir(&f).unwrap(),
            v => std::fs::write(&f, bytes(v)).unwrap(),
        }
        let got = eq_mode_is_sonar(c.get("safe").as_str() == Some("on"), &f);
        // Python raised on text that is not UTF-8; every caller read that as false.
        assert_eq!(got, c.get("result").as_bool().unwrap_or(false), "{}", c.dumps());
    }
}

#[test]
fn plans() {
    for c in list(&parity(), "plans") {
        let s = |k: &str| text(c.get("ds").get(k));
        let ds =
            DeviceState { physical_out_game: s("game"), physical_out_chat: s("chat"), channel_label: s("label") };
        let (sonar, aux) = (c.get("sonar").truthy(), c.get("aux").truthy());
        // [["hush", outputs], ["recreate_all", specs], ...]
        let steps = |log: &Value, step: &str| -> Vec<Value> {
            let l = log.as_list().unwrap().iter().map(|e| e.as_list().unwrap());
            l.filter(|e| e[0].as_str() == Some(step)).map(|e| e[1].clone()).collect()
        };
        let setup = c.get("setup");
        assert_eq!(ds.specs(sonar, aux), steps(setup, "recreate_all").first().map(specs));
        if let Some(hush) = steps(setup, "hush").first() {
            let hush: Vec<_> = strs(hush).into_iter().filter(|n| !n.is_empty()).collect();
            assert_eq!(ds.outputs(), hush);
        }
        let specs_of = |l: Vec<Value>| l.iter().map(spec).collect::<Vec<_>>();
        let game_media = ds.game_media_specs(sonar, aux).unwrap_or_default();
        assert_eq!(game_media, specs_of(steps(c.get("game_media"), "recreate")));
        for (ch, log) in c.get("single").as_dict().unwrap() {
            let got = single_eligible(ch).then(|| ds.single_spec(ch, sonar, aux)).flatten();
            assert_eq!(got.into_iter().collect::<Vec<_>>(), specs_of(steps(log, "recreate")));
        }
    }
}

// ── ops ─────────────────────────────────────────────────────────────────

/// (answers still to give, calls made, time in ns)
type Played = (HashMap<String, Vec<Value>>, Vec<Value>, i64);

/// Answers from a script and notes the calls.
#[derive(Clone)]
struct Script(Arc<Mutex<Played>>);

impl Script {
    fn call(&self, name: &str, args: Vec<Value>) -> Result<Value> {
        let mut s = self.0.lock().unwrap();
        s.1.push(Value::List([vec![name.into()], args].concat()));
        match s.0.get_mut(name).filter(|q| !q.is_empty()).map(|q| q.remove(0)) {
            Some(v) if v.as_str() == Some("raise") => bail!("raise"),
            Some(v) => Ok(v),
            None => Ok((name == "apply_stream_mix").into()),
        }
    }
    fn ask(&self, name: &str, args: Vec<Value>) -> Result<bool> {
        Ok(self.call(name, args)?.truthy())
    }
    fn tell(&self, name: &str, args: Vec<Value>) -> Result<()> {
        self.call(name, args).map(drop)
    }
}

impl Clock for Script {
    fn monotonic(&self) -> f64 {
        self.0.lock().unwrap().2 as f64 / 1e9
    }
    fn sleep(&self, seconds: f64) {
        let mut s = self.0.lock().unwrap();
        s.1.push(row(["sleep".into(), ns(seconds)]));
        s.2 += ns(seconds).as_i64().unwrap();
    }
    fn wall(&self) -> f64 {
        0.0
    }
}

impl Backend for Script {
    fn ensure_loopback_link(&self, playback: &str, target: &str) -> Result<bool> {
        self.ask("ensure_loopback_link", vec![playback.into(), target.into()])
    }
    fn node_exists(&self, name: &str) -> Result<bool> {
        self.ask("pw_node_exists", vec![name.into()])
    }
    fn graph_generation(&self) -> u64 {
        0
    }
    fn wait_graph(&self, _seen: u64, seconds: f64) {
        self.sleep(seconds);
    }
    fn restart(&self, services: &[&str], timeout_s: f64, force: bool) -> Result<()> {
        self.tell("restart", vec![services.to_vec().into(), ns(timeout_s), force.into()])
    }
    fn check_and_fix_stale_configs(&self) -> Result<StaleConfigs> {
        let v = self.call("check_and_fix_stale_configs", vec![])?;
        let l = v.as_list().unwrap_or(&[]);
        let get = |i: usize| l.get(i).is_some_and(Value::truthy);
        Ok(StaleConfigs { fixed: get(0), needs_pipewire_restart: get(1) })
    }
    fn apply_spatial_audio_change(&self) -> Result<bool> {
        self.ask("apply_spatial_audio_change", vec![])
    }
    fn ensure_spatial_eq_links(&self, channels: Option<&[String]>) -> Result<()> {
        self.tell("ensure_spatial_eq_links", vec![channels.map(<[String]>::to_vec).into()])
    }
    fn spatial_channels(&self) -> Result<Vec<String>> {
        Ok(strs(&self.call("spatial_channels", vec![])?))
    }
    fn streamer_mode_enabled(&self) -> Result<bool> {
        self.ask("read_settings", vec![])
    }
    fn sync_stream_mix_conf(&self, enabled: bool) -> Result<bool> {
        self.ask("sync_stream_mix_conf", vec![enabled.into()])
    }
    fn restart_filter_chain(&self) -> Result<()> {
        self.tell("restart_filter_chain", vec![])
    }
    fn ensure_physical_output_links(&self) -> Result<()> {
        self.tell("ensure_physical_output_links", vec![])
    }
    fn ensure_micro_capture_link(&self) -> Result<()> {
        self.tell("ensure_micro_capture_link", vec![])
    }
    fn ensure_stream_mix_links(&self) -> Result<()> {
        self.tell("ensure_stream_mix_links", vec![])
    }
    fn apply_stream_mix(&self) -> Result<bool> {
        self.ask("apply_stream_mix", vec![])
    }
    fn regenerate_hesuvi_if_changed(&self) -> Result<bool> {
        self.ask("regenerate_hesuvi_if_changed", vec![])
    }
    fn apply_output_balance(&self, sinks: &[String], current: Option<[f64; 2]>) -> Result<bool> {
        let current = current.map(|c| c.to_vec());
        self.ask("apply_output_balance", vec![sinks.to_vec().into(), current.into()])
    }
}

#[test]
fn ops() {
    let p = parity();
    for (n, c) in list(&p, "ops").iter().enumerate() {
        // Another run in flight has a test of its own below.
        if c.get("locked").truthy() {
            assert!(list(c, "calls_log").is_empty());
            continue;
        }
        let script = c.get("script").as_dict().into_iter().flatten();
        let script = script.map(|(k, v)| (k.clone(), v.as_list().unwrap().to_vec())).collect();
        let b = Script(Arc::new(Mutex::new((script, vec![], 1_000_000_000_000))));
        let o = Ops::new(b.clone(), Arc::new(b.clone()));
        let answer = |r: Result<bool>| r.map_or_else(|_| "error".into(), Value::from);
        let ds = DeviceState {
            physical_out_game: text(c.get("game")),
            physical_out_chat: text(c.get("chat")),
            ..Default::default()
        };
        let device = c.get("device").truthy();
        let got: Value = match c.get("kind").as_str().unwrap() {
            "link" => {
                let attempts = c.get("attempts").as_i64().unwrap().max(0) as usize;
                o.link_loopbacks(&specs(c.get("specs")), attempts, seconds(c.get("delay_ns")));
                Value::Null
            }
            "repair" => {
                o.repair_sonar_configs();
                Value::Null
            }
            "wait" => {
                let names = strs(c.get("names"));
                let names: Vec<&str> = names.iter().map(String::as_str).collect();
                answer(o.wait_for_nodes(&names, seconds(c.get("timeout_ns"))))
            }
            "balance" => {
                let cur = c.get("current").as_list();
                let cur = cur.map(|l| [l[0].as_f64().unwrap(), l[1].as_f64().unwrap()]);
                o.apply_output_balance(&ds, cur).into()
            }
            "spatial" => {
                o.apply_spatial_audio(device);
                Value::Null
            }
            "streamer" => {
                o.apply_streamer_mode();
                Value::Null
            }
            "mixup" => answer(o.link_stream_mix_when_up(seconds(c.get("timeout_ns")))),
            "hesuvi" => o.regenerate_hesuvi(device).into(),
            "recreate" => {
                let at = |call: &Value| {
                    b.0.lock().unwrap().2 = call.as_list().unwrap()[0].as_i64().unwrap();
                    o.may_recreate()
                };
                list(c, "calls").iter().map(at).collect::<Vec<_>>().into()
            }
            k => panic!("unknown kind {k}"),
        };
        let calls = Value::List(b.0.lock().unwrap().1.clone());
        let want = c.get("calls_log");
        assert!(&calls == want, "case {n}\n{}\n{}", calls.dumps(), want.dumps());
        assert_eq!(&got, c.get("result"), "case {n}");
    }
}
