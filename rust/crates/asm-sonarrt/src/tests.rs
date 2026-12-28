use super::*;
use crate::apply::live_apply_hesuvi;
use asm_base::{Clock, Cmd, Dict, Output, RunError, Runner, Value, dict, pyfmt};
use asm_pw::{Dump, parse_dump};
use asm_pwconf::{Host, StreamChannelState};
use std::collections::{BTreeMap, VecDeque};
use std::io::Read;
use std::path::PathBuf;
use std::sync::{Mutex, OnceLock};

fn parity() -> &'static Value {
    static DATA: OnceLock<Value> = OnceLock::new();
    DATA.get_or_init(|| {
        let path = concat!(env!("CARGO_MANIFEST_DIR"), "/../../../go/internal/sonarrt/testdata/parity.json.gz");
        let mut text = String::new();
        flate2::read::GzDecoder::new(std::fs::File::open(path).unwrap()).read_to_string(&mut text).unwrap();
        Value::loads(&text).unwrap()
    })
}

fn list(v: &Value) -> &[Value] {
    v.as_list().unwrap_or_default()
}
fn strings(v: &Value) -> Vec<String> {
    list(v).iter().map(|s| s.as_str().unwrap().to_string()).collect()
}
fn text(v: &Value) -> &str {
    v.as_str().unwrap_or_default()
}
fn number(f: f64) -> Value {
    format!("f:{}", pyfmt::float(f)).into()
}
/// Keys sorted, as the recording has them.
fn sorted(v: Value) -> Value {
    match v {
        Value::Dict(d) => {
            let d: BTreeMap<String, Value> = d.into_iter().map(|(k, v)| (k, sorted(v))).collect();
            Value::Dict(d.into_iter().collect())
        }
        Value::List(l) => Value::List(l.into_iter().map(sorted).collect()),
        v => v,
    }
}

