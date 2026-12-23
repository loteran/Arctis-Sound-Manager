use super::*;
use asm_base::{Dict, Value, dict, pyfmt};
use std::collections::BTreeMap;
use std::io::Read;
use std::path::Path;

/// The system a parity case describes.
struct Fake {
    home: PathBuf,
    env: Value,
}

impl Fake {
    fn lists(&self, key: &str, name: &str) -> bool {
        self.env.get(key).as_list().unwrap_or_default().iter().any(|v| v.as_str() == Some(name))
    }
    fn text(&self, v: &Value) -> Option<String> {
        let s = v.as_str().filter(|s| !s.is_empty())?;
        Some(s.replace("@HOME@", &self.home.to_string_lossy()))
    }
}

impl Host for Fake {
    fn ladspa(&self, library: &str) -> Option<String> {
        self.text(self.env.get("ladspa").get(library))
    }
    fn deep_filter(&self) -> Option<String> {
        self.text(self.env.get("dfn"))
    }
    fn external_sink(&self, wanted: &str) -> Option<(String, u32)> {
        let hit = self.env.get("sinks").get(wanted).as_list()?;
        Some((hit[0].as_str()?.into(), hit[1].as_i64()? as u32))
    }
    fn output_node(&self, name: &str) -> Option<String> {
        if self.lists("nodes", name) {
            return Some(name.into());
        }
        self.text(self.env.get("renames").get(name))
    }
    fn hrir_wav(&self, id: &str) -> Option<PathBuf> {
        self.lists("bundle", id).then(|| self.home.join("bundle").join(format!("{id}.wav")))
    }
}

fn string(v: &Value) -> String {
    v.as_str().unwrap_or_default().into()
}

fn build_env(home: &Path, e: &Value) -> Env {
    let flag = |k| e.get(k).as_bool().unwrap();
    Env {
        physical_out_game: string(e.get("out_game")),
        physical_out_chat: string(e.get("out_chat")),
        physical_in: string(e.get("in")),
        device_name: string(e.get("name")),
        channel_label: string(e.get("label")),
        aux_enabled: flag("aux"),
        streamer_mode: flag("streamer"),
        external_output: string(e.get("ext_setting")),
        hrir_id: string(e.get("hrir_id")),
        safe_mode: flag("safe_mode"),
        host: Arc::new(Fake { home: home.into(), env: e.clone() }),
        ..Env::new(home)
    }
}

fn parity() -> Value {
    let path = concat!(env!("CARGO_MANIFEST_DIR"), "/../../../go/internal/pwconf/testdata/parity.json.gz");
    let mut raw = String::new();
    flate2::read::GzDecoder::new(std::fs::File::open(path).unwrap()).read_to_string(&mut raw).unwrap();
    Value::loads(&raw).unwrap()
}

fn list(v: &Value) -> &[Value] {
    v.as_list().unwrap()
}

fn put(home: &Path, name: &str, text: &str) {
    let path = home.join(name);
    std::fs::create_dir_all(path.parent().unwrap()).unwrap();
    std::fs::write(path, text.replace("@HOME@", &home.to_string_lossy())).unwrap();
}

fn snapshot(home: &Path) -> BTreeMap<String, String> {
    let (mut out, mut dirs) = (BTreeMap::new(), vec![home.to_path_buf()]);
    while let Some(dir) = dirs.pop() {
        for path in std::fs::read_dir(dir).unwrap().map(|e| e.unwrap().path()) {
            if path.is_dir() {
                dirs.push(path);
                continue;
            }
            let text = String::from_utf8(std::fs::read(&path).unwrap()).unwrap();
            let name = path.strip_prefix(home).unwrap().to_str().unwrap();
            out.insert(name.into(), text.replace(home.to_str().unwrap(), "@HOME@"));
        }
    }
    out
}

fn diff(got: &str, want: &str) -> String {
    let (g, w): (Vec<_>, Vec<_>) = (got.split('\n').collect(), want.split('\n').collect());
    let i = (0..).find(|&i| g.get(i) != w.get(i) || i >= g.len()).unwrap();
    let cut = |l: Option<&&str>| l.map(|l| l.chars().take(300).collect::<String>());
    format!("  line {}\n  got:  {:?}\n  want: {:?}", i + 1, cut(g.get(i)), cut(w.get(i)))
}

fn bands(v: &Value) -> Vec<EqBand> {
    let band = |b: &Value| {
        let b = list(b);
        EqBand {
            freq: pyfmt::float_of(&b[0]).unwrap(),
            gain: pyfmt::float_of(&b[1]).unwrap(),
            q: pyfmt::float_of(&b[2]).unwrap(),
            kind: string(&b[3]),
            enabled: b[4].as_bool().unwrap(),
        }
    };
    list(v).iter().map(band).collect()
}

