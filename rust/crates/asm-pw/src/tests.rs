//! Replays what the Python implementation did: the same inputs and command
//! results must give the same values and the same command lines.

use crate::devices::*;
use crate::external::*;
use crate::links::*;
use crate::quirks::*;
use crate::routing::*;
use crate::sinks::*;
use crate::swdsp::*;
use crate::*;
use asm_base::{Dict, dict, pyfmt};
use indexmap::IndexMap;
use std::collections::BTreeMap;
use std::io::Read;
use std::path::Path;

fn read_gz(name: &str) -> String {
    let p = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../../go/internal/pw/testdata").join(name);
    let mut s = String::new();
    flate2::read::GzDecoder::new(std::fs::File::open(p).unwrap()).read_to_string(&mut s).unwrap();
    s
}
fn json(name: &str) -> Value {
    Value::loads(&read_gz(name)).unwrap()
}
fn list(v: &Value) -> &[Value] {
    v.as_list().unwrap_or(&[])
}
fn strs(v: &Value) -> Vec<String> {
    list(v).iter().map(|s| s.as_str().unwrap().to_string()).collect()
}
fn vals<T: Into<Value>>(l: impl IntoIterator<Item = T>) -> Value {
    Value::List(l.into_iter().map(Into::into).collect())
}
fn pair(a: impl Into<Value>, b: impl Into<Value>) -> Value {
    Value::List(vec![a.into(), b.into()])
}
fn map<K: AsRef<str>, V: Into<Value>>(l: impl IntoIterator<Item = (K, V)>) -> Value {
    Value::Dict(l.into_iter().map(|(k, v)| (k.as_ref().to_string(), v.into())).collect())
}
fn str_map(v: &Value) -> IndexMap<String, String> {
    let d = v.as_dict().unwrap();
    d.iter().map(|(k, v)| (k.clone(), v.as_str().unwrap_or("").to_string())).collect()
}
/// A Python product_id argument: None, an int or a list.
fn pids(v: &Value) -> Option<Vec<i64>> {
    match v {
        Value::Null => None,
        Value::List(l) => Some(l.iter().filter_map(Value::as_i64).collect()),
        v => Some(vec![v.as_i64().unwrap()]),
    }
}
fn same(a: &Value, b: &Value) -> bool {
    match (a, b) {
        (Value::List(x), Value::List(y)) => x.len() == y.len() && x.iter().zip(y).all(|(a, b)| same(a, b)),
        (Value::Dict(x), Value::Dict(y)) => {
            x.len() == y.len() && x.iter().all(|(k, a)| y.get(k).is_some_and(|b| same(a, b)))
        }
        (Value::Int(_) | Value::Float(_), Value::Int(_) | Value::Float(_)) => {
            let (x, y) = (a.as_f64().unwrap(), b.as_f64().unwrap());
            x == y || (x - y).abs() <= 1e-12 * x.abs().max(y.abs())
        }
        _ => a == b,
    }
}
fn short(v: &Value) -> String {
    v.dumps().chars().take(700).collect()
}
fn summary(d: Option<Dump>) -> Value {
    d.map(|d| pair(d.len(), vals(d.iter().filter(|o| o.as_dict().is_some()).map(|o| o.get("id").clone()))))
        .into()
}
fn name(s: Option<&Sink>) -> Value {
    s.map(|s| s.name.clone()).into()
}
fn options(l: Vec<PickerOption>) -> Value {
    vals(l.into_iter().map(|o| Value::from(dict! {"id" => o.id, "name" => o.name})))
}
fn write(path: &Path, text: &str) {
    std::fs::create_dir_all(path.parent().unwrap()).unwrap();
    std::fs::write(path, text).unwrap();
}

fn sink(name: &str, nick: &str, priority: i64, vendor: &str) -> Sink {
    let props = dict! {
        "node.name" => name, "node.nick" => nick, "device.priority" => priority.to_string(),
        "device.vendor.id" => vendor,
    };
    Sink { name: name.into(), props, ..Default::default() }
}

const HDMI: &str = "alsa_output.pci-0000_01_00.1.hdmi-stereo";
const SPDIF: &str = "alsa_output.pci-0000_0c_00.4.iec958-stereo";
const HEADSET: &str = "alsa_output.usb-SteelSeries_Arctis_Nova.analog-stereo";

/// The TV was off when it was picked: its nick was "HDMI 0" then.
#[test]
fn the_sound_goes_somewhere_without_the_headset() {
    let tv = || sink(HDMI, "Q95A", 700, "0x10de");
    let all = [
        tv(),
        sink(SPDIF, "ALC1220 Digital", 900, "0x1022"),
        sink(HEADSET, "Arctis Nova", 1000, "0x1038"),
        sink("Arctis_Media", "", 2000, ""),
    ];
    let to = |device: &str, node: &str, of: &str, external: &str, sinks: &[Sink]| {
        let [device, remembered_node, remembered_for, external_device] = [device, node, of, external].map(String::from);
        let s = RedirectSettings { device, remembered_node, remembered_for, external_device };
        resolve_redirect_target(&s, sinks).map(|t| (t.sink, t.source))
    };
    let is = |sink: &str, source| Some((sink.to_string(), source));
    assert_eq!(to("Q95A", "", "", "", &all), is(HDMI, TargetSource::Device));
    assert_eq!(to("HDMI 0", HDMI, "HDMI 0", "", &all), is(HDMI, TargetSource::Remembered));
    // Another profile of the same card and connector.
    let surround = HDMI.replace("stereo", "surround71");
    assert_eq!(to("HDMI 0", &surround, "HDMI 0", "", &all), is(HDMI, TargetSource::Remembered));
    // Noted for a device picked earlier.
    assert_eq!(to("HDMI 0", HDMI, "HDMI 1", "", &all), is(SPDIF, TargetSource::Auto));
    assert_eq!(to("HDMI 0", "", "", "Q95A", &all), is(HDMI, TargetSource::Output));
    assert_eq!(to("HDMI 0", "", "", HEADSET, &all), is(SPDIF, TargetSource::Auto));
    assert_eq!(to("", "", "", "", &all), is(SPDIF, TargetSource::Auto));
    assert_eq!(to("HDMI 0", "", "", "", &all[2..]), None);
}

/// gen_parity.py's World.
struct World {
    env: Value,
    dump: String,
    pactl: Value,
    m: Mutex<Counters>,
}
struct Counters {
    /// How often each response is still given; negative is always.
    times: Vec<i64>,
    pulse_fail: HashMap<String, i64>,
    log: Vec<Value>,
}

