//! Replays the scenarios recorded from the Python implementation: the same
//! answers must lead to the same calls in the same order.

use anyhow::{Result, bail};
use asm_base::{Clock, Dict, Value, dict};
use asm_loopback::{DeviceState, Spec};
use asm_pw::{Dump, LinkOutcome, Sink};
use asm_watchdog::*;
use std::collections::HashMap;
use std::io::Read;
use std::path::Path;
use std::sync::{Arc, Mutex, MutexGuard, OnceLock};

fn parity() -> Value {
    let p = Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../../../go/internal/watchdog/testdata/parity.json.gz");
    let mut s = String::new();
    flate2::read::GzDecoder::new(std::fs::File::open(p).unwrap()).read_to_string(&mut s).unwrap();
    Value::loads(&s).unwrap()
}
fn list<'a>(v: &'a Value, k: &str) -> &'a [Value] {
    v.get(k).as_list().unwrap_or(&[])
}
fn strs(v: &Value) -> Vec<String> {
    v.as_list().unwrap_or(&[]).iter().map(|s| s.as_str().unwrap().into()).collect()
}
fn dict_of(v: &Value) -> Dict {
    v.as_dict().cloned().unwrap_or_default()
}

type Job = Box<dyn FnOnce() + Send>;

struct State {
    world: Dict,
    /// Answers still to give, per call.
    answers: HashMap<String, Vec<Value>>,
    calls: Vec<Value>,
    now: f64,
    stopping: bool,
    ticks: std::vec::IntoIter<Value>,
    /// None once cancelled or fired.
    timers: Vec<Option<Job>>,
    /// (saved disconnect device, its node)
    noted: Vec<(String, String)>,
}

struct Fake {
    defaults: Value,
    dumps: Arc<HashMap<String, Dump>>,
    s: Mutex<State>,
    watchdog: OnceLock<std::sync::Weak<Watchdog>>,
}

/// The engine's handle on itself, for the timers' cancel functions.
#[derive(Clone)]
struct World(Arc<Fake>);

fn rec(s: &mut State, f: &str, args: Vec<Value>) {
    s.calls.push(dict! {"fn" => f, "args" => args}.into());
}

/// Which graph a dump is: each has a marker object saying so.
fn label(d: Option<&Dump>) -> Value {
    let marker = |o: &&Arc<Value>| o.get("type").as_str() == Some("PipeWire:Interface:Marker");
    d.map(|d| d.iter().find(marker).unwrap().get("label").clone()).unwrap_or_default()
}

impl World {
    fn new(fx: &Value, dumps: Arc<HashMap<String, Dump>>, scenario: &Value) -> World {
        World(Arc::new(Fake {
            defaults: fx.get("defaults").clone(),
            dumps,
            s: Mutex::new(State {
                world: dict_of(scenario.get("init")),
                answers: HashMap::new(),
                calls: vec![],
                now: 0.0,
                stopping: false,
                ticks: list(scenario, "ticks").to_vec().into_iter(),
                timers: vec![],
                noted: vec![],
            }),
            watchdog: OnceLock::new(),
        }))
    }
    fn watchdog(&self) -> Arc<Watchdog> {
        let me = Arc::new(self.clone());
        let w = Watchdog::new(me.clone(), me.clone(), me.clone(), me.clone(), me.clone(), me);
        let w = Arc::new(w);
        let _ = self.0.watchdog.set(Arc::downgrade(&w));
        w
    }
    fn s(&self) -> MutexGuard<'_, State> {
        self.0.s.lock().unwrap()
    }
    fn get(&self, k: &str) -> Value {
        self.s().world.get(k).cloned().unwrap_or_default()
    }
    fn text(&self, k: &str) -> String {
        self.get(k).as_str().unwrap_or("").into()
    }
    /// Changes the world and the answers as a step of the scenario says.
    fn step(&self, step: &Value, merge_settings: bool) {
        let mut s = self.s();
        s.now = step.get("now").as_f64().unwrap();
        for (k, v) in dict_of(step.get("set")) {
            match s.world.get_mut(&k).and_then(Value::as_dict_mut) {
                Some(old) if k == "settings" && merge_settings => old.extend(dict_of(&v)),
                _ => {
                    s.world.insert(k, v);
                }
            }
        }
        s.answers =
            dict_of(step.get("ret")).into_iter().map(|(k, v)| (k, v.as_list().unwrap().to_vec())).collect();
    }
    /// Notes a call and gives the next answer to it.
    fn call(&self, f: &str, args: Vec<Value>) -> Result<Value> {
        let mut s = self.s();
        rec(&mut s, f, args);
        let next = s.answers.get_mut(f).filter(|q| !q.is_empty()).map(|q| q.remove(0));
        let v = next.unwrap_or_else(|| self.0.defaults.get(f).clone());
        if !v.get("raise").is_null() {
            bail!("raise");
        }
        Ok(v)
    }
    fn ask(&self, f: &str, args: Vec<Value>) -> Result<bool> {
        Ok(self.call(f, args)?.truthy())
    }
    fn tell(&self, f: &str, args: Vec<Value>) -> Result<()> {
        self.call(f, args).map(drop)
    }
    /// A result per link: all have to be there.
    fn ask_all(&self, f: &str, args: Vec<Value>) -> Result<bool> {
        Ok(self.call(f, args)?.as_dict().unwrap().values().all(Value::truthy))
    }
}