fn gains(g: Option<Gains>) -> Value {
    match g {
        Some(g) => HESUVI_CHANNELS.iter().zip(g).map(|(c, g)| (c.to_string(), g.into())).collect::<Dict>().into(),
        None => Value::Null,
    }
}

/// Runs a case. None when what it calls has no result here.
fn run_op(e: &Env, home: &Path, op: &Value) -> Option<Value> {
    let out = op.get("out").as_str().map(|s| home.join(s));
    let num = |k| pyfmt::float_of(op.get(k)).unwrap();
    let int = |k| op.get(k).as_i64().unwrap();
    let channel = op.get("channel").as_str().unwrap_or_default();
    let macros = || list(op.get("macros")).iter().map(|m| pyfmt::float_of(m).unwrap()).collect::<Vec<_>>();
    Some(match op.get("op").as_str().unwrap() {
        "eq" => {
            let m = macros();
            let p = EqParams {
                bands: bands(op.get("bands")),
                basses_db: m[0],
                voix_db: m[1],
                aigus_db: m[2],
                boost_db: num("boost"),
                smart_volume: op.get("smart").clone(),
                target: op.get("override").as_str().map(String::from),
                output_path: out,
            };
            e.generate_sonar_eq_conf(channel, &p).unwrap().into()
        }
        "micro" => {
            let m = macros();
            let p = MicroParams {
                bands: bands(op.get("bands")),
                basses_db: m[0],
                voix_db: m[1],
                aigus_db: m[2],
                boost_db: num("boost"),
                noise_canceling: op.get("nc").clone(),
                noise_reduction: op.get("nr").clone(),
                output_path: out,
            };
            e.generate_sonar_micro_conf(&p).unwrap().into()
        }
        "bypass" => {
            // The sink's name always follows from the channel now.
            if string(op.get("sink")) != format!("effect_input.sonar-{channel}-eq") {
                return None;
            }
            let layout = eq::Layout::new(int("channels") as u32, op.get("position").as_str().unwrap());
            let target = op.get("target").as_str().unwrap();
            let owns_link = op.get("owns").as_bool().unwrap();
            e.bypass_conf(&eq::Output { channel, target, layout, owns_link }).into()
        }
        "bypass_micro" => e.bypass_micro_conf().into(),
        "hesuvi" => e
            .generate_hesuvi_conf(int("im"), int("di"), out.as_deref(), channel)
            .unwrap()
            .unwrap_or_default()
            .into(),
        "stream_mix" => e.generate_stream_mix_conf(out.as_deref()).unwrap().into(),
        "sync_stream" => e.sync_stream_mix_conf(op.get("enabled").as_bool()).into(),
        "check_fix" => {
            let (a, b) = e.check_and_fix_stale_configs();
            vec![a, b].into()
        }
        "ensure_eq" => e.ensure_sonar_eq_configs().into(),
        "regen_hesuvi" => {
            let ok = op.get("live_ok").as_bool().unwrap_or(false);
            let mut live = |_: &str, _: &str, _: &str| ok;
            let live: Option<LiveApply> =
                if op.get("live").truthy() { Some(&mut live) } else { None };
            e.regenerate_hesuvi_if_changed(live).into()
        }
        "virtual_sinks" => {
            e.generate_virtual_sinks_conf();
            return None;
        }
        "hrir" => e.ensure_hrir_materialized(&string(op.get("id"))).into(),
        "hrir_choice" => {
            e.install_hrir_choice(&string(op.get("id"))).unwrap();
            Value::Null
        }
        "query" => query(e, channel, op.get("override").as_str()),
        "parse" => parse_op(e, home, op, channel),
        "mark_fallback" => e.mark_link_permission_fallback(channel).into(),
        "save_stream" => {
            e.save_stream_mix_channel(channel, op.get("volume").as_i64(), op.get("muted").as_bool());
            Value::Null
        }
        "backup" => match e.backup_conf(&home.join(op.get("path").as_str().unwrap())) {
            Some(p) => p.to_string_lossy().into_owned().into(),
            None => "None".into(),
        },
        other => panic!("unknown op {other}"),
    })
}