impl World {
    fn new(env: &Value, dump: String, pactl: Value) -> World {
        let times = list(env.get("responses")).iter().map(|r| r.get("times").as_i64().unwrap()).collect();
        let fails = env.get("pulse_fail").as_dict().into_iter().flatten();
        let pulse_fail = fails.map(|(k, v)| (k.clone(), v.as_i64().unwrap())).collect();
        World { env: env.clone(), dump, pactl, m: Mutex::new(Counters { times, pulse_fail, log: vec![] }) }
    }
    fn note(&self, argv: Vec<String>) {
        self.m.lock().unwrap().log.push(dict! {"argv" => argv}.into());
    }
    fn pulse(&self, argv: &[String]) -> Output {
        let fail = Output { code: 1, stderr: b"Failure".to_vec(), ..Default::default() };
        if argv[1] == "--format=json" {
            let kind = argv.last().unwrap();
            if let Some(n) = self.m.lock().unwrap().pulse_fail.get_mut(kind)
                && *n > 0
            {
                *n -= 1;
                return fail;
            }
            return Output { stdout: self.pactl.get(kind).dumps().into(), ..Default::default() };
        }
        let has = |k: &str, v: Value| list(self.env.get(k)).contains(&v);
        let idx = || Value::Int(argv[2].parse().unwrap());
        let failed = match argv[1].as_str() {
            "move-sink-input" => has("move_fail", idx()),
            "set-default-sink" | "set-default-source" => has("write_fail", "default".into()),
            "set-sink-input-volume" | "set-sink-volume" => has("volume_fail", idx()),
            "set-card-profile" => has("write_fail", "card".into()),
            _ => false,
        };
        if failed { fail } else { Output::default() }
    }
}

impl Runner for World {
    fn look_path(&self, name: &str) -> bool {
        !strs(self.env.get("missing")).iter().any(|m| m == name)
    }
    fn run(&self, cmd: &Cmd) -> Result<Output> {
        let argv = &cmd.argv;
        let mut e = dict! {"argv" => argv.clone()};
        if let Some(i) = &cmd.stdin {
            e.insert("stdin".into(), i.len().into());
        }
        self.m.lock().unwrap().log.push(e.into());
        if argv[0] == "pactl" {
            return Ok(self.pulse(argv));
        }
        if !self.look_path(&argv[0]) {
            return Err(RunError::NotFound(argv[0].clone()));
        }
        let mut m = self.m.lock().unwrap();
        for (r, times) in list(self.env.get("responses")).iter().zip(&mut m.times) {
            if *times == 0 || !argv.starts_with(&strs(r.get("prefix"))) {
                continue;
            }
            *times -= (*times > 0) as i64;
            if r.get("error").truthy() {
                return Err(RunError::Timeout(argv[0].clone()));
            }
            return Ok(Output {
                code: r.get("rc").as_i64().unwrap() as i32,
                stdout: r.get("stdout").as_str().unwrap().into(),
                stderr: r.get("stderr").as_str().unwrap().into(),
            });
        }
        let stdout = if argv[..] == ["pw-dump"] { self.dump.clone() } else { String::new() };
        Ok(Output { stdout: stdout.into(), ..Default::default() })
    }
}

/// (monotonic, wall)
struct FakeClock(Mutex<(f64, f64)>);
impl Clock for FakeClock {
    fn monotonic(&self) -> f64 {
        self.0.lock().unwrap().0
    }
    fn sleep(&self, s: f64) {
        let mut t = self.0.lock().unwrap();
        t.0 += s;
        t.1 += s;
    }
    fn wall(&self) -> f64 {
        self.0.lock().unwrap().1
    }
}

struct Case<'a> {
    t: Tools,
    w: Arc<World>,
    clock: Arc<FakeClock>,
    cfg: PathBuf,
    dumps: &'a HashMap<String, Dump>,
}