impl Engine for World {
    fn stopping(&self) -> bool {
        self.s().stopping
    }
    fn session_id(&self) -> u64 {
        self.get("session_id").as_i64().unwrap() as u64
    }
    fn setting(&self, name: &str) -> Value {
        self.get("settings").get(name).clone()
    }
    fn is_device_online(&self) -> bool {
        rec(&mut self.s(), "is_device_online", vec![]);
        self.get("online").truthy()
    }
    fn have_device(&self) -> bool {
        self.get("usb").truthy() && self.get("config").truthy()
    }
    fn device_ids(&self) -> Option<(i64, i64)> {
        self.have_device().then_some(())?;
        Some((self.get("vendor").as_i64()?, self.get("product").as_i64()?))
    }
    fn device_generic(&self) -> bool {
        self.get("config").truthy() && self.get("generic").truthy()
    }
    fn device_state(&self) -> DeviceState {
        if !self.get("device_set").truthy() {
            return DeviceState::default();
        }
        DeviceState {
            physical_out_game: self.text("phys_game"),
            physical_out_chat: self.text("phys_chat"),
            ..Default::default()
        }
    }
    fn physical_in(&self) -> String {
        self.text("phys_in")
    }
    fn set_physical_in(&self, node: &str) {
        let mut s = self.s();
        rec(&mut s, "set_physical_in", vec![node.into()]);
        s.world.insert("phys_in".into(), node.into());
    }
    fn discover_physical_in(&self, vendor: i64, product: i64) -> Option<String> {
        let args = vec![vendor.into(), product.into(), 1.into(), 0.0.into()];
        let nodes = strs(&self.call("discover_physical_nodes", args).ok()?);
        Some(nodes[2].clone()).filter(|n| !n.is_empty())
    }
    fn remember_disconnect_node(&self, device: &str, node: &str) {
        self.s().noted.push((device.into(), node.into()));
    }
    fn start_missing_channels(&self) -> bool {
        false
    }
    fn eq_mode_is_sonar(&self) -> bool {
        !self.get("simple_eq").truthy()
    }
    fn queue_volume_restore(&self, channels: &[String]) {
        rec(&mut self.s(), "queue_volume_restore", vec![channels.to_vec().into()]);
    }
    fn mark_volume_restore(&self, channel: &str) {
        rec(&mut self.s(), "mark_volume_restore", vec![channel.into()]);
    }
    fn process_volume_restore(&self) {
        let _ = self.tell("process_volume_restore", vec![]);
    }
    fn audio_health_tick(&self, ok: bool) {
        let _ = self.tell("audio_health_tick", vec![ok.into()]);
    }
    fn apply_output_balance(&self) {
        let _ = self.tell("apply_output_balance", vec![]);
    }
    fn bluetooth_tick(&self, now: f64) {
        let _ = self.tell("bt_tick", vec![now.into()]);
    }
    fn pipewire_socket_signature(&self) -> Option<String> {
        self.call("socket_sig", vec![]).ok().map(|v| v.as_str().unwrap_or("").into())
    }
    fn streamer_mode(&self) -> bool {
        self.ask("read_streamer_mode", vec![]).unwrap_or(false)
    }
    fn ensure_max_channels_pass(&self, data: &Dump) {
        let _ = self.tell("ensure_max_channels_pass", vec![label(Some(data))]);
    }
    fn reapply_routing_overrides(&self) {
        let _ = self.tell("reapply_routing_overrides", vec![]);
    }
    fn pw_dump_or_none(&self) -> Option<Dump> {
        let v = self.call("pw_dump_or_none", vec![]).unwrap();
        Some(self.0.dumps[v.as_str()?].clone())
    }
    fn pw_node_exists(&self, name: &str) -> Result<bool> {
        self.ask("pw_node_exists", vec![name.into()])
    }
    /// Not in the recordings.
    fn retarget_simple_loopbacks(&self, _: &Dump) {}
    fn ensure_loopback_link(
        &self, playback: &str, target: &str, data: &Dump,
    ) -> Result<(bool, Option<LinkOutcome>)> {
        let args = vec![playback.into(), target.into(), label(Some(data))];
        let v = self.call("ensure_loopback_link", args)?;
        let v = v.as_list().unwrap();
        let n = |k: &str| v[1].get(k).as_i64().unwrap_or(0) as usize;
        let outcome = LinkOutcome { created: n("created"), total: n("total"), denied: n("denied") };
        Ok((v[0].truthy(), v[1].truthy().then_some(outcome)))
    }
    fn apply_stream_mix(&self) -> Result<bool> {
        self.ask("apply_stream_mix", vec![])
    }
    fn restart_service(&self, name: &str, timeout_s: f64) -> Result<()> {
        self.tell("restart_service", vec![name.into(), timeout_s.into()])
    }
    fn run_audio_action(&self, f: Job, timeout_s: f64) -> Result<(), ActionTimeout> {
        let v = self.call("run_audio_action", vec![timeout_s.into()]).unwrap();
        if v.as_str() == Some("timeout") {
            return Err(ActionTimeout);
        }
        f();
        Ok(())
    }
}

