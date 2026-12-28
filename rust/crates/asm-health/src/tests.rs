use super::*;
use asm_base::{Cmd, Output, RunError, Runner};
use std::collections::{HashMap, VecDeque};

#[derive(Default)]
struct FakeClock(Mutex<(f64, f64)>);

impl Clock for FakeClock {
    fn monotonic(&self) -> f64 {
        self.0.lock().unwrap().0
    }
    fn sleep(&self, _: f64) {}
    fn wall(&self) -> f64 {
        self.0.lock().unwrap().1
    }
}

/// An AudioHealth whose restarts take their results from a queue (true when
/// it is empty) and are recorded.
struct Rig {
    clock: Arc<FakeClock>,
    results: Arc<Mutex<VecDeque<bool>>>,
    events: Arc<Mutex<Vec<String>>>,
    health: AudioHealth,
}

impl Rig {
    fn new() -> Self {
        let clock = Arc::new(FakeClock::default());
        let (results, events) = (Arc::new(Mutex::new(VecDeque::new())), Arc::new(Mutex::new(Vec::new())));
        let (r, e) = (results.clone(), events.clone());
        let restart = move |what: Step| {
            e.lock().unwrap().push(format!("restart {}", what.as_str()));
            r.lock().unwrap().pop_front().unwrap_or(true)
        };
        let health = AudioHealth::new(clock.clone(), Box::new(restart));
        Rig { clock, results, events, health }
    }
    fn at(&self, mono: f64, wall: f64) {
        *self.clock.0.lock().unwrap() = (mono, wall);
    }
    fn queue(&self, results: &Value) {
        // "raise" is a restart that failed with an error.
        let results = results.as_list().unwrap_or_default().iter().map(|r| r.as_bool() == Some(true));
        *self.results.lock().unwrap() = results.collect();
    }
}

fn parity() -> Value {
    let path = concat!(env!("CARGO_MANIFEST_DIR"), "/../../../go/internal/health/testdata/parity.json");
    Value::loads(&std::fs::read_to_string(path).unwrap()).unwrap()
}

fn list(v: &Value) -> &[Value] {
    v.as_list().unwrap()
}

fn step(v: &Value) -> Step {
    match v.as_str().unwrap() {
        "filter-chain" => Step::FilterChain,
        "wireplumber" => Step::Wireplumber,
        other => panic!("unknown step {other}"),
    }
}

#[test]
fn repairs() {
    for (i, seq) in list(parity().get("audio_health")).iter().enumerate() {
        let rig = Rig::new();
        let h = &rig.health;
        for (j, op) in list(seq).iter().enumerate() {
            rig.at(op.get("mono").as_f64().unwrap(), op.get("wall").as_f64().unwrap());
            rig.queue(op.get("restart"));
            let flag = |k| op.get(k).truthy();
            let ret: Value = match op.get("kind").as_str().unwrap() {
                "dump" => {
                    let due = h.record_pw_dump(flag("ok"), flag("auto"));
                    if let Some(due) = due.filter(|_| flag("run")) {
                        h.run_step(due, true);
                    }
                    due.map(Step::as_str).into()
                }
                "pulse" => {
                    h.record_pulse_timeouts(op.get("total").as_i64().unwrap() as u64);
                    Value::Null
                }
                "step" => h.run_step(step(op.get("what")), flag("auto")).into(),
                "repair" => h.repair_now().into(),
                other => panic!("unknown op {other}"),
            };
            let report = Value::loads(&h.json(&Snapshot::default())).unwrap();
            let what = format!("sequence {i}, op {j}: {}", op.dumps());
            assert_eq!(ret.dumps(), op.get("ret").dumps(), "{what}");
            assert_eq!(report.get("pipewire").as_str(), op.get("state").as_str(), "{what}");
            assert_eq!(report.get("consecutive_failures").as_i64(), op.get("failures").as_i64(), "{what}");
            assert_eq!(report.get("last_repair").dumps(), op.get("last_repair").dumps(), "{what}");
        }
    }
}

#[test]
fn report() {
    for case in list(parity().get("health_json")) {
        let rig = Rig::new();
        rig.at(0.0, case.get("wall").as_f64().unwrap());
        for _ in 0..case.get("failures").as_i64().unwrap() {
            rig.health.record_pw_dump(false, true);
        }
        let repair = case.get("repair");
        if !repair.is_null() {
            rig.health.run_step(step(repair.get("what")), repair.get("auto").truthy());
        }
        rig.health.lock().filter_chain = match case.get("fc").as_str() {
            Some("ok") => Some(true),
            Some("down") => Some(false),
            _ => None,
        };
        let findings = case.get("findings").as_list().unwrap_or_default().iter();
        let findings: Vec<_> = findings.map(|f| f.as_str().unwrap().to_string()).collect();
        let online = case.get("online").as_bool() == Some(true);
        let snapshot = Snapshot {
            headset_online: (!case.get("absent").truthy()).then_some(online),
            settings_findings: &findings,
        };
        // The recordings vary the transport by itself; here it is hidraw.
        let brief = |json: &str| {
            let mut v = Value::loads(json).unwrap();
            let transport = v.as_dict_mut().unwrap().insert("transport".into(), Value::Null);
            (v.dumps(), transport.unwrap())
        };
        let (got, transport) = brief(&rig.health.json(&snapshot));
        assert_eq!(got, brief(case.get("json").as_str().unwrap()).0);
        assert_eq!(transport.as_str(), snapshot.headset_online.map(|_| "hidraw"));
    }
}