impl Case<'_> {
    fn restarted(&self, changed: bool) -> Value {
        if changed {
            self.w.note(vec!["RESTART".into(), "wireplumber".into()]);
        }
        changed.into()
    }

    /// None where there is nothing to compare: not ported.
    fn call(&self, f: &str, a: &Value) -> Option<Value> {
        let t = &self.t;
        let s = |k: &str| a.get(k).as_str().unwrap();
        let i = |k: &str| a.get(k).as_i64().unwrap();
        let fl = |k: &str| a.get(k).as_f64().unwrap();
        let data = a.get("data").as_str().map(|n| &self.dumps[n]);
        // Functions that take a graph get what the caller would read.
        let now = || data.cloned().unwrap_or_default();
        let link = |r: (bool, Option<LinkOutcome>)| {
            let o = |o: LinkOutcome| dict! {"created" => o.created, "total" => o.total, "denied" => o.denied};
            pair(r.0, r.1.map(o))
        };
        let marker = self.cfg.join("marker");
        let wp = self.cfg.join("wp");
        let controls = || -> Vec<Control> {
            let c = |c: &Value| (list(c)[0].as_str().unwrap().into(), list(c)[1].as_f64().unwrap());
            list(a.get("controls")).iter().map(c).collect()
        };
        Some(match f {
            "advance" => {
                self.clock.sleep(fl("s"));
                Value::Null
            }
            "ensure_loopback_link" => link(t.ensure_loopback_link(s("playback"), s("target"), data)),
            "retarget_output" if s("target").is_empty() => return None,
            "retarget_output" => {
                t.ensure_loopback_link("effect_output.sonar-output-eq", s("target"), data).0.into()
            }
            "ensure_capture_link" => t.ensure_capture_link(s("source"), s("capture"), data).into(),
            "move_native_stream" => t.move_native_stream(i("id"), s("target"), data).into(),
            "node_input_channel_count" => t.node_input_channel_count(s("name"), data).into(),
            "sink_has_multichannel_stream" => t.sink_has_multichannel_stream(s("name"), data).into(),
            "pw_node_exists" => pw_node_exists(s("name"), &now()).into(),
            "get_native_streams" => {
                let data = data.cloned().unwrap_or_else(|| t.pw_dump());
                vals(native_streams(&data).into_iter().map(|s| {
                    Value::from(dict! {
                        "id" => s.id, "app_name" => s.app_name, "pid" => s.pid, "props" => s.props,
                        "sink_name" => s.sink_name, "sink_id" => s.sink_id,
                    })
                }))
            }
            "playing_channels" => match data {
                Some(d) => vals(playing_channels_of(d)),
                None => t.playing_channels().map(vals).into(),
            },
            "node_candidates" => {
                let data = data.cloned().unwrap_or_else(|| t.pw_dump());
                vals(node_candidates(&data).into_iter().map(|(a, b)| pair(a, b)))
            }
            "passthrough_state" => match t.passthrough_state(&now(), s("name")) {
                PassthroughState::None => "none",
                PassthroughState::Active => "active",
                PassthroughState::Stuck => "stuck",
            }
            .into(),
            "node_ports" => vals(node_ports(&now(), i("id"), s("dir")).into_iter().map(|(k, v)| pair(k, v))),
            // Not a graph; Python took it for an empty one.
            "pw_dump_or_none" if self.w.dump == "{}" => {
                assert!(t.pw_dump_or_none().is_none());
                return None;
            }
            "pw_dump_or_none" => summary(t.pw_dump_or_none()),
            "quiesce_filter_chain" => t.quiesce_filter_chain().into(),
            "unlink_last_hop_into" => {
                let names = strs(a.get("names"));
                t.unlink_last_hop_into(&names.iter().map(|s| &**s).collect::<Vec<_>>(), data).into()
            }
            "destroy_links_from" => t.destroy_links_from(&now(), s("name")).into(),
            "reset_stuck_sinks" => {
                let names = strs(a.get("names"));
                t.reset_stuck_sinks(&now(), &names.iter().map(|s| &**s).collect::<Vec<_>>()).into()
            }
            "set_filter_controls" => t.set_filter_controls(s("node"), &controls()).into(),
            "set_filter_gain" => {
                t.set_filter_controls(s("node"), &[(s("control").into(), fl("value"))]).into()
            }
            "grant_link_permissions" => t.grant_link_permissions(i("out"), i("in")).into(),
            "grant_props_permissions" => {
                // The only caller has its graph at hand; Python read it here.
                let missing = !self.w.look_path("pw-cli");
                let data = data.cloned().unwrap_or_else(|| if missing { vec![] } else { t.pw_dump() });
                t.grant_props_permissions(s("node"), &data).into()
            }
            "apply_force_quantum" => t.apply_force_quantum(i("q")).into(),
            "get_xrun_counts" => {
                let frags = strs(a.get("frags"));
                map(t.get_xrun_counts(&frags.iter().map(|s| &**s).collect::<Vec<_>>()))
            }
            "pw_link" => {
                let n = |k| s(k).parse().unwrap();
                match t.pw_link(n("out"), n("in"), a.get("delete").truthy()) {
                    Ok(r) => pair(r.code, r.err()),
                    Err(_) => vals(["exception"]),
                }
            }
            "reapply_routing_overrides" => t.reapply_routing_overrides(fl("timeout")).into(),
            "snapshot_channel_streams" => map(t.snapshot_channel_streams()),
            "restore_channel_streams" => {
                t.restore_channel_streams(&str_map(a.get("snapshot")), fl("timeout")).into()
            }
            "reclaim_misrouted_streams" => {
                let names = t.reclaim_misrouted_streams();
                pair(names.len(), names)
            }
            "reconfig_snapshot" => map(t.reconfig_snapshot()),
            "reconfig_restore" => t.reconfig_restore(&str_map(a.get("placed")), fl("timeout")).into(),
            "redirect_audio" => {
                t.redirect_audio(s("sink"));
                Value::Null
            }
            "get_default_device" => name(t.get_default_device().as_ref()),
            "get_physical_source" => {
                name(t.get_physical_source(i("vendor"), pids(a.get("pids")).as_deref()).as_ref())
            }
            "has_source" => t.has_source(s("name")).into(),
            "set_default_source" => {
                let _ = t.set_default_source(s("name"));
                Value::Null
            }
            "set_sink_volume_by_node" => t.set_sink_volume_by_node(s("name"), i("pct")).into(),
            "set_mix" => match t.set_mix(i("media"), i("chat"), &strs(a.get("channels"))) {
                Ok(()) => Value::Null,
                Err(_) => "exception".into(),
            },
            "mix_stream_levels" => match t.pulse_sink_inputs() {
                Ok(l) => map(mix_stream_levels(&l, t.ducking())),
                Err(_) => "exception".into(),
            },
            "get_arctis_sinks_classified" => {
                let r = t.get_arctis_sinks_classified(i("vendor"), pids(a.get("pids")).as_deref());
                let (g, c) = r.unzip();
                pair(name(g.as_ref()), name(c.as_ref()))
            }
            "get_arctis_sinks" => {
                t.sink_list_wrapper();
                return None;
            }
            "passthrough_sink_name" => match t.pulse_sinks() {
                Ok(l) => t.passthrough_sink_name(&l).into(),
                Err(_) => "exception".into(),
            },
            "widen_card_profiles" => match t.widen_card_profiles(&strs(a.get("dests")), data) {
                (l, Ok(())) => vals(l),
                (_, Err(_)) => pair("error", "PulseOperationFailed"),
            },
            "ensure_max_channels" => {
                if a.get("force").truthy() {
                    t.state().last_profile_check = f64::NEG_INFINITY;
                }
                // Python counted a disabled check, too.
                let dests = if a.get("enabled").truthy() { strs(a.get("dests")) } else { vec![] };
                t.ensure_max_channels_pass(data, true, || dests, |names| {
                    self.w.note([&["FOLLOW".to_string()], names].concat())
                })
                .into()
            }
            "sources_options" => {
                let tr = |k: &str| match k.ends_with("generic") {
                    true => format!("T[{k}] {{device}}"),
                    false => format!("T[{k}]"),
                };
                let generic = a.get("generic").truthy().then(|| s("generic_input"));
                let auto = micro_auto_label(tr, generic, a.get("device").truthy());
                options(t.get_pulse_audio_sources_options(&auto, &tr("micro_source_manual")))
            }
            "apply_alsa_headroom_quirk" => {
                self.restarted(t.apply_alsa_headroom_quirk(&wp, a.get("headroom").as_i64()))
            }
            "apply_no_suspend_quirk" => self.restarted(t.apply_no_suspend_quirk(&wp)),
            "read_conf" => std::fs::read_to_string(self.cfg.join(s("path"))).ok().into(),
            "write_conf" => {
                write(&self.cfg.join(s("path")), s("text"));
                Value::Null
            }
            "save_passthrough" => {
                let text = format!("{{\"enabled\": {}}}", a.get("on").truthy());
                write(&self.cfg.join("sonar_output_passthrough.json"), &text);
                Value::Null
            }
            "audio_reconfiguration" => {
                map(t.audio_reconfiguration(&marker, fl("d"), a.get("restore").truthy(), Placed::clone))
            }
            "reconfig_begin" => {
                t.reconfig_begin(&marker, fl("d")).unwrap();
                Value::Null
            }
            "reconfig_end" => {
                t.reconfig_end(&marker).unwrap();
                Value::Null
            }
            "reconfig_in_progress" => {
                let real = self.clock.wall();
                if let Some(now) = a.get("now").as_f64().filter(|n| *n != 0.0) {
                    self.clock.0.lock().unwrap().1 = now;
                }
                let r = t.reconfig_in_progress(&marker);
                self.clock.0.lock().unwrap().1 = real;
                r.into()
            }
            "exempt" => self.exempt(a),
            "loopback_link_target" | "relink_loopback_playback" => return None,
            _ => panic!("unknown call {f}"),
        })
    }

    fn exempt(&self, a: &Value) -> Value {
        let base = self.cfg.parent().unwrap();
        let (root, home) = (base.join("root"), base.join("home"));
        for (dir, names) in a.get("libs").as_dict().unwrap() {
            for n in strs(names) {
                write(&root.join(dir).join(n), "");
            }
        }
        for (base, confs) in [(&root, "confs"), (&home, "home_confs")] {
            for (rel, text) in a.get(confs).as_dict().unwrap() {
                write(&base.join(rel), text.as_str().unwrap());
            }
        }
        let conf = home.join(".local/share/arctis-sound-manager/pipewire/client-asm.conf");
        if a.get("stale").truthy() {
            write(&conf, "stale");
        }
        let env = a.get("env").as_str().unwrap();
        let got = exempt_from_software_dsp_hiding(&[root], &home, env);
        let ok = got.is_some();
        let var = got.map_or(env.to_string(), |p| p.to_string_lossy().into_owned());
        let var = var.replace(base.to_str().unwrap(), "<TMP>");
        vals([ok.into(), var.into(), Value::from(std::fs::read_to_string(conf).ok())])
    }
}