impl Loopbacks for World {
    fn specs(&self) -> Vec<Spec> {
        rec(&mut self.s(), "specs", vec![]);
        let spec = |v: &Value| Spec {
            channel: v.get("channel").as_str().unwrap().into(),
            playback_name: v.get("playback_name").as_str().unwrap().into(),
            target: v.get("target").as_str().unwrap().into(),
            ..Default::default()
        };
        self.get("specs").as_list().unwrap().iter().map(spec).collect()
    }
    fn restart_dead(&self, skip: &[&str]) -> Vec<String> {
        strs(&self.call("restart_dead", vec![skip.to_vec().into()]).unwrap())
    }
    fn is_running(&self, channel: &str) -> bool {
        self.ask("is_running", vec![channel.into()]).unwrap()
    }
    fn recreate(&self, spec: Spec) -> Result<()> {
        self.tell("recreate", vec![spec.channel.into()])
    }
    fn recreate_all(&self, specs: Vec<Spec>) -> Result<()> {
        let channels: Vec<String> = specs.into_iter().map(|s| s.channel).collect();
        self.tell("recreate_all", vec![channels.into()])
    }
}

impl Sonar for World {
    fn spatial_channels(&self) -> Vec<String> {
        strs(&self.call("spatial_channels", vec![]).unwrap())
    }
    fn ensure_spatial_eq_links(
        &self, channels: &[String], data: Option<&Dump>, skip: &[String],
    ) -> Result<bool> {
        let args = vec![channels.to_vec().into(), label(data), skip.to_vec().into()];
        self.ask_all("ensure_spatial_eq_links", args)
    }
    fn ensure_physical_output_links(&self, data: Option<&Dump>, skip: &[String]) -> Result<bool> {
        self.ask_all("ensure_physical_output_links", vec![label(data), skip.to_vec().into()])
    }
    fn ensure_micro_capture_link(&self, data: &Dump) -> Result<bool> {
        self.ask("ensure_micro_capture_link", vec![label(Some(data))])
    }
    fn ensure_stream_mix_links(&self, data: &Dump) -> Result<bool> {
        self.ask("ensure_stream_mix_links", vec![label(Some(data))])
    }
    fn release_physical_output_links(&self, data: &Dump) -> Result<usize> {
        let n = self.call("release_physical_output_links", vec![label(Some(data))])?;
        Ok(n.as_i64().unwrap_or(0) as usize)
    }
    fn ensure_filter_chain_healthy(&self, _: Option<&Dump>) -> Result<()> {
        self.tell("ensure_filter_chain_healthy", vec![])
    }
    fn ensure_sonar_eq_configs(&self) -> Result<bool> {
        self.ask("ensure_sonar_eq_configs", vec![])
    }
    fn restart_filter_chain(&self) -> Result<()> {
        self.tell("restart_filter_chain", vec![])
    }
    fn mark_link_permission_fallback(&self, channel: &str) -> Result<bool> {
        self.ask("mark_link_permission_fallback", vec![channel.into()])
    }
}