fn query(e: &Env, ch: &str, wanted: Option<&str>) -> Value {
    let eq = e.load_eq_state(ch).map(|s| {
        Value::from(dict! {
            "bands" => state::bands_to_json(&s.bands), "basses_db" => s.basses_db, "voix_db" => s.voix_db,
            "aigus_db" => s.aigus_db, "boost_db" => s.boost_db, "smart_volume" => s.smart_volume,
        })
    });
    let micro = e.load_micro_state().map(|s| {
        Value::from(dict! {
            "bands" => state::bands_to_json(&s.bands), "basses_db" => s.basses_db, "voix_db" => s.voix_db,
            "aigus_db" => s.aigus_db, "boost_db" => s.boost_db, "noise_canceling" => s.noise_canceling,
            "noise_reduction" => s.noise_reduction,
        })
    });
    let (im, di) = e.load_spatial_pct(ch);
    let mix = e.load_stream_mix();
    let stream: Dict = mix
        .iter()
        .map(|(c, s)| (c.to_string(), dict! {"volume" => s.volume, "muted" => s.muted}.into()))
        .collect();
    let controls: Dict = stream_mix_controls(&mix).into_iter().map(|(k, v)| (k, v.into())).collect();
    let (name, n, position) = e.resolve_external_output(wanted);
    let ext: Vec<Value> = vec![name.unwrap_or_default().into(), i64::from(n).into(), position.into()];
    let channels: Vec<Value> = e.spatial_channels().iter().map(|c| Value::from(*c)).collect();
    dict! {
        "eq_state" => eq,
        "micro_state" => micro,
        "spatial_pct" => vec![im, di],
        "gains" => gains(Some(e.load_channel_gains(ch))),
        "enabled" => e.spatial_enabled(ch),
        "auto" => e.spatial_auto(ch),
        "mode" => e.spatial_mode(ch),
        "speaker_gains" => gains(e.speaker_mode_gains(ch)),
        "level_gains" => gains(e.passthrough_level_gains(ch)),
        "boost" => e.hesuvi_boost_db(ch),
        "dest" => e.channel_destination(ch),
        "fallback" => e.link_permission_fallback_channels(),
        "stream" => stream,
        "controls" => controls,
        "snapshot" => e.read_output_setting_snapshot(),
        "spatial_channels" => channels,
        "ext" => ext,
    }
    .into()
}

fn parse_op(e: &Env, home: &Path, op: &Value, channel: &str) -> Value {
    let path = home.join(op.get("path").as_str().unwrap());
    let text = files::read_text(&path).unwrap_or_default();
    let (im, di) = e.load_spatial_pct(channel);
    let layout = parse::written_layout(&path)
        .map(|l| Value::from(vec![Value::from(i64::from(l.channels)), l.position.into()]));
    dict! {
        "outdated" => parse::is_outdated(&text),
        "bare" => parse::has_bare_ladspa(&text),
        "spatial_drift" => parse::spatial_drift(&text, im, di),
        "gain_drift" => parse::gain_drift(&text, &e.load_channel_gains(channel)),
        "speakers_drift" => e.speakers_drift(&text, channel),
        "restore" => parse::restore_target(
            &text, op.get("eqch").as_str().unwrap(), op.get("target").as_str().unwrap()
        ),
        "written" => parse::written_target(&path).unwrap_or_default(),
        "layout" => layout,
        "pause_fixed" => parse::ensure_pause_on_idle(&path),
    }
    .into()
}

#[test]
fn replays_the_recorded_cases() {
    let data = parity();
    let mut failures = Vec::new();
    let mut compared = 0;
    for (i, case) in list(data.get("cases")).iter().enumerate() {
        let dir = tempfile::tempdir().unwrap();
        let home = dir.path();
        let before = case.get("before").as_dict().unwrap();
        for (name, text) in before {
            put(home, name, text.as_str().unwrap());
        }
        let op = case.get("op");
        let kind = op.get("op").as_str().unwrap();
        let env = build_env(home, case.get("env"));
        if let Some(ret) = run_op(&env, home, op) {
            compared += 1;
            let got = ret.dumps_indent2().replace(home.to_str().unwrap(), "@HOME@");
            let want = case.get("ret").as_str().unwrap();
            if got != want {
                failures.push(format!("case {i} ({kind}): result\n{}", diff(&got, want)));
            }
        }
        let mut want: BTreeMap<String, String> = before.iter().map(|(k, v)| (k.clone(), string(v))).collect();
        for name in list(case.get("removed")) {
            want.remove(name.as_str().unwrap());
        }
        want.extend(case.get("after").as_dict().unwrap().iter().map(|(k, v)| (k.clone(), string(v))));
        let got = snapshot(home);
        for name in want.keys().chain(got.keys().filter(|k| !want.contains_key(*k))) {
            match (got.get(name), want.get(name)) {
                (Some(g), Some(w)) if g == w => {}
                (Some(g), Some(w)) => failures.push(format!("case {i} ({kind}): {name}\n{}", diff(g, w))),
                (g, _) => {
                    let what = if g.is_some() { "unexpected" } else { "missing" };
                    failures.push(format!("case {i} ({kind}): {name} {what}"));
                }
            }
        }
    }
    let shown = failures.len().min(20);
    assert!(failures.is_empty(), "{} failures\n{}", failures.len(), failures[..shown].join("\n"));
    assert!(compared > 850, "only {compared} results compared");
}