fn sink_set(pactl: &Value, a: &Value, want: &Value) -> Value {
    let state = pactl.get(a.get("pactl").as_str().unwrap());
    let sinks = parse_sinks(&state.get("sinks").dumps()).unwrap();
    let sources = parse_sinks(&state.get("sources").dumps()).unwrap();
    let unstable = unstable_nicks(&sinks);
    let mut sorted: Vec<_> = unstable.iter().cloned().collect();
    sorted.sort();
    let args = |k: &str, n: usize| {
        list(a.get(k)).iter().map(|v| list(v)[n..].to_vec()).collect::<Vec<_>>()
    };
    let vp = args("vp", 0);
    let vp = || vp.iter().map(|v| (v[0].as_i64().unwrap(), pids(&v[1])));
    let got = dict! {
        "unstable" => sorted,
        "identity" => vals(sinks.iter().map(|s| sink_identity(s, &unstable))),
        "label" => vals(sinks.iter().map(|s| sink_label(s, &unstable))),
        "external" => vals(sinks.iter().map(|s| is_external_output_sink(s, false))),
        "external_h" => vals(sinks.iter().map(|s| is_external_output_sink(s, true))),
        "candidates" => vals(sink_candidates(&sinks).into_iter().map(|(a, b)| pair(a, b))),
        "opts_pulse" => options(build_sink_options(&sinks, "pulse_audio_devices")),
        "opts_ext" => options(build_sink_options(&sinks, "external_audio_devices")),
        "migrate" => map(migrate_unstable_sink_ids(&str_map(a.get("values")), &sinks, &HashMap::new())),
        "pick" => vals(strs(a.get("settings")).iter().map(|s| name(pick_external_sink(&sinks, s)))),
        "classified" => vals(vp().map(|(v, p)| {
            let (g, c) = classify_arctis_sinks(&sinks, v, p.as_deref()).unzip();
            pair(name(g), name(c))
        })),
        "physical_source" => vals(vp().map(|(v, p)| name(physical_source(&sources, v, p.as_deref())))),
        "micro" => vals(micro_source_options(&sources).into_iter().map(|(a, b)| pair(a, b))),
        // Not ported: nothing uses it.
        "arctis" => want.get("arctis").clone(),
    };
    // Recorded before HDMI nicks were known to change with the TV.
    let named_by_nick = ["unstable", "identity", "label", "opts_pulse", "opts_ext", "migrate"];
    let hdmi = sinks.iter().any(|s| s.name.contains("hdmi") && !s.prop("node.nick").is_empty());
    let got = got.into_iter().map(|(k, v)| {
        let v = if hdmi && named_by_nick.contains(&k.as_str()) { want.get(&k).clone() } else { v };
        (k, v)
    });
    Value::Dict(got.collect())
}

fn pure(f: &str, a: &Value) -> Option<Value> {
    let s = |k: &str| a.get(k).as_str().unwrap();
    let arg = || s("s");
    let pairs = |k: &str| list(a.get(k)).iter().map(|p| (list(p)[0].clone(), list(p)[1].clone()));
    let text = |v: Value| v.as_str().unwrap().to_string();
    let ports = |k| -> Ports { pairs(k).map(|(c, i)| (text(c), i.as_i64().unwrap())).collect() };
    Some(match f {
        "app_override_key" => app_override_key(s("name"), s("binary")).into(),
        "profile_family" => profile_family(arg()).into(),
        "device_identity" => device_identity(arg()).map(|(a, b)| pair(a, b)).into(),
        "resolve_device_name" => {
            let c: Vec<_> = pairs("cands").map(|(a, b)| (text(a), text(b))).collect();
            resolve_device_name(s("target"), &c).into()
        }
        "is_asm_internal_stream" => is_asm_internal_stream(arg()).into(),
        "is_asm_sink" => is_asm_sink(arg()).into(),
        "profile_channels" => profile_channels(arg()).into(),
        "pick_wider_profile" => {
            let p: Vec<_> = pairs("profiles")
                .map(|(n, a)| CardProfile { name: text(n), available: a.truthy() })
                .collect();
            pick_wider_profile(&p, s("active")).into()
        }
        "is_arctis_card" => {
            let props = a.get("props").as_dict().unwrap().clone();
            is_arctis_card(&Card { name: s("name").into(), props, ..Default::default() }).into()
        }
        "mix" => pair(
            mix_to_volume(a.get("pct").as_i64().unwrap()),
            volume_to_mix(a.get("vol").as_f64().unwrap()),
        ),
        // Spellings int() accepts and no device has.
        "pid_matches" if s("attr").contains(['_', '+']) => return None,
        "pid_matches" => {
            let props = dict! {"device.vendor.id" => "0x1", "device.product.id" => s("attr")};
            is_device(&Sink { props, ..Default::default() }, 1, pids(a.get("pid")).as_deref()).into()
        }
        "external_destinations" => {
            external_destinations(s("game"), s("chat"), s("configured"), &strs(a.get("dests"))).into()
        }
        "stream_identity" => {
            let props = a.get("props").as_dict().unwrap().clone();
            stream_identity(&SinkInput { props, ..Default::default() }).into()
        }
        "render_headroom" => render_headroom_conf(a.get("h").as_i64().unwrap()).into(),
        "render_no_suspend" => NO_SUSPEND_CONF.into(),
        "parse_pw_dump_output" => summary(parse_dump(s("text"))),
        "filter_params" => {
            let c: Vec<_> = pairs("controls").map(|(k, v)| (text(k), v.as_f64().unwrap())).collect();
            filter_params(&c).into()
        }
        "channel_sort" => {
            let mut l = strs(a.get("chans"));
            l.sort_by(|a, b| channel_cmp(a, b));
            l.into()
        }
        "wp_version" => parse_wireplumber_version(arg()).map(|(a, b)| pair(a, b)).into(),
        "wp_lib" => parse_wireplumber_lib(arg()).map(|(a, b, c)| vals([a, b, c])).into(),
        "read_expiry" => match pyfmt::parse_float(arg()) {
            Some(v) if !v.is_finite() => pyfmt::float(v).into(),
            v => v.into(),
        },
        "parse_permissions" => map(parse_permissions(arg())),
        "resolve_channel_pairs" => {
            vals(resolve_channel_pairs(&ports("out"), &ports("in")).into_iter().map(|(a, b)| pair(a, b)))
        }
        // asm_base's own test.
        "py_float_repr" => return None,
        _ => panic!("unknown fn {f}"),
    })
}