fn sink(v: &Value) -> Sink {
    Sink { name: v.get("name").as_str().unwrap().into(), props: dict_of(v.get("proplist")), ..Default::default() }
}

impl Pulse for World {
    fn redirect_audio(&self, output: &str) {
        rec(&mut self.s(), "redirect_audio", vec![output.into()]);
    }
    fn get_default_device(&self) -> Option<Sink> {
        rec(&mut self.s(), "get_default_device", vec![]);
        Some(self.get("default")).filter(|v| !v.is_null()).map(|v| sink(&v))
    }
    fn sink_list_wrapper(&self) -> Vec<Sink> {
        rec(&mut self.s(), "sink_list_wrapper", vec![]);
        self.get("sinks").as_list().unwrap_or(&[]).iter().map(sink).collect()
    }
}

impl Clock for World {
    fn monotonic(&self) -> f64 {
        self.s().now
    }
    fn sleep(&self, seconds: f64) {
        let t = self.0.watchdog.get().unwrap().upgrade().unwrap().idle_tracker().unwrap();
        let state = if t.is_idle() { "idle" } else { "active" };
        let args = vec![seconds.into(), state.into(), t.is_disarmed().into(), t.idle_after_s.into()];
        rec(&mut self.s(), "sleep", args);
        let next = self.s().ticks.next();
        match next {
            Some(tick) => self.step(&tick, true),
            None => self.s().stopping = true,
        }
    }
    fn wall(&self) -> f64 {
        0.0
    }
}

impl Timers for World {
    fn after(&self, seconds: f64, f: Job) -> Cancel {
        let mut s = self.s();
        rec(&mut s, "timer_start", vec![seconds.into()]);
        s.timers.push(Some(f));
        let (w, i) = (self.clone(), s.timers.len() - 1);
        Box::new(move || {
            let mut s = w.s();
            rec(&mut s, "timer_cancel", vec![]);
            s.timers[i] = None;
        })
    }
}

/// The recorded calls without the ones that only read a value, and with the
/// arguments that changed shape.
fn effects(calls: &Value) -> Vec<Value> {
    let calls = calls.as_list().unwrap().iter().filter(|c| {
        let f = c.get("fn").as_str().unwrap();
        !matches!(f, "is_device_set" | "monotonic") && !f.starts_with("get_physical")
            && !matches!(f, "get_spatial_engine" | "get_device_name")
    });
    calls
        .map(|c| {
            let (f, mut args) = (c.get("fn").as_str().unwrap(), list(c, "args").to_vec());
            match f {
                "set_current_device" => {
                    return dict! {"fn" => "set_physical_in", "args" => vec![args[2].clone()]}.into();
                }
                "sleep" => args[3] = args[3].as_f64().unwrap().into(),
                "restart_service" => args[1] = args[1].as_f64().unwrap().into(),
                // No targets to skip was None.
                "restart_dead" | "ensure_spatial_eq_links" | "ensure_physical_output_links" => {
                    let skip = args.last_mut().unwrap();
                    // An output the headset lacks was in there as "".
                    let named = skip.as_list().unwrap_or(&[]).iter().filter(|n| n.as_str() != Some(""));
                    *skip = Value::List(named.cloned().collect());
                }
                _ => {}
            }
            dict! {"fn" => f, "args" => args}.into()
        })
        .collect()
}

fn dumps(fx: &Value) -> Arc<HashMap<String, Dump>> {
    let dump = |v: &Value| v.as_list().unwrap().iter().cloned().map(Arc::new).collect();
    Arc::new(fx.get("dumps").as_dict().unwrap().iter().map(|(k, v)| (k.clone(), dump(v))).collect())
}