#[test]
fn ticks() {
    for (i, case) in list(parity().get("ticks")).iter().enumerate() {
        let rig = Rig::new();
        for (j, t) in list(case.get("seq")).iter().enumerate() {
            rig.at(t.get("clock").as_f64().unwrap(), 1.7e9);
            rig.queue(&vec![t.get("restart_ok").clone(); 2].into());
            rig.events.lock().unwrap().clear();
            let is_active = |service: &str| {
                rig.events.lock().unwrap().push(format!("is_active {service}"));
                t.get("active").truthy()
            };
            let timeouts = t.get("pulse").as_i64().unwrap() as u64;
            rig.health.tick(t.get("pw_ok").truthy(), timeouts, case.get("auto").truthy(), is_active);
            let want: Vec<_> = list(t.get("events"))
                .iter()
                .map(|e| {
                    let of = if e.get("ev").as_str() == Some("restart") { "what" } else { "svc" };
                    format!("{} {}", e.get("ev").as_str().unwrap(), e.get(of).as_str().unwrap())
                })
                .collect();
            assert_eq!(*rig.events.lock().unwrap(), want, "events of tick {i}.{j}");
            let report = Value::loads(&rig.health.json(&Snapshot::default())).unwrap();
            assert_eq!(report.get("filter_chain").as_str(), t.get("fc").as_str(), "tick {i}.{j}");
            assert_eq!(Some(rig.health.state()), t.get("state").as_str(), "tick {i}.{j}");
        }
    }
}

/// A repair the user asked for that ends while the tick's own is still
/// running must not make the report say that nothing is being repaired.
#[test]
fn overlapping_repairs_are_still_repairing() {
    let health = Arc::new_cyclic(|weak: &std::sync::Weak<AudioHealth>| {
        let weak = weak.clone();
        let restart = move |what| {
            if what == Step::Wireplumber {
                let h = weak.upgrade().unwrap();
                h.run_step(Step::FilterChain, false);
                assert_eq!(h.state(), "repairing");
            }
            true
        };
        AudioHealth::new(Arc::new(FakeClock::default()), Box::new(restart))
    });
    health.run_step(Step::Wireplumber, true);
    assert_eq!(health.state(), "ok");
}

#[test]
fn xruns() {
    let mut told = 0;
    for (i, case) in list(parity().get("xrun")).iter().enumerate() {
        let samples = list(case.get("iters"));
        let (turn, mut notified) = (std::cell::Cell::new(0), Vec::new());
        let wait = |seconds| {
            assert_eq!(seconds, 60.0);
            turn.set(turn.get() + 1);
            turn.get() <= samples.len()
        };
        let sample = || {
            let s = &samples[turn.get() - 1];
            // "raise": the counters could not be read.
            let counts = s.get("sample").as_dict().into_iter().flatten();
            let counts: HashMap<_, _> = counts.map(|(k, v)| (k.clone(), v.as_i64().unwrap())).collect();
            if s.get("quantum").as_i64() == Some(0) { XrunSample::Counts(counts) } else { XrunSample::Settled }
        };
        watch_xruns(wait, sample, || notified.push(turn.get() as i64 - 1));
        let want: Vec<_> = list(case.get("notified_at")).iter().filter_map(Value::as_i64).collect();
        assert_eq!(notified, want, "run {i}");
        told += want.len();
    }
    assert!(told > 0);
}

/// Glitches count while an application plays, and only in a row.
#[test]
fn silence_ends_a_streak_of_xruns() {
    let told_at = |idle: Option<i64>| {
        let turn = std::cell::Cell::new(0);
        let wait = |_| {
            turn.set(turn.get() + 1);
            turn.get() <= 6
        };
        let sample = || match turn.get() {
            n if Some(n) == idle => XrunSample::Idle,
            n => XrunSample::Counts([("sonar-game".to_string(), n * 10)].into()),
        };
        let mut told = None;
        watch_xruns(wait, sample, || told = Some(turn.get()));
        told
    };
    assert_eq!(told_at(None), Some(4));
    assert_eq!(told_at(Some(3)), None);
}

#[test]
fn notification() {
    struct Record(Mutex<Vec<Cmd>>);
    impl Runner for Record {
        fn run(&self, cmd: &Cmd) -> Result<Output, RunError> {
            self.0.lock().unwrap().push(cmd.clone());
            Err(RunError::NotFound("notify-send".into()))
        }
    }
    let record = Record(Mutex::default());
    notify_xruns(&record);
    let want = parity();
    let want = want.get("notify");
    let cmds = record.0.lock().unwrap();
    let argv: Vec<_> = list(want.get("argv")).iter().filter_map(Value::as_str).collect();
    assert_eq!(cmds.len(), 1);
    assert_eq!(cmds[0].argv, argv);
    assert_eq!(cmds[0].timeout.map(|t| t.as_secs_f64()), want.get("timeout").as_f64());
}

#[test]
fn iso_times() {
    for (ts, text) in [
        (1.7e9, "2023-11-14T22:13:20+00:00"),
        (1700000000.5, "2023-11-14T22:13:20.500000+00:00"),
        (1709164800.0, "2024-02-29T00:00:00+00:00"),
        (0.0, "1970-01-01T00:00:00+00:00"),
        (-0.5, "1969-12-31T23:59:59.500000+00:00"),
        (1735689599.9999999, "2025-01-01T00:00:00+00:00"),
    ] {
        assert_eq!(iso_utc(ts), text);
        assert!((parse_iso(text).unwrap() - ts).abs() < 1e-5, "{text}");
    }
    assert_eq!(parse_iso("2023-11-15T00:13:20+02:00"), Some(1.7e9));
    assert_eq!(parse_iso("2023-11-14T22:13:20"), Some(1.7e9));
    for bad in ["", "T", "2023-11-14", "2023-13-14T22:13:20", "2023-11-14T22:13", "2023-11-14T22:13:20.x", "é-1-1T1:1:1"] {
        assert_eq!(parse_iso(bad), None, "{bad}");
    }
}