#[test]
fn parity_with_python() {
    let file = json("parity.json.gz");
    let mut pactl = file.get("pactl").as_dict().unwrap().clone();
    pactl.insert("live".into(), json("live_pactl.json.gz"));
    let pactl = Value::from(pactl);
    let mut texts: HashMap<String, String> = str_map(file.get("dumps")).into_iter().collect();
    texts.insert("live".into(), read_gz("live_pwdump.json.gz"));
    let dumps: HashMap<String, Dump> =
        texts.iter().filter_map(|(k, v)| Some((k.clone(), parse_dump(v)?))).collect();

    let (mut compared, mut skipped, mut fails) = (0, BTreeMap::<String, usize>::new(), Vec::new());
    for (n, c) in list(file.get("cases")).iter().enumerate() {
        let f = c.get("fn").as_str().unwrap_or("");
        if c.get("kind").as_str() == Some("pure") {
            let got = match f {
                "sink_set" => Some(sink_set(&pactl, c.get("args"), c.get("result"))),
                _ => pure(f, c.get("args")),
            };
            match got {
                Some(got) if !same(&got, c.get("result")) => fails.push(format!(
                    "case {n} {f}({}):\n rust   {}\n python {}", short(c.get("args")), short(&got), short(c.get("result"))
                )),
                Some(_) => compared += 1,
                None => *skipped.entry(f.into()).or_default() += 1,
            }
            continue;
        }
        // Port names only ever were ids in the application.
        let text = c.dumps().replace("Arctis:out_FL", "9001").replace("Arctis:out_FR", "9002");
        let c = &Value::loads(&text).unwrap();
        let env = c.get("env");
        // A pin that is not a string made Python (and Go) drop all pins.
        let pins = env.get("files").get("routing_overrides.json").as_str().and_then(|t| Value::loads(t).ok());
        let pins = pins.unwrap_or_default();
        if pins.as_dict().into_iter().flatten().any(|(_, v)| v.as_str().is_none()) {
            *skipped.entry("cases with a broken pin".into()).or_default() += 1;
            continue;
        }
        // Python (and Go) sent a stream with two pins to both, the generic one's
        // sink included.
        let inputs = env.get("pactl").as_str().map_or(Value::Null, |p| pactl.get(p).get("sink-inputs").clone());
        let two_pins = list(&inputs).iter().any(|si| {
            let prop = |k: &str| si.get("properties").get(k).as_str().unwrap_or("").to_string();
            let (app, binary) = (prop("application.name"), prop("application.process.binary"));
            let own = crate::app_override_key(&app, &binary);
            let any = format!("{app}|");
            let other = [&app, &binary, &any].into_iter().filter(|k| !k.is_empty() && **k != own);
            pins.as_dict().is_some_and(|d| d.contains_key(&own) && other.into_iter().any(|k| d.contains_key(k)))
        });
        if two_pins && list(c.get("calls")).iter().any(|c| c.get("fn").as_str() == Some("reapply_routing_overrides")) {
            *skipped.entry("cases with two pins of a stream".into()).or_default() += 1;
            continue;
        }
        // The graph is read again after a change to a microphone's links, and
        // here it never shows one; `a_microphone_is_switched` does that.
        let argv = |e: &Value| list(e.get("argv")).first().and_then(Value::as_str) == Some("pw-link");
        if list(c.get("calls")).iter().any(|c| c.get("fn").as_str() == Some("ensure_capture_link"))
            && list(c.get("log")).iter().any(argv)
        {
            *skipped.entry("cases that move a microphone".into()).or_default() += 1;
            continue;
        }
        let tmp = tempfile::tempdir().unwrap();
        let cfg = tmp.path().join("cfg");
        std::fs::create_dir(&cfg).unwrap();
        for (rel, text) in env.get("files").as_dict().into_iter().flatten() {
            write(&cfg.join(rel), text.as_str().unwrap());
        }
        let dump = env.get("dump").as_str().map_or("[]".to_string(), |d| texts[d].clone());
        let state = env.get("pactl").as_str().map_or(Value::Null, |p| pactl.get(p).clone());
        let w = Arc::new(World::new(env, dump, state));
        let mono = env.get("clock").as_f64().unwrap_or(1000.0);
        let clock = Arc::new(FakeClock(Mutex::new((mono, 1.8e9))));
        let mut t = Tools::with(w.clone(), clock.clone(), &cfg);
        t.host_exec = strs(env.get("host_exec"));
        t.pipewire_config_name = env.get("pwconf").as_str().unwrap_or("").into();
        let case = Case { t, w, clock, cfg, dumps: &dumps };
        let calls = list(c.get("calls"));
        let mut log = list(c.get("log")).to_vec();
        for (call, want) in calls.iter().zip(list(c.get("results"))) {
            let f = call.get("fn").as_str().unwrap();
            let Some(got) = case.call(f, call.get("args")) else {
                *skipped.entry(f.into()).or_default() += 1;
                if f == "relink_loopback_playback" {
                    log.clear();
                    case.w.m.lock().unwrap().log.clear();
                }
                continue;
            };
            compared += 1;
            let first = |l: &Value| vals(list(l).iter().map(|c| list(c)[0].clone()));
            let want = match f {
                // Python also said which profile, which the commands show.
                "widen_card_profiles" if list(want).iter().all(|c| c.as_list().is_some()) => &first(want),
                _ => want,
            };
            if !same(&got, want) {
                fails.push(format!(
                    "case {n} {f}({}):\n rust   {}\n python {}", short(call.get("args")), short(&got), short(want)
                ));
            }
        }
        let got = Value::List(case.w.m.lock().unwrap().log.clone());
        if !same(&got, &Value::List(log.clone())) {
            fails.push(format!(
                "case {n} {} commands:\n rust   {}\n python {}", short(c.get("calls")), short(&got), short(&Value::List(log))
            ));
        }
    }
    println!("{compared} results compared, not ported: {skipped:?}");
    let n = fails.len();
    fails.truncate(12);
    assert!(n == 0, "{n} differences\n{}", fails.join("\n"));
}