/// Looking whether PipeWire was restarted came later: what follows a
/// `restart_dead` that found any.
fn without_restart_check(calls: Vec<Value>) -> Vec<Value> {
    let mut checking = false;
    let mut keep = |c: &Value| {
        let f = c.get("fn").as_str().unwrap();
        checking = f == "restart_dead" || checking && matches!(f, "specs" | "is_device_online" | "timer_start");
        !checking || f == "restart_dead"
    };
    calls.into_iter().filter(|c| keep(c)).collect()
}

/// The recording took every saved device for one that is there, and did not
/// look at the outputs first.
fn plug_disconnect_device(world: &World) {
    let device = world.get("settings").get("redirect_audio_on_disconnect_device").clone();
    let Some(device) = device.as_str().filter(|d| !d.is_empty()) else { return };
    let mut s = world.s();
    let mut sinks = s.world.get("sinks").and_then(Value::as_list).unwrap_or(&[]).to_vec();
    sinks.push(dict! {"name" => device}.into());
    s.world.insert("sinks".into(), sinks.into());
}

fn without_sink_list(calls: Vec<Value>) -> Value {
    calls.into_iter().filter(|c| c.get("fn").as_str() != Some("sink_list_wrapper")).collect::<Vec<_>>().into()
}

#[test]
fn ticks() {
    let fx = parity();
    let dumps = dumps(&fx);
    for (n, c) in list(&fx, "watchdog").iter().enumerate() {
        let world = World::new(&fx, dumps.clone(), c.get("scn"));
        world.watchdog().run();
        let (got, want) = (without_restart_check(world.s().calls.clone()), effects(c.get("calls")));
        for (i, (g, w)) in got.iter().zip(&want).enumerate() {
            let before: Vec<_> = want[i.saturating_sub(5)..i].iter().map(Value::dumps).collect();
            assert!(g == w, "scenario {n}, call {i}:\n{}\n{}\nafter {before:#?}", g.dumps(), w.dumps());
        }
        assert_eq!(got.len(), want.len(), "scenario {n}");
    }
}

/// The channel setting is a number from 0 to 2; Python indexed its list
/// with whatever was there.
fn python_index(v: &mut Value) {
    let i = match v {
        Value::Bool(b) => *b as i64,
        Value::Int(i) if (-3..0).contains(i) => *i + 3,
        _ => return,
    };
    *v = i.into();
}

fn odd_priority(world: &World, op: &Value) -> bool {
    let set = op.get("set").get("sinks").clone();
    let sinks = if set.is_null() { world.get("sinks") } else { set };
    sinks.as_list().unwrap_or(&[]).iter().any(|s| {
        let p = s.get("proplist").get("device.priority").as_str().unwrap_or("");
        !p.is_empty() && asm_base::pyfmt::int(p).is_none()
    })
}

#[test]
fn an_odd_priority_ranks_last() {
    let fx = parity();
    let sink = |name: &str, priority: &str| {
        Value::from(dict! {"name" => name, "proplist" => dict! {"device.priority" => priority}})
    };
    let init = dict! {"sinks" => vec![sink("odd", "9.5"), sink("tv", "900"), sink("buds", "1000")]};
    let world = World::new(&fx, dumps(&fx), &dict! {"init" => init}.into());
    assert_eq!(asm_pw::fallback_output_sink(&world.sink_list_wrapper()).as_deref(), Some("buds"));
}