#[test]
fn number_formats() {
    let data = parity();
    for row in list(data.get("fmt")) {
        let row = list(row);
        let x = row[0].as_f64().unwrap();
        let r = |n| pyfmt::float(text::round(x, n));
        let signed = if x.is_finite() { format!("{x:+.1}") } else { string(&row[4]) };
        let got = [
            pyfmt::float(x), text::fixed(x, 1), text::fixed(x, 2), signed, text::fixed(x, 6), r(1), r(2), r(4),
        ];
        let want: Vec<_> = row[1..].iter().map(string).collect();
        assert_eq!(got.to_vec(), want, "{x}");
    }
    for row in list(data.get("pow")) {
        let [g, c, want] = [0, 1, 2].map(|i| pyfmt::float_of(&list(row)[i]).unwrap());
        assert_eq!(text::round(c * 10f64.powf(g / 20.0), 4), want, "{c} at {g} dB");
    }
    for row in list(data.get("cube")) {
        let state = StreamChannelState { volume: list(row)[0].as_i64().unwrap(), muted: false };
        assert_eq!(text::fixed(stream_gain(state), 6), string(&list(row)[1]));
    }
}

#[test]
fn absent_output_is_news_once() {
    let env = Env::new("/nonexistent");
    let steps = [
        ("game", "usb", true), ("game", "usb", false), ("chat", "usb", true),
        ("game", "hdmi", true), ("game", "", true), ("game", "hdmi", true),
    ];
    for (channel, saved, news) in steps {
        assert_eq!(env.clone().note_absent(channel, saved), news, "{channel}={saved:?}");
    }
}

/// A Sonar set-up in `home` whose files are all current.
fn sonar_home(home: &Path) -> Env {
    struct Bundle(PathBuf);
    impl Host for Bundle {
        fn hrir_wav(&self, id: &str) -> Option<PathBuf> {
            (id == DEFAULT_HRIR_ID).then(|| self.0.clone())
        }
        fn output_node(&self, name: &str) -> Option<String> {
            Some(name.into())
        }
    }
    put(home, "atmos.wav", "a WAV");
    put(home, ".config/arctis_manager/.eq_mode", "sonar");
    let env = Env {
        physical_out_game: "headset".into(),
        physical_in: "mic".into(),
        host: Arc::new(Bundle(home.join("atmos.wav"))),
        ..Env::new(home)
    };
    assert_eq!(env.check_and_fix_stale_configs(), (true, false));
    assert_eq!(env.check_and_fix_stale_configs(), (false, false));
    env
}

/// The surround file is written for the channel's own output, and was then
/// called outdated for not naming the headset: a restart at every check.
#[test]
fn a_channel_with_its_own_output_is_not_stale() {
    let dir = tempfile::tempdir().unwrap();
    let env = sonar_home(dir.path());
    put(dir.path(), ".config/arctis_manager/channel_output_devices.json", r#"{"media": "earbuds"}"#);
    assert_eq!(env.check_and_fix_stale_configs(), (true, false));
    let text = std::fs::read_to_string(env.hesuvi_conf_path("media")).unwrap();
    assert!(text.contains("\"earbuds\""));
    assert_eq!(env.check_and_fix_stale_configs(), (false, false));
}

/// What could not be written changes nothing, so nothing is to be restarted.
#[test]
fn failed_writes_are_not_changes() {
    let dir = tempfile::tempdir().unwrap();
    let home = dir.path();
    let env = sonar_home(home);
    // A file where the directory should be makes every write fail.
    std::fs::remove_dir_all(env.conf_dir()).unwrap();
    std::fs::write(env.conf_dir(), "").unwrap();
    assert_eq!(env.check_and_fix_stale_configs(), (false, false));
    assert!(!env.sync_stream_mix_conf(Some(true)));
    assert!(!env.regenerate_hesuvi_if_changed(None));
    assert!(env.generate_sonar_eq_conf("game", &EqParams::default()).is_err());
}

/// A WAV that could not be copied whole must not be taken for one.
#[test]
fn hrir_is_replaced_whole() {
    let dir = tempfile::tempdir().unwrap();
    let env = sonar_home(dir.path());
    std::fs::remove_file(dir.path().join("atmos.wav")).unwrap();
    assert!(env.install_hrir_choice("").is_err());
    assert_eq!(std::fs::read_to_string(env.hrir_dest()).unwrap(), "a WAV");
    let left: Vec<_> = std::fs::read_dir(env.hrir_dest().parent().unwrap()).unwrap().collect();
    assert_eq!(left.len(), 1, "{left:?}");
}