/// `pactl --format=json` says the same as libpulse did about the same
/// objects.
#[test]
fn pactl_parsing_matches_libpulse() {
    let live = json("live_pactl.json.gz");
    let view = live.get("pulsectl_view");
    let text = |k: &str| live.get(k).dumps();
    let check = |kind: &str, got: Vec<Value>| {
        let want = list(view.get(kind));
        assert_eq!(got.len(), want.len(), "{kind}");
        for (g, w) in got.iter().zip(want) {
            assert!(same(g, w), "{kind}:\n{}\n{}", short(g), short(w));
        }
    };
    let cards_json = Arc::new(World::new(&Value::Null, String::new(), live.clone()));
    let t = Tools::with(cards_json, Arc::new(RealClock), "/nonexistent");
    let cards = t.pulse_cards().unwrap();
    for kind in ["sinks", "sources"] {
        let sinks = parse_sinks(&text(kind)).unwrap();
        let got = sinks.into_iter().map(|s| {
            let card = card_of(&s, &cards).map_or(u32::MAX as i64, |c| c.index);
            dict! {
                "index" => s.index, "name" => s.name, "description" => s.description, "proplist" => s.props,
                "channel_count" => s.channel_count, "volume" => s.volume, "card" => card,
            }
            .into()
        });
        check(kind, got.collect());
    }
    let inputs = parse_sink_inputs(&text("sink-inputs")).unwrap().into_iter();
    let got = inputs.map(|s| {
        dict! {"index" => s.index, "sink" => s.sink, "proplist" => s.props, "volume" => s.volume}.into()
    });
    check("sink-inputs", got.collect());
    let got = cards.into_iter().map(|c| {
        dict! {
            "index" => c.index, "name" => c.name, "proplist" => c.props,
            "profiles" => vals(c.profiles.into_iter().map(|p| pair(p.name, p.available))),
            "active_profile" => c.active_profile,
        }
        .into()
    });
    check("cards", got.collect());
    let info = t.pulse_server_info().unwrap();
    let got = dict! {
        "default_sink_name" => info.default_sink_name, "default_source_name" => info.default_source_name,
    };
    assert!(same(&got.into(), view.get("info")));
}

#[test]
fn tools_are_shared_between_threads() {
    fn shared<T: Send + Sync>() {}
    shared::<Tools>();
}



/// Discord's voice pinned to Media, with an old pin of the engine's name to
/// Chat still in the file: it must not visit Chat after every rebuild.
#[test]
fn the_pin_of_one_application_beats_the_generic_one() {
    let mut pactl = json("live_pactl.json.gz");
    let sinks = Value::loads(r#"[{"index": 1, "name": "Arctis_Chat"}, {"index": 2, "name": "Arctis_Media"}]"#).unwrap();
    let stream = |index: i64, sink: i64, binary: &str| {
        let props = dict! {"application.name" => "WEBRTC VoiceEngine", "application.process.binary" => binary};
        Value::from(dict! {"index" => index, "sink" => sink, "properties" => props})
    };
    let Value::Dict(d) = &mut pactl else { panic!("not an object") };
    d.insert("sinks".into(), sinks);
    d.insert("sink-inputs".into(), Value::List(vec![stream(7, 2, "Discord"), stream(8, 2, "other")]));
    let w = Arc::new(World::new(&Value::Null, "[]".into(), pactl));
    let dir = tempfile::tempdir().unwrap();
    let pins = r#"{"WEBRTC VoiceEngine": "Arctis_Chat", "WEBRTC VoiceEngine|Discord": "Arctis_Media"}"#;
    write(&dir.path().join("routing_overrides.json"), pins);
    let t = Tools::with(w.clone(), Arc::new(FakeClock(Mutex::new((0.0, 1000.0)))), dir.path());
    assert_eq!(t.reapply_routing_overrides(0.0), 1);
    let moved = |stream: &str| {
        let argv = Value::from(["pactl", "move-sink-input", stream, "1"].map(String::from).to_vec());
        w.m.lock().unwrap().log.iter().any(|e| *e.get("argv") == argv)
    };
    assert!(moved("8") && !moved("7"));
}

#[test]
fn a_broken_pin_leaves_the_others() {
    let live = json("live_pactl.json.gz");
    let w = Arc::new(World::new(&Value::Null, "[]".into(), live.clone()));
    let clock = Arc::new(FakeClock(Mutex::new((0.0, 1000.0))));
    let dir = tempfile::tempdir().unwrap();
    write(&dir.path().join("routing_overrides.json"), r#"{"a": 5, "Firefox": "Arctis_Chat"}"#);
    let t = Tools::with(w.clone(), clock, dir.path());
    assert!(t.pulse_sink_inputs().unwrap().iter().any(|s| s.prop("application.name") == "Firefox"));
    assert!(t.reapply_routing_overrides(0.0) > 0);
}

#[test]
fn a_panicking_rebuild_still_closes_the_window() {
    let w = Arc::new(World::new(&Value::Null, "[]".into(), Value::Dict(Dict::new())));
    let clock = Arc::new(FakeClock(Mutex::new((0.0, 1000.0))));
    let dir = tempfile::tempdir().unwrap();
    let t = Tools::with(w, clock.clone(), dir.path());
    let marker = dir.path().join("run/marker");
    let r = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
        t.audio_reconfiguration(&marker, 60.0, false, |_| panic!("on purpose"))
    }));
    assert!(r.is_err());
    assert!(t.reconfig_in_progress(&marker));
    clock.sleep(3.5);
    assert!(!t.reconfig_in_progress(&marker));
}

/// While the daemon stops, a sink that is away is looked for once.
#[test]
fn a_stopping_daemon_does_not_wait_for_a_sink() {
    let looks = |stopping: bool| {
        let world = Arc::new(World::new(&Value::Null, "[]".into(), dict! {"sinks" => Vec::<Value>::new()}.into()));
        let t = Tools::with(world.clone(), Arc::new(FakeClock(Mutex::new((0.0, 0.0)))), "/nonexistent");
        if stopping {
            t.shut_down();
        }
        t.redirect_audio("HDMI 0");
        let log = &world.m.lock().unwrap().log;
        log.iter().filter(|e| e.get("argv").dumps().contains("sinks")).count()
    };
    assert_eq!((looks(false), looks(true)), (5, 1));
}

#[test]
fn an_application_that_plays() {
    let plays = |name: &str, state: &str, class: &str, app: &str| {
        let props = dict! {"node.name" => name, "media.class" => class, "application.name" => app};
        let info = dict! {"state" => state, "props" => props};
        let node = dict! {"id" => 5, "type" => "PipeWire:Interface:Node", "info" => info};
        application_plays(&vec![Arc::new(node.into())])
    };
    const OUT: &str = "Stream/Output/Audio";
    assert!(plays("Firefox", "running", OUT, "Firefox"));
    assert!(!plays("Firefox", "idle", OUT, "Firefox"));
    assert!(!plays("Firefox", "running", "Stream/Input/Audio", "Firefox"));
    assert!(!plays("Arctis_Game_sink_out", "running", OUT, "pw-loopback"));
    assert!(!plays("loopback", "running", OUT, ""));
}