#[test]
fn redirects() {
    let fx = parity();
    let dumps = dumps(&fx);
    let mut compared = 0;
    'scenario: for (n, c) in list(&fx, "redirect").iter().enumerate() {
        let world = World::new(&fx, dumps.clone(), c.get("scn"));
        let w = world.watchdog();
        // With the headset on before; `the_first_redirect_moves_any_output`
        // has the other case.
        w.cancel_offline_redirect();
        for (i, (op, want)) in list(c.get("scn"), "ops").iter().zip(list(c, "ops")).enumerate() {
            // Python threw on a priority that is not a number, and stopped
            // there; `an_odd_priority_ranks_last` tests what happens now.
            let name = op.get("op").as_str().unwrap();
            let last = list(want, "calls").last().map(|c| c.get("fn").as_str().unwrap());
            if want.get("ret").as_str() == Some("raise")
                || name == "fire" && last == Some("sink_list_wrapper") && odd_priority(&world, op)
            {
                continue 'scenario;
            }
            world.step(op, false);
            // The idle tracker belongs to a running watchdog: see below.
            if matches!(name, "tracker_new" | "tracker_none" | "feed" | "wake") {
                continue;
            }
            {
                let mut s = world.s();
                s.calls.clear();
                s.stopping = s.world.get("stopping").is_some_and(Value::truthy);
                let settings = s.world.get_mut("settings").unwrap().as_dict_mut().unwrap();
                settings.get_mut("redirect_audio_on_connect_channel").map(python_index);
            }
            let mut ret = Value::Null;
            let sinks = world.get("sinks");
            if name != "fallback" {
                plug_disconnect_device(&world);
            }
            match name {
                "redirect_to_media_sink" => w.redirect_to_media_sink(),
                "schedule" => w.schedule_offline_redirect(),
                "cancel" => w.cancel_offline_redirect(),
                "fire" => {
                    let job = world.s().timers.iter_mut().rev().find_map(Option::take);
                    if let Some(job) = job {
                        job();
                    }
                }
                "redirect_audio_on_disconnect" => w.redirect_audio_on_disconnect(),
                "follow_disconnect_target" => w.follow_disconnect_target(),
                "fallback" => ret = asm_pw::fallback_output_sink(&world.sink_list_wrapper()).into(),
                "reconcile" => w.reconcile_audio_routing_for_power_state(),
                o => panic!("unknown op {o}"),
            }
            world.s().world.insert("sinks".into(), sinks);
            let calls = without_sink_list(world.s().calls.clone());
            let wanted = without_sink_list(effects(want.get("calls")));
            assert!(calls == wanted, "scenario {n}, {i} {name}:\n{}\n{}", calls.dumps(), wanted.dumps());
            assert_eq!(&ret, want.get("ret"), "scenario {n}, {i} {name}");
            assert_eq!(&Value::from(w.disconnect_redirected_to()), want.get("redirected_to"));
            compared += 1;
        }
    }
    println!("{compared} operations compared");
    assert!(compared > 2000);
}

#[test]
fn waking_from_an_idle_cut() {
    let fx = parity();
    let mut init = dict_of(list(&fx, "watchdog")[0].get("scn").get("init"));
    init.insert("settings".into(), dict! {"headset_idle_off_minutes" => 1}.into());
    let tick = |now: f64| Value::from(dict! {"now" => now, "set" => Dict::new(), "ret" => Dict::new()});
    let scenario = dict! {"init" => init, "ticks" => vec![tick(1000.0), tick(1061.0)]}.into();
    let world = World::new(&fx, dumps(&fx), &scenario);
    let w = world.watchdog();
    // Not running yet.
    w.wake_from_idle_cut();
    assert!(world.s().calls.is_empty());
    w.run();
    let called = |f: &str| world.s().calls.iter().filter(|c| c.get("fn").as_str() == Some(f)).count();
    assert_eq!(called("release_physical_output_links"), 1);
    assert!(w.idle_tracker().unwrap().is_idle());

    world.s().calls.clear();
    w.wake_from_idle_cut();
    let calls = world.s().calls.clone();
    let names: Vec<_> = calls.iter().map(|c| c.get("fn").as_str().unwrap()).collect();
    assert_eq!(names, ["spatial_channels", "ensure_spatial_eq_links", "ensure_physical_output_links"]);
    assert!(!w.idle_tracker().unwrap().is_idle());
    w.wake_from_idle_cut();
    assert_eq!(world.s().calls.len(), 3);
}

#[test]
fn thread_timers() {
    use std::sync::atomic::{AtomicU32, Ordering};
    let n = Arc::new(AtomicU32::new(0));
    let add = |by: u32| -> Job {
        let n = n.clone();
        Box::new(move || {
            n.fetch_add(by, Ordering::SeqCst);
        })
    };
    let _kept = ThreadTimers.after(0.02, add(1));
    ThreadTimers.after(0.02, add(10))();
    std::thread::sleep(std::time::Duration::from_millis(200));
    assert_eq!(n.load(Ordering::SeqCst), 1);
}

const TV: &str = "alsa_output.pci.hdmi-stereo";
const JACK: &str = "alsa_output.pci.iec958-stereo";