/// The commands, services and clock of a recorded case.
struct World {
    env: Value,
    tokens: [(String, &'static str); 2],
    /// Name of the graph pw-dump shows.
    dump: Mutex<String>,
    /// How often each scripted response is still given.
    left: Mutex<Vec<i64>>,
    active: Mutex<VecDeque<bool>>,
    log: Mutex<Vec<Value>>,
    time: Mutex<f64>,
}

impl World {
    fn token(&self, s: &str) -> String {
        self.tokens.iter().fold(s.to_string(), |s, (path, token)| s.replace(path, token))
    }
    fn untoken(&self, s: &str) -> String {
        self.tokens.iter().fold(s.to_string(), |s, (path, token)| s.replace(token, path))
    }
    fn say(&self, argv: &[&str]) {
        self.log.lock().unwrap().push(dict! {"argv" => argv.to_vec()}.into());
    }
}

struct Handle(Arc<World>);

impl Runner for Handle {
    fn look_path(&self, name: &str) -> bool {
        !strings(self.0.env.get("missing")).iter().any(|m| m == name)
    }

    fn run(&self, cmd: &Cmd) -> Result<Output, RunError> {
        let w = &self.0;
        let mut argv: Vec<String> = cmd.argv.iter().map(|a| w.token(a)).collect();
        argv[0] = argv[0].rsplit('/').next().unwrap().into();
        let mut entry = dict! {"argv" => argv.clone()};
        if let Some(stdin) = &cmd.stdin {
            entry.insert("stdin".into(), (stdin.len() as i64).into());
        }
        w.log.lock().unwrap().push(entry.into());
        let ok = |stdout: &str| Ok(Output { stdout: stdout.into(), ..Default::default() });
        if argv[0] == "pactl" {
            return match w.env.get("pactl").as_str() {
                Some(out) => ok(out),
                None => Ok(Output { code: 1, stderr: b"Failure".into(), ..Default::default() }),
            };
        }
        if !self.look_path(&argv[0]) {
            return Err(RunError::NotFound(argv[0].clone()));
        }
        let mut left = w.left.lock().unwrap();
        for (r, left) in list(w.env.get("responses")).iter().zip(left.iter_mut()) {
            if *left == 0 || !argv.starts_with(&strings(r.get("prefix"))) {
                continue;
            }
            *left -= 1;
            if r.get("error").truthy() {
                return Err(RunError::Timeout(argv[0].clone()));
            }
            return Ok(Output {
                code: r.get("rc").as_i64().unwrap_or(0) as i32,
                stdout: text(r.get("stdout")).into(),
                stderr: text(r.get("stderr")).into(),
            });
        }
        if argv == ["pw-dump"] {
            return ok(parity().get("dumps").get(&w.dump.lock().unwrap()).as_str().unwrap_or("[]"));
        }
        ok("")
    }
}

impl Clock for Handle {
    fn monotonic(&self) -> f64 {
        *self.0.time.lock().unwrap()
    }
    fn sleep(&self, seconds: f64) {
        *self.0.time.lock().unwrap() += seconds;
    }
    fn wall(&self) -> f64 {
        1.8e9
    }
}

impl Services for Handle {
    fn restart(&self, opts: Opts, service: &str) -> bool {
        let timeout = opts.timeout.map_or("None".into(), |t| t.to_string());
        self.0.say(&["sc", "restart", service, &format!("timeout={timeout}")]);
        !self.0.env.get("sc_fails").truthy()
    }
    fn start(&self, service: &str) -> bool {
        self.0.say(&["sc", "start", service]);
        !self.0.env.get("sc_fails").truthy()
    }
    fn is_active(&self, service: &str) -> bool {
        self.0.say(&["sc", "is_active", service]);
        let next = self.0.active.lock().unwrap().pop_front();
        next.unwrap_or_else(|| self.0.env.get("active_default").as_bool().unwrap_or(true))
    }
    fn nrestarts(&self, service: &str) -> Option<i64> {
        self.0.say(&["sc", "nrestarts", service]);
        self.0.env.get("nrestarts").as_i64()
    }
    fn can_manage(&self) -> bool {
        text(self.0.env.get("init")) != "openrc"
    }
    fn init(&self) -> Init {
        self.0.say(&["sc", "detect_init"]);
        if text(self.0.env.get("init")) == "dinit" { Init::Dinit } else { Init::Systemd }
    }
}

/// The real host, but for the recorded plugins and HRIRs.
struct FakeHost {
    real: GraphHost,
    world: Arc<World>,
}

impl Host for FakeHost {
    fn ladspa(&self, library: &str) -> Option<String> {
        if self.world.env.get("real_plugins").truthy() {
            return self.real.ladspa(library);
        }
        self.world.env.get("ladspa").get(library).as_str().map(|p| self.world.untoken(p))
    }
    fn deep_filter(&self) -> Option<String> {
        if self.world.env.get("real_plugins").truthy() {
            return self.real.deep_filter();
        }
        self.world.env.get("dfn").as_str().map(|p| self.world.untoken(p))
    }
    fn external_sink(&self, wanted: &str) -> Option<(String, u32)> {
        self.real.external_sink(wanted)
    }
    fn output_node(&self, name: &str) -> Option<String> {
        self.real.output_node(name)
    }
    fn hrir_wav(&self, id: &str) -> Option<PathBuf> {
        let there = strings(self.world.env.get("bundle")).iter().any(|b| b == id);
        there.then(|| self.real.plugins.home.join(format!("bundle/{id}.wav")))
    }
}

struct Rig {
    dir: tempfile::TempDir,
    world: Arc<World>,
    runtime: Runtime,
    host: Arc<FakeHost>,
}

impl Rig {
    fn new(case: &Value) -> Rig {
        let dir = tempfile::tempdir().unwrap();
        let (home, sys) = (dir.path().join("home"), dir.path().join("sys"));
        std::fs::create_dir(&home).unwrap();
        std::fs::create_dir(&sys).unwrap();
        let e = case.get("env").clone();
        let path = |p: &PathBuf| p.to_str().unwrap().to_string();
        let world = Arc::new(World {
            tokens: [(path(&home), "@HOME@"), (path(&sys), "@SYS@")],
            dump: Mutex::new(text(e.get("dump")).into()),
            left: Mutex::new(
                list(e.get("responses")).iter().map(|r| r.get("times").as_i64().unwrap_or(0)).collect(),
            ),
            active: Mutex::new(list(e.get("active")).iter().map(Value::truthy).collect()),
            log: Mutex::default(),
            time: Mutex::new(e.get("clock").as_f64().unwrap_or(1000.0)),
            env: e.clone(),
        });
        for (name, content) in case.get("before").as_dict().into_iter().flatten() {
            let path = PathBuf::from(world.untoken(name));
            match content.as_str() {
                None => std::fs::create_dir_all(path).unwrap(),
                Some(content) => {
                    std::fs::create_dir_all(path.parent().unwrap()).unwrap();
                    std::fs::write(path, world.untoken(content)).unwrap();
                }
            }
        }

        let handle = || Arc::new(Handle(world.clone()));
        let tools = Arc::new(Tools::with(handle(), handle(), home.join(".config/arctis_manager")));
        let missing = strings(e.get("missing"));
        let (w, os) = (world.clone(), e.get("osenv").clone());
        let mut plugins = Plugins::new(&home, handle());
        plugins.docker_marker = home.join("dockerenv");
        plugins.lookup = Arc::new(move |k| os.get(k).as_str().map(|v| w.untoken(v)));
        plugins.which =
            Arc::new(move |n| (!missing.iter().any(|m| m == n)).then(|| format!("/usr/bin/{n}")));
        if let Some(dirs) = e.get("system_dirs").as_list() {
            plugins.system_dirs = dirs.iter().map(|d| world.untoken(text(d))).collect();
        }
        let host = Arc::new(FakeHost { real: GraphHost::new(tools.clone(), plugins), world: world.clone() });
        let mut env = Env::new(&home);
        let device = |k| text(e.get("device").get(k)).to_string();
        env.physical_out_game = device("out_game");
        env.physical_out_chat = device("out_chat");
        env.physical_in = device("in");
        env.device_name = device("name").replace("SteelSeries ", "");
        env.channel_label = device("label");
        env.aux_enabled = e.get("aux").truthy();
        env.streamer_mode = e.get("streamer").truthy();
        env.external_output = text(e.get("ext")).into();
        env.hrir_id = text(e.get("hrir_id")).into();
        env.host = host.clone();
        let mut runtime = Runtime::new(env, tools, handle());
        runtime.env.safe_mode = e.get("safe").truthy();
        runtime.version = Some(text(e.get("asm_version"))).filter(|v| !v.is_empty()).unwrap_or("unknown").into();
        runtime.micro_input_source = text(e.get("micro")).into();
        let now: Vec<i64> = list(e.get("now")).iter().filter_map(Value::as_i64).collect();
        if let [y, mo, d, h, mi, s, us] = now[..] {
            let micros = if us == 0 { String::new() } else { format!(".{us:06}") };
            let now = format!("{y:04}-{mo:02}-{d:02}T{h:02}:{mi:02}:{s:02}{micros}");
            runtime.now = Box::new(move || now.clone());
        }
        Rig { dir, world, runtime, host }
    }

    /// Runs one recorded call; None for what is no longer comparable.
    fn call(&mut self, name: &str, a: &Value) -> Option<Value> {
        let rt = &mut self.runtime;
        let w = &self.world;
        let plugins = &self.host.real.plugins;
        let s = |k| text(a.get(k));
        let data: Option<Dump> = a.get("data").as_str().map(|n| parse_dump(text(parity().get("dumps").get(n))).unwrap());
        let data = data.as_ref();
        let skip = strings(a.get("skip"));
        let channel = |k| ["game", "chat", "media", "aux", "output", "mic"].into_iter().find(|c| *c == text(a.get(k)));
        let linked = |l: links::Linked| -> Value {
            let mut l: BTreeMap<_, _> = l.into_iter().collect();
            // The aux chain used to be reported in place of the media one.
            if let Some(ok) = l.remove("hesuvi_aux") {
                l.insert("hesuvi_media", ok);
            }
            l.into_iter().map(|(k, v)| (k.to_string(), v.into())).collect::<Dict>().into()
        };
        let path = |p: Option<String>| -> Value { p.map(|p| w.token(&p)).into() };
        // A channel with Spatial Audio off has no convolver to link or write now.
        let unused = rt.env.spatial_channels().iter().any(|ch| !rt.env.hesuvi_wanted(ch));
        if unused && matches!(name, "physical_links" | "spatial_change" | "regen_hesuvi") {
            return None;
        }
        Some(match name {
            "advance" => {
                *w.time.lock().unwrap() += a.get("s").as_f64().unwrap();
                Value::Null
            }
            "set_dump" => {
                *w.dump.lock().unwrap() = s("dump").into();
                Value::Null
            }
            "reset_safe" => {
                rt.reset_filter_chain_safe_mode();
                Value::Null
            }
            "armed" => rt.is_filter_chain_safe_mode_armed().into(),
            "restore_disabled" => {
                rt.restore_disabled_configs();
                Value::Null
            }
            "clear_restore" => {
                rt.clear_safe_mode_and_restore();
                Value::Null
            }
            "maybe_recover" => rt.maybe_recover_from_safe_mode().into(),
            "enter_safe" => {
                rt.enter_filter_chain_safe_mode();
                Value::Null
            }
            "poll_stable" => rt.poll_filter_chain_stable().into(),
            "restart_fc" => {
                rt.restart_filter_chain();
                Value::Null
            }
            "healthy" => rt.ensure_filter_chain_healthy().into(),
            "env_versions" => {
                dict! {"asm_version" => &rt.version, "pipewire_version" => rt.pipewire_version()}.into()
            }
            "dinit_settled" => {
                if a.get("interval").as_f64() != Some(1.0) {
                    return None;
                }
                rt.dinit_gave_up(a.get("window").as_f64().unwrap().round_ties_even() as u32).into()
            }
            "hrir_choice" => {
                let before = w.log.lock().unwrap().len();
                rt.apply_hrir_choice(s("id")).ok()?;
                if w.log.lock().unwrap().len() == before {
                    // It was there already: nothing is done any more.
                    return None;
                }
                Value::Null
            }
            "spatial_change" => rt.apply_spatial_audio_change().into(),
            "regen_hesuvi" => rt.regenerate_hesuvi_if_changed(a.get("live").truthy()).into(),
            "live_apply" => live_apply_hesuvi(&rt.tools, s("channel"), s("old"), s("new")).into(),
            "auto_engaged" => {
                rt.auto_spatial_engaged(channel("channel").unwrap(), a.get("surround").truthy()).into()
            }
            "spatial_links" => {
                let channels = a.get("channels").as_list().map(|_| strings(a.get("channels")));
                linked(rt.ensure_spatial_eq_links(channels.as_deref(), data, &skip))
            }
            "eq_target" => {
                let (target, surround) =
                    rt.spatial_eq_target(s("channel"), a.get("spatial").truthy(), s("dest"), data);
                Value::List(vec![target.into(), surround.into()])
            }
            "node_in_graph" => data.is_none_or(|d| asm_pw::pw_node_exists(s("name"), d)).into(),
            "configured_ext" => w.token(&rt.get_configured_external_output()).into(),
            "note_fallback" => {
                rt.note_output_fallback(a.get("absent").as_str().filter(|s| !s.is_empty()));
                Value::Null
            }
            "physical_links" => linked(rt.ensure_physical_output_links(data, &skip)),
            "release_links" => (rt.release_physical_output_links(data) as i64).into(),
            "micro_source" => rt.resolve_micro_input_source().unwrap_or_default().into(),
            "micro_link" => rt.ensure_micro_capture_link(data).into(),
            "stream_links" => rt.ensure_stream_mix_links(data).into(),
            "apply_stream_mix" => match a.get("state").as_dict() {
                None => rt.apply_stream_mix().into(),
                Some(state) => {
                    let mix = asm_pwconf::STREAM_CHANNELS.into_iter().map(|ch| {
                        let s = state.get(ch).unwrap_or(&Value::Null);
                        let volume = s.get("volume").as_i64().unwrap_or(100);
                        (ch, StreamChannelState { volume, muted: s.get("muted").truthy() })
                    });
                    let controls = asm_pwconf::stream_mix_controls(&mix.collect());
                    rt.tools.set_filter_controls(asm_pwconf::STREAM_MIX_INPUT_NODE, &controls).into()
                }
            },
            "channel_destination" => rt.channel_destination(s("channel"), data).into(),
            "resolve_external" => {
                let (sink, channels, position) = rt.env.resolve_external_output(Some(s("override")));
                Value::List(vec![sink.unwrap_or_default().into(), i64::from(channels).into(), position.into()])
            }
            "ladspa_ref" => {
                let resolved = Some(w.untoken(s("resolved"))).filter(|r| !r.is_empty());
                let found = resolved.or_else(|| plugins.find_ladspa_plugin(s("pattern")))
                    .map(|p| (plugins.home.join(".ladspa").join(p.rsplit('/').next().unwrap()), p));
                if found.as_ref().is_some_and(|(staged, _)| staged.is_dir()) {
                    // It was copied into that directory, whose path was used.
                    return None;
                }
                path(found.map(|(_, p)| plugins.reference(p)))
            }
            "dfn_ref" => path(plugins.deep_filter_ref()),
            "find_ladspa" => path(plugins.find_ladspa_plugin(s("pattern"))),
            "find_best_dfn" => path(plugins.find_best_deep_filter()),
            "container_env" => plugins.container_env().unwrap_or("native".into()).into(),
            "reset_host_cache" => {
                plugins.reset_host_cache();
                Value::Null
            }
            _ => panic!("unknown call {name}"),
        })
    }

    fn state(&self) -> Value {
        let rt = &self.runtime;
        let auto: Dict = rt
            .auto_spatial
            .iter()
            .map(|(ch, state)| {
                let since = if let AutoSpatial::Waiting(t) = state { number(*t) } else { Value::Null };
                (ch.to_string(), Value::List(vec![(*state == AutoSpatial::On).into(), since]))
            })
            .collect();
        sorted(dict! {
            "safe" => rt.env.safe_mode, "auto" => auto, "fallback" => rt.output_fallback.as_deref(),
            "absent" => rt.output_absent_since.map(number),
        }.into())
    }

    fn files(&self) -> BTreeMap<String, Option<String>> {
        let (mut out, mut dirs) = (BTreeMap::new(), vec![self.dir.path().join("home"), self.dir.path().join("sys")]);
        while let Some(dir) = dirs.pop() {
            for path in std::fs::read_dir(dir).unwrap().map(|e| e.unwrap().path()) {
                let name = self.world.token(path.to_str().unwrap());
                if path.is_dir() {
                    out.insert(name + "/", None);
                    dirs.push(path);
                } else {
                    let text = std::fs::read(&path).map(|b| self.world.token(&String::from_utf8_lossy(&b)));
                    out.insert(name, Some(text.unwrap_or("<unreadable>".into())));
                }
            }
        }
        out
    }
}

/// The recorded state without when a channel went surround: nothing uses it.
fn known_state(recorded: &Value) -> Value {
    let mut state = Value::loads(text(recorded)).unwrap();
    let auto = state.as_dict_mut().and_then(|d| d.get_mut("auto")).and_then(Value::as_dict_mut).unwrap();
    for v in auto.values_mut() {
        if v.as_list().unwrap()[0].truthy() {
            *v = Value::List(vec![true.into(), Value::Null]);
        }
    }
    state
}

/// Compares one recorded run; None when it is not comparable any more.
fn replay(i: usize, case: &Value) -> Option<Vec<String>> {
    // The graph is read again after a change to the microphone's links, and
    // here it never shows one. asm-pw's own tests do that.
    let moves = |e: &Value| list(e.get("argv")).first().is_some_and(|a| text(a) == "pw-link");
    if list(case.get("calls")).iter().any(|c| text(c.get("fn")) == "micro_link") && list(case.get("log")).iter().any(moves) {
        return None;
    }
    let mut failures = Vec::new();
    let mut fail = |what: String| failures.push(format!("case {i} ({}): {what}", text(case.get("kind"))));
    let mut rig = Rig::new(case);
    for (call, want) in list(case.get("calls")).iter().zip(list(case.get("results"))) {
        let name = text(call.get("fn"));
        if text(want).starts_with("exc:") {
            return None;
        }
        let got = rig.call(name, call.get("args"))?;
        if got.dumps() != text(want) {
            fail(format!("{name}({:.300}): {} instead of {}", call.get("args").dumps(), got.dumps(), text(want)));
        }
    }
    let log: Vec<_> = rig.world.log.lock().unwrap().iter().map(Value::dumps).collect();
    let want: Vec<_> = list(case.get("log")).iter().map(Value::dumps).collect();
    if log != want {
        let at = log.iter().zip(&want).take_while(|(a, b)| a == b).count();
        fail(format!("command {at}: {:?} instead of {:?}", log.get(at), want.get(at)));
    }
    let (state, want) = (rig.state().dumps(), sorted(known_state(case.get("state"))).dumps());
    if state != want {
        fail(format!("state {state} instead of {want}"));
    }
    let time = number(*rig.world.time.lock().unwrap()).dumps();
    if time != text(case.get("mono")) {
        fail(format!("time {time} instead of {}", text(case.get("mono"))));
    }
    let content = |(k, v): (&String, &Value)| (k.clone(), v.as_str().map(String::from));
    let mut want: BTreeMap<_, _> = case.get("before").as_dict().unwrap().iter().map(content).collect();
    for name in strings(case.get("removed")) {
        want.remove(&name);
    }
    want.extend(case.get("after").as_dict().unwrap().iter().map(content));
    let got = rig.files();
    for name in want.keys().chain(got.keys()).collect::<std::collections::BTreeSet<_>>() {
        if want.get(name) != got.get(name) {
            fail(format!("{name}: {:?}\n  instead of {:?}", got.get(name), want.get(name)));
        }
    }
    Some(failures)
}

#[test]
fn replays_the_recorded_runs() {
    let cases: Vec<_> = list(parity().get("cases")).iter().enumerate().collect();
    let next = std::sync::atomic::AtomicUsize::new(0);
    let work = || {
        let take = || cases.get(next.fetch_add(1, std::sync::atomic::Ordering::Relaxed));
        std::iter::from_fn(take).map(|(i, case)| replay(*i, case)).collect::<Vec<_>>()
    };
    let results: Vec<_> = std::thread::scope(|s| {
        let threads: Vec<_> = (0..8).map(|_| s.spawn(work)).collect();
        threads.into_iter().flat_map(|t| t.join().unwrap()).collect()
    });
    let compared = results.iter().flatten().count();
    let failures: Vec<_> = results.into_iter().flatten().flatten().collect();
    let shown = failures.iter().take(12).cloned().collect::<Vec<_>>().join("\n");
    assert!(failures.is_empty(), "{} differences, {compared} compared:\n{shown}", failures.len());
    println!("{compared} of {} compared", cases.len());
    assert!(compared >= 1350, "{compared} compared");
}

#[test]
fn replays_the_recorded_diffs() {
    let list_of = |c: Controls| -> Value {
        Value::List(c.into_iter().map(|(k, v)| Value::List(vec![k.into(), number(v)])).collect())
    };
    for (i, d) in list(parity().get("diffs")).iter().enumerate() {
        let (old, new) = (text(d.get("old")), text(d.get("new")));
        let got = if text(d.get("fn")) == "diff_filter_conf" {
            diff_filter_conf(old, new, d.get("ladspa").truthy()).map(|changed| {
                Value::List(changed.into_iter().map(|(n, c)| Value::List(vec![n.into(), list_of(c)])).collect())
            })
        } else {
            diff_hesuvi_controls(old, new).map(list_of)
        };
        // Where a number could not be read, it raised.
        let want = text(d.get("result")).replace("exc:ValueError", "null");
        assert_eq!(Value::from(got).dumps(), want, "{i}");
    }
}

#[test]
fn hrir_files_of_known_ids() {
    let dir = asm_hrir::dir();
    for case in list(parity().get("package_hrir")) {
        let got = host::hrir_wav(dir, text(case.get("id")));
        let rel = got.map(|p| p.strip_prefix(dir.canonicalize().unwrap()).unwrap().to_str().unwrap().to_string());
        assert_eq!(rel.as_deref(), case.get("rel").as_str(), "{}", text(case.get("id")));
    }
}

fn plain_rig() -> Rig {
    Rig::new(&dict! {"env" => dict! {"active_default" => true, "bundle" => vec!["atmos"], "safe" => false},
        "before" => dict! {"@HOME@/bundle/atmos.wav" => "RIFF-atmos"}}.into())
}

fn restarts(rig: &Rig) -> usize {
    rig.world.log.lock().unwrap().iter().filter(|e| strings(e.get("argv")).starts_with(&["sc".into(), "restart".into()])).count()
}

/// Choosing the HRIR in use again, or one that is gone, interrupted the sound.
#[test]
fn the_same_hrir_does_not_restart_the_chain() {
    let mut rig = plain_rig();
    rig.runtime.apply_hrir_choice("atmos").unwrap();
    assert_eq!(restarts(&rig), 1);
    rig.runtime.apply_hrir_choice("").unwrap();
    rig.runtime.apply_hrir_choice("gone").unwrap();
    assert_eq!(restarts(&rig), 1);
}

/// A marker that is JSON but no object kept safe mode on for ever.
#[test]
fn a_damaged_marker_ends_safe_mode() {
    let mut rig = plain_rig();
    let marker = rig.runtime.env.safe_mode_marker();
    std::fs::create_dir_all(marker.parent().unwrap()).unwrap();
    std::fs::write(&marker, "[1]").unwrap();
    rig.runtime.env.safe_mode = true;
    assert!(rig.runtime.maybe_recover_from_safe_mode());
    assert!(!marker.exists() && !rig.runtime.env.safe_mode);
}

/// filter-chain may have the old copy loaded, so it must not change.
#[test]
fn a_staged_plugin_is_replaced_not_overwritten() {
    use std::os::unix::fs::MetadataExt;
    let rig = plain_rig();
    let sys = rig.dir.path().join("sys");
    std::fs::write(sys.join("a.so"), "new version").unwrap();
    let staged = rig.dir.path().join("home/.ladspa/a.so");
    std::fs::create_dir_all(staged.parent().unwrap()).unwrap();
    std::fs::write(&staged, "old").unwrap();
    let inode = staged.metadata().unwrap().ino();
    let handle = Arc::new(Handle(rig.world.clone()));
    let mut plugins = Plugins::new(rig.dir.path().join("home"), handle);
    plugins.lookup = Arc::new(|k| (k == "container").then(|| "podman".into()));
    let found = plugins.reference(sys.join("a.so").to_str().unwrap().into());
    assert_eq!(found, staged.to_str().unwrap());
    assert_eq!(std::fs::read_to_string(&staged).unwrap(), "new version");
    assert_ne!(staged.metadata().unwrap().ino(), inode);
}

/// A service that cannot be started says nothing about our files (#320).
#[test]
fn no_safe_mode_where_services_cannot_be_controlled() {
    for (key, value) in [("init", Value::from("openrc")), ("sc_fails", true.into())] {
        let mut env = dict! {"active_default" => false};
        env.insert(key.into(), value);
        let conf = "@HOME@/.config/pipewire/filter-chain.conf.d/sonar-micro-eq.conf";
        let mut rig = Rig::new(&dict! {"env" => env, "before" => dict! {conf => "x"}}.into());
        assert!(rig.runtime.ensure_filter_chain_healthy(), "{key}");
        rig.runtime.restart_filter_chain();
        assert!(!rig.runtime.env.safe_mode && !rig.runtime.is_filter_chain_safe_mode_armed(), "{key}");
        assert!(rig.runtime.env.micro_conf_path().exists(), "{key}");
    }
}

/// Reported as a link that failed, it had filter-chain restarted for ever.
#[test]
fn a_convolver_left_out_is_no_failed_link() {
    let spatial = |on: bool| {
        let mut rig = Rig::new(&dict! {
            "env" => dict! {"device" => dict! {"out_game" => "headset"}},
            "before" => dict! {"@HOME@/.config/arctis_manager/sonar_spatial_audio.json" => format!(r#"{{"enabled": {on}}}"#)},
        }.into());
        rig.runtime.ensure_physical_output_links(Some(&Vec::new()), &[]).into_keys().collect::<Vec<_>>()
    };
    assert_eq!(spatial(true), ["hesuvi", "hesuvi_media"]);
    assert_eq!(spatial(false), ["hesuvi_media"]);
}

#[test]
fn every_effect_must_be_in_the_graph() {
    let conf = |n: &str| format!("@HOME@/.config/pipewire/filter-chain.conf.d/{n}.conf");
    let node = |n: &str| {
        format!(r#"{{"id":1,"type":"PipeWire:Interface:Node","info":{{"props":{{"node.name":"effect_input.{n}"}}}}}}"#)
    };
    let graph = |names: &[&str]| {
        let nodes: Vec<_> = names.iter().map(|n| node(n)).collect();
        asm_pw::parse_dump(&format!("[{}]", nodes.join(","))).unwrap()
    };
    let before = dict! {conf("sonar-game-eq") => "x", conf("sink-virtual-surround-7.1-hesuvi") => "x"};
    let rig = Rig::new(&dict! {"before" => before}.into());
    assert!(rig.runtime.effects_loaded(&graph(&["sonar-game-eq", "virtual-surround-7.1-hesuvi"])));
    assert!(!rig.runtime.effects_loaded(&graph(&["sonar-game-eq"])));
    let none = Rig::new(&dict! {"before" => dict! {}}.into());
    assert!(!none.runtime.effects_loaded(&graph(&["sonar-game-eq"])));
}