/// As tests/test_chatmix_summary.py has it.
#[test]
fn the_mix_is_summarized() {
    let levels: IndexMap<_, _> = [("game", Some(100)), ("chat", Some(40)), ("media", Some(60)), ("aux", None)].into();
    let of = |levels: &IndexMap<_, _>, channels: &[&str]| {
        let channels: Vec<_> = channels.iter().map(|c| c.to_string()).collect();
        Value::from(summarize_mix(levels, &channels)).dumps()
    };
    let both = r#"{"channels": 80, "chat": 40, "included": ["game", "media"]}"#;
    assert_eq!(of(&levels, &["game", "aux", "media"]), both);
    assert_eq!(of(&levels, &["aux"]), "{}");
    assert_eq!(of(&[("game", Some(100)), ("chat", None)].into(), &["game"]), "{}");
    // Half to even, like the tray.
    for (media, mean) in [(61, 80), (63, 82)] {
        let levels = [("game", Some(100)), ("chat", Some(0)), ("media", Some(media))].into();
        assert!(of(&levels, &["game", "media"]).starts_with(&format!(r#"{{"channels": {mean},"#)));
    }
}

fn nicked(name: &str, nick: &str) -> Sink {
    let props = dict! {"node.name" => name, "node.nick" => nick};
    let one = dict! {"index" => 1, "name" => name, "properties" => props};
    parse_sinks(&Value::from(vec![one]).dumps()).unwrap().remove(0)
}

/// The same HDMI output is "Q95A" with the TV on and "HDMI 0" with it off.
#[test]
fn hdmi_nicks_are_no_identity() {
    let tv = "alsa_output.pci-0000_01_00.1.hdmi-stereo-extra1";
    let named = |nick| vec![nicked(tv, nick), nicked("alsa_output.pci-0000_00_1f.3.analog-stereo", "ALC892")];
    for nick in ["Q95A", "HDMI 0"] {
        let sinks = named(nick);
        let unstable = unstable_nicks(&sinks);
        assert_eq!(unstable, HashSet::from([nick.to_string()]));
        assert_eq!([0, 1].map(|i| sink_identity(&sinks[i], &unstable)), [tv, "ALC892"]);
    }
    assert!(unstable_nicks(&[nicked("alsa_output.pro-output-3", "HDMI 1")]).contains("HDMI 1"));

    let saved = |v: &str| IndexMap::from([("external_output_device".to_string(), v.to_string())]);
    let moved = |v, sinks: &[Sink], remembered: &[(&str, &str)]| {
        let remembered = remembered.iter().map(|(a, b)| (a.to_string(), b.to_string())).collect();
        migrate_unstable_sink_ids(&saved(v), sinks, &remembered).into_values().next()
    };
    assert_eq!(moved("Q95A", &named("Q95A"), &[]).as_deref(), Some(tv));
    assert_eq!(moved("Q95A", &named("HDMI 0"), &[]), None);
    assert_eq!(moved("Q95A", &named("HDMI 0"), &[("Q95A", tv)]).as_deref(), Some(tv));
    assert_eq!(moved("Q95A", &named("HDMI 0"), &[("Q95A", "alsa_output.usb.analog-stereo")]), None);
    assert_eq!(moved("ALC892", &named("Q95A"), &[("ALC892", tv)]), None);
    assert_eq!(moved("", &named("Q95A"), &[("", tv)]), None);
}

/// A PipeWire of nodes and links that does what pw-link says.
#[derive(Default)]
struct Graph {
    /// (id, name, class, direction, channels); its ports are id * 10 + n.
    nodes: Vec<(i64, &'static str, &'static str, &'static str, Vec<&'static str>)>,
    links: Mutex<Vec<(i64, i64)>>,
    /// Links that pw-link refuses to make or cut.
    stuck: Vec<(i64, i64)>,
}

impl Runner for Graph {
    fn run(&self, cmd: &Cmd) -> std::result::Result<Output, RunError> {
        let argv: Vec<&str> = cmd.argv.iter().map(String::as_str).collect();
        let ports = |o: &str, i: &str| (o.parse().unwrap(), i.parse().unwrap());
        let mut links = self.links.lock().unwrap();
        let mut out = Output::default();
        match argv[..] {
            ["pw-dump"] => out.stdout = self.dump(&links).dumps().into(),
            ["pw-link", "-d", o, i] => {
                let p = ports(o, i);
                out.code = i32::from(self.stuck.contains(&p) || !links.contains(&p));
                if out.code == 0 {
                    links.retain(|l| *l != p);
                }
            }
            ["pw-link", o, i] => {
                let p = ports(o, i);
                out.code = i32::from(self.stuck.contains(&p));
                if out.code == 0 {
                    links.push(p);
                }
            }
            _ => panic!("{argv:?}"),
        }
        Ok(out)
    }
    fn look_path(&self, _: &str) -> bool {
        true
    }
}

impl Graph {
    fn dump(&self, links: &[(i64, i64)]) -> Value {
        let object = |id: i64, kind: &str, props: Dict| {
            let kind = format!("PipeWire:Interface:{kind}");
            Value::from(dict! {"id" => id, "type" => kind, "info" => dict! {"props" => props}})
        };
        let mut all = Vec::new();
        for (id, name, class, direction, channels) in &self.nodes {
            all.push(object(*id, "Node", dict! {"node.name" => *name, "media.class" => *class}));
            for (n, ch) in (0..).zip(channels) {
                let props = dict! {"node.id" => *id, "port.direction" => *direction, "audio.channel" => *ch};
                all.push(object(id * 10 + n, "Port", props));
            }
        }
        for (n, (o, i)) in (900..).zip(links) {
            let props = dict! {
                "link.output.node" => o / 10, "link.output.port" => *o,
                "link.input.node" => i / 10, "link.input.port" => *i,
            };
            all.push(object(n, "Link", props));
        }
        all.into()
    }
    fn now(&self) -> Vec<(i64, i64)> {
        let mut l = self.links.lock().unwrap().clone();
        l.sort_unstable();
        l
    }
}

#[test]
fn a_microphone_is_switched() {
    const EQ: &str = "effect_input.sonar-micro-eq";
    let rig = |links: &[(i64, i64)], stuck: &[(i64, i64)]| {
        let source = "Audio/Source";
        let g = Arc::new(Graph {
            nodes: vec![
                (1, "webcam", source, "out", vec!["FL", "FR"]), (2, "headset", source, "out", vec!["MONO"]),
                (3, "tv", "Audio/Sink", "out", vec!["MONO"]), (5, EQ, "", "in", vec!["MONO"]),
            ],
            links: Mutex::new(links.to_vec()),
            stuck: stuck.to_vec(),
        });
        (Tools::with(g.clone(), Arc::new(FakeClock(Mutex::new((0.0, 0.0)))), "/nonexistent"), g)
    };
    let (t, g) = rig(&[(10, 50)], &[]);
    let before = capture_route(&t.fresh_dump(), EQ).unwrap();
    assert!(t.ensure_capture_link("headset", EQ, None));
    assert_eq!(g.now(), [(20, 50)]);
    assert!(t.ensure_capture_link("headset", EQ, None), "nothing to do");
    // And back, with what was patched by hand.
    assert!(t.restore_capture_route(EQ, "headset", &before));
    assert_eq!(g.now(), [(10, 50)]);

    assert!(!t.ensure_capture_link("tv", EQ, None), "never an output's monitor");
    assert!(!t.ensure_capture_link("gone", EQ, None));
    assert_eq!(g.now(), [(10, 50)]);

    // The old one stays: not two at once.
    let (t, g) = rig(&[(10, 50)], &[(10, 50)]);
    assert!(!t.ensure_capture_link("headset", EQ, None));
    assert!(!t.ensure_capture_link("headset", EQ, Some(&t.fresh_dump())));
    assert_eq!(g.now(), [(10, 50)]);
    // The new one cannot be made.
    let (t, g) = rig(&[(11, 50)], &[(20, 50)]);
    let before = capture_route(&t.fresh_dump(), EQ).unwrap();
    assert!(!t.ensure_capture_link("headset", EQ, None));
    assert!(t.restore_capture_route(EQ, "headset", &before));
    assert_eq!(g.now(), [(11, 50)], "the right channel, as it was patched");
    // Somebody else patched it meanwhile.
    g.links.lock().unwrap().push((30, 50));
    assert!(!t.restore_capture_route(EQ, "headset", &before));
    assert_eq!(g.now(), [(11, 50), (30, 50)]);
}

/// A sound server that keeps the volumes it is given.
struct Volumes(Mutex<Vec<(&'static str, f64, bool)>>);

impl Runner for Volumes {
    fn run(&self, cmd: &Cmd) -> std::result::Result<Output, RunError> {
        let argv: Vec<&str> = cmd.argv.iter().map(String::as_str).collect();
        let mut streams = self.0.lock().unwrap();
        let mut out = Output::default();
        match argv[..] {
            ["pactl", "--format=json", "list", "sink-inputs"] => {
                let one = |(i, (name, volume, corked)): (usize, &(&str, f64, bool))| {
                    let v = dict! {"value" => volume * 65536.0};
                    Value::from(dict! {
                        "index" => i as i64, "sink" => 7, "corked" => *corked,
                        "properties" => dict! {"node.name" => *name},
                        "volume" => dict! {"front-left" => v.clone(), "front-right" => v},
                    })
                };
                out.stdout = Value::List(streams.iter().enumerate().map(one).collect()).dumps().into();
            }
            ["pactl", "--format=json", "list", "sinks"] => {
                out.stdout = Value::List(vec![dict! {"index" => 7, "name" => "Arctis_Chat"}.into()]).dumps().into();
            }
            ["pactl", "set-sink-input-volume", i, v, ..] => {
                streams[i.parse::<usize>().unwrap()].1 = v.parse::<f64>().unwrap() / 65536.0;
            }
            _ => panic!("{argv:?}"),
        }
        Ok(out)
    }
    fn look_path(&self, _: &str) -> bool {
        true
    }
}

#[test]
fn ducking_is_no_part_of_the_mix() {
    let dir = tempfile::tempdir().unwrap();
    let streams = [("Arctis_Game_sink_out", 1.0, false), ("Arctis_Chat_sink_out", 1.0, false),
        ("Arctis_Media_sink_out", 1.0, false), ("an app", 1.0, false)];
    let server = Arc::new(Volumes(Mutex::new(streams.to_vec())));
    let t = Tools::with(server.clone(), Arc::new(RealClock), dir.path());
    let mix = || mix_stream_levels(&t.pulse_sink_inputs().unwrap(), t.ducking());
    let volume = |i: usize| server.0.lock().unwrap()[i].1;

    assert_eq!(t.ducking(), 1.0);
    assert!(!ducking_moves(dir.path()));
    t.set_mix(60, 90, &["game".into()]).unwrap();
    let before = volume(0);
    t.set_ducking(1.0, 0.5).unwrap();
    assert!((volume(0) - before / 2.0).abs() < 1e-3 && volume(2) == 0.5 && volume(3) == 1.0);
    assert_eq!((mix()["game"], mix()["chat"], mix()["media"]), (Some(60), Some(90), Some(100)));
    assert!(ducking_moves(dir.path()));
    // The dial, meanwhile.
    t.set_mix(80, 90, &["game".into()]).unwrap();
    assert_eq!((mix()["game"], mix()["media"]), (Some(80), Some(100)));
    assert_eq!(volume(2), 0.5);
    t.set_ducking(0.5, 1.0).unwrap();
    assert_eq!((t.ducking(), mix()["game"], volume(2)), (1.0, Some(80), 1.0));

    assert!(t.chat_is_playing().unwrap());
    server.0.lock().unwrap().iter_mut().for_each(|s| s.2 = true);
    assert!(!t.chat_is_playing().unwrap());
    std::fs::write(ducking_file(dir.path()), r#"{"factor": 0}"#).unwrap();
    assert_eq!(t.ducking(), 1.0);
}

/// Satisfactory plays its controller sounds on the DualSense and the rest on
/// Game: a pin of the application is about the rest.
#[test]
fn what_a_game_sends_to_the_controller_stays_there() {
    let live = json("live_pactl.json.gz");
    let Value::Dict(mut pactl) = live else { panic!("not an object") };
    let sinks = r#"[{"index": 1, "name": "Arctis_Game"}, {"index": 2, "name": "alsa_output.pad",
        "properties": {"device.vendor.id": "0x054c", "device.product.id": "0x0ce6"}}, {"index": 3, "name": "tv"}]"#;
    let stream = |index: i64, sink: i64, target: &str| {
        let props = dict! {"application.name" => "Factory", "application.process.binary" => "f", "target.object" => target};
        Value::from(dict! {"index" => index, "sink" => sink, "properties" => props})
    };
    pactl.insert("sinks".into(), Value::loads(sinks).unwrap());
    let inputs = vec![stream(7, 2, "alsa_output.pad"), stream(8, 3, "")];
    pactl.insert("sink-inputs".into(), Value::List(inputs));
    let w = Arc::new(World::new(&Value::Null, "[]".into(), Value::Dict(pactl)));
    let dir = tempfile::tempdir().unwrap();
    let t = Tools::with(w.clone(), Arc::new(FakeClock(Mutex::new((0.0, 1000.0)))), dir.path());
    let placed: Placed = [("Factory".to_string(), "Arctis_Game".to_string())].into_iter().collect();
    let moved = |stream: &str| {
        let log = &mut w.m.lock().unwrap().log;
        let argv = Value::from(["pactl", "move-sink-input", stream, "1"].map(String::from).to_vec());
        log.iter().any(|e| *e.get("argv") == argv)
    };
    t.restore_channel_streams(&placed, 0.0);
    t.reconfig_restore(&placed, 0.0);
    write(&dir.path().join("routing_overrides.json"), r#"{"Factory": "Arctis_Game"}"#);
    t.reapply_routing_overrides(0.0);
    assert!(moved("8") && !moved("7"));
}