/// The headset is off, the TV ("Q95A") and an unused jack are there.
fn headset_off(device: &str, default: &str) -> World {
    let sink = |name: &str, nick: &str, priority: &str| {
        Value::from(dict! {"name" => name, "proplist" => dict! {"node.nick" => nick, "device.priority" => priority}})
    };
    let settings = dict! {
        "redirect_audio_on_disconnect" => true, "redirect_audio_on_disconnect_device" => device,
        "external_output_device" => "Q95A",
    };
    let init = dict! {
        "sinks" => vec![sink(TV, "Q95A", "700"), sink(JACK, "Digital", "900")], "settings" => settings,
        "default" => sink(default, "", "0"), "online" => false, "config" => true,
    };
    World::new(&parity(), Arc::default(), &dict! {"init" => init}.into())
}

impl World {
    /// Lets the timers run out; where the sound was sent.
    fn redirected(&self) -> Vec<String> {
        let due: Vec<Job> = self.s().timers.iter_mut().filter_map(Option::take).collect();
        due.into_iter().for_each(|job| job());
        let calls = std::mem::take(&mut self.s().calls);
        let to = calls.iter().filter(|c| c.get("fn").as_str() == Some("redirect_audio"));
        to.map(|c| list(c, "args")[0].as_str().unwrap().to_string()).collect()
    }
}

#[test]
fn a_device_that_is_not_there_does_not_keep_the_sound() {
    let world = headset_off("HDMI 0", "Arctis_Media");
    let w = world.watchdog();
    let ((), logs) = asm_base::logging::capture(|| {
        w.redirect_audio_on_disconnect();
        w.redirect_audio_on_disconnect();
    });
    assert_eq!(world.redirected(), [TV, TV], "the Output channel's device takes over");
    assert_eq!(logs.iter().filter(|l| l.1.contains("matches no output")).count(), 1, "{logs:?}");
    assert!(world.s().noted.is_empty());
}

#[test]
fn the_node_of_the_saved_device_is_noted() {
    let world = headset_off("Q95A", "Arctis_Media");
    let w = world.watchdog();
    w.remember_disconnect_node();
    assert_eq!(world.s().noted, [("Q95A".to_string(), TV.to_string())]);
    w.redirect_audio_on_disconnect();
    assert_eq!(world.redirected(), [TV]);
}

/// The headset was off when the daemon started: the default output is
/// whatever WirePlumber chose. Later it may be the user's choice.
#[test]
fn the_first_redirect_moves_any_output() {
    let world = headset_off("Q95A", JACK);
    let w = world.watchdog();
    for want in [vec![TV], vec![]] {
        w.schedule_offline_redirect();
        assert_eq!(world.redirected(), want);
    }

    let world = headset_off("Q95A", JACK);
    let w = world.watchdog();
    w.cancel_offline_redirect();
    w.schedule_offline_redirect();
    assert!(world.redirected().is_empty(), "the headset was on");
}

/// Runs one tick in a changed copy of the first recorded world.
fn one_tick(set: Dict, ret: Dict) -> World {
    let fx = parity();
    let mut init = dict_of(list(&fx, "watchdog")[0].get("scn").get("init"));
    init.extend(set);
    let tick = Value::from(dict! {"now" => 1000.0, "set" => Dict::new(), "ret" => ret});
    let world = World::new(&fx, dumps(&fx), &dict! {"init" => init, "ticks" => vec![tick]}.into());
    let w = world.watchdog();
    w.cancel_offline_redirect();
    w.run();
    // Its timers hold on to the watchdog.
    world
}

#[test]
fn a_restarted_pipewire_has_the_sound_moved_again() {
    let spec = |c: &str| Value::from(dict! {"channel" => c, "playback_name" => c, "target" => c});
    let timers = |online: bool, died: &[&str]| {
        let set = dict! {"online" => online, "specs" => vec![spec("game"), spec("chat")]};
        let world = one_tick(set, dict! {"restart_dead" => vec![Value::from(died.to_vec())]});
        world.s().timers.len()
    };
    assert_eq!(timers(false, &["game", "chat"]), 1);
    assert_eq!(timers(false, &["game"]), 0);
    assert_eq!(timers(true, &["game", "chat"]), 0);
}

#[test]
fn the_spatial_hop_is_for_the_sonar_eq() {
    let linked = |simple: bool| {
        let world = one_tick(dict! {"simple_eq" => simple}, Dict::new());
        let s = world.s();
        s.calls.iter().any(|c| c.get("fn").as_str() == Some("ensure_spatial_eq_links"))
    };
    assert!(linked(false) && !linked(true));
}
