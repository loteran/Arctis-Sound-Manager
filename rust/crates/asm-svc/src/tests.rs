use super::*;
use asm_base::Value;
use std::sync::Mutex;

/// Records what is run and answers with the given responses, the last one
/// for ever.
struct Fake {
    events: Mutex<Vec<Value>>,
    responses: Mutex<Vec<Value>>,
}

impl Fake {
    fn event(&self, pairs: asm_base::Dict) {
        self.events.lock().unwrap().push(pairs.into());
    }
}

impl Runner for Fake {
    fn run(&self, cmd: &Cmd) -> Result<Output, RunError> {
        self.event(asm_base::dict! {
            "ev" => "run", "argv" => cmd.argv.clone(), "timeout" => cmd.timeout.map(|t| t.as_secs_f64()),
        });
        let mut rs = self.responses.lock().unwrap();
        let r = if rs.len() > 1 { rs.remove(0) } else { rs[0].clone() };
        let text = |k| r.get(k).as_str().unwrap_or_default().as_bytes().to_vec();
        match r.get("exc").as_str() {
            Some("notfound") => Err(RunError::NotFound(cmd.argv[0].clone())),
            Some("timeout") => Err(RunError::Timeout(cmd.argv[0].clone())),
            Some(_) => Err(RunError::Other("boom".into())),
            None => Ok(Output {
                code: r.get("rc").as_i64().unwrap_or(0) as i32,
                stdout: text("stdout"),
                stderr: text("stderr"),
            }),
        }
    }
}

struct FakeClock(Mutex<f64>);
impl FakeClock {
    fn advance(&self, s: f64) {
        *self.0.lock().unwrap() += s;
    }
}
impl Clock for FakeClock {
    fn monotonic(&self) -> f64 {
        self.wall()
    }
    fn sleep(&self, s: f64) {
        assert_eq!(s, coalesce::WINDOW);
        self.advance(s);
    }
    fn wall(&self) -> f64 {
        *self.0.lock().unwrap()
    }
}

fn strs(v: &Value) -> Vec<&str> {
    v.as_list().unwrap_or(&[]).iter().filter_map(Value::as_str).collect()
}

/// Numbers as floats, and without what the Rust does not record.
fn norm(events: &[Value]) -> Vec<Value> {
    let mut out = events.to_vec();
    for d in out.iter_mut().filter_map(Value::as_dict_mut) {
        d.shift_remove("capture");
        if let Some(t) = d.get_mut("timeout") {
            *t = t.as_f64().into();
        }
    }
    out
}

#[test]
fn parity() {
    let path = concat!(env!("CARGO_MANIFEST_DIR"), "/../../../go/internal/svc/testdata/parity.json");
    let cases = Value::loads(&std::fs::read_to_string(path).unwrap()).unwrap();
    let dinit = tempfile::tempdir().unwrap();
    std::fs::create_dir_all(dinit.path().join("boot.d")).unwrap();
    std::fs::write(dinit.path().join("boot.d/arctis-manager"), "").unwrap();
    let mut n = 0;
    for c in cases.as_list().unwrap() {
        let op = c.get("op");
        let fake = Arc::new(Fake {
            events: Mutex::default(),
            responses: Mutex::new(c.get("responses").as_list().unwrap().to_vec()),
        });
        let which: Vec<String> = strs(c.get("which")).iter().map(|s| s.to_string()).collect();
        let init = match c.get("init").as_str().unwrap() {
            "systemd" => Init::Systemd,
            "dinit" => Init::Dinit,
            _ => Init::Unknown,
        };
        let hook = |name: &'static str| -> Option<Hook> {
            let fake = fake.clone();
            Some(Box::new(move || {
                fake.event(asm_base::dict! {"ev" => name});
                Ok(())
            }))
        };
        let mut ctl = Controller::with(
            fake.clone(),
            Arc::new(FakeClock(Mutex::new(0.0))),
            Arc::new(move |n| which.iter().any(|w| w == n).then(|| format!("/usr/bin/{n}"))),
        )
        .with_init(init)
        .with_dinit_dirs(vec![dinit.path().into()]);
        ctl.begin_reconfig = hook("begin");
        ctl.quiesce_filter_chain = hook("quiesce");

        let services = strs(op.get("services"));
        let service = op.get("service").as_str().unwrap_or_default();
        let kw = op.get("kw");
        let opts = Opts { timeout: kw.get("timeout").as_f64(), force: kw.get("force").truthy() };
        let got: Value = match op.get("op").as_str().unwrap() {
            "restart" => ctl
                .restart_if(opts, &services, || {
                    fake.event(asm_base::dict! {"ev" => "coalesce"});
                    *op.get("coalesce") != Value::Bool(false)
                })
                .into(),
            "start" => ctl.start(opts, &services).into(),
            "stop" => ctl.stop(opts, &services).into(),
            "enable" => ctl.enable(service, op.get("now").truthy()).into(),
            "disable" => ctl.disable(service).into(),
            "is_active" => ctl.is_active(service).into(),
            "is_enabled" => ctl.is_enabled(service).into(),
            "nrestarts" => ctl.nrestarts(service).into(),
            "daemon_reload" => ctl.daemon_reload().into(),
            "run_raw" if op.get("timeout").is_null() => continue, // always limited here
            "run_raw" => ctl
                .run_raw(&strs(op.get("argv")))
                .map(|o| asm_base::dict! {"rc" => o.code, "stdout" => o.out(), "stderr" => o.err()})
                .into(),
            "restart_detached" => continue, // nothing uses it
            other => panic!("{other}"),
        };
        let mut want = norm(c.get("events").as_list().unwrap());
        // The real lookup answers here, see dinit_enabled().
        want.retain(|e| e.get("ev").as_str() != Some("dinit_enabled"));
        assert_eq!(norm(&fake.events.lock().unwrap()), want, "{}", c.dumps());
        assert_eq!(&got, c.get("result"), "{}", c.dumps());
        n += 1;
    }
    assert!(n > 4000, "{n}");
}

fn standalone(dir: &Path, now: f64) -> (Controller, Arc<Fake>, Arc<FakeClock>) {
    let fake = Arc::new(Fake {
        events: Mutex::default(),
        responses: Mutex::new(vec![asm_base::dict! {"rc" => 0}.into()]),
    });
    let clock = Arc::new(FakeClock(Mutex::new(now)));
    let which: Which = Arc::new(|n| Some(format!("/usr/bin/{n}")));
    let c = Controller::with(fake.clone(), clock.clone(), which)
        .with_init(Init::Systemd)
        .with_runtime_dir(dir);
    (c, fake, clock)
}

#[test]
fn coalescing() {
    let dir = tempfile::tempdir().unwrap();
    let clock = FakeClock(Mutex::new(1_700_000_000.5));
    let due = || coalesce::should_restart(dir.path(), &clock);
    let stamp = dir.path().join(coalesce::STAMP);
    assert!(due());
    assert_eq!(std::fs::read_to_string(&stamp).unwrap(), "1700000000.8");
    clock.advance(1.0);
    assert!(!due(), "within the interval");
    clock.advance(2.0);
    assert!(due());
    std::fs::write(&stamp, "x").unwrap();
    assert!(due(), "a garbage stamp absorbs nothing");
    std::fs::write(&stamp, format!(" {}\n", clock.wall())).unwrap();
    assert!(!due());
    // The Go absorbed every restart until the clock had caught up.
    std::fs::write(&stamp, pyfmt::float(clock.wall() + 3600.0)).unwrap();
    assert!(due(), "the clock was set back");
    clock.advance(10.0);
    let held = std::fs::File::open(dir.path().join(coalesce::LOCK)).unwrap();
    held.lock().unwrap();
    assert!(!due(), "another process holds the lock");
}

#[test]
fn a_burst_restarts_once() {
    let dir = tempfile::tempdir().unwrap();
    let (c, fake, _) = standalone(dir.path(), 100.0);
    for _ in 0..5 {
        assert!(c.restart(Opts::default(), &["filter-chain"]));
    }
    assert_eq!(fake.events.lock().unwrap().len(), 1);
    assert!(c.restart(Opts::default().force(), &["filter-chain"]));
    assert_eq!(fake.events.lock().unwrap().len(), 2);
}

#[test]
fn names() {
    assert_eq!(resolve("filter-chain", Init::Dinit), Some("pipewire-filter-chain"));
    assert_eq!(resolve("arctis-gui", Init::Dinit), None);
    assert_eq!(resolve("arctis-gui", Init::Systemd), Some("app-ArctisManager"));
    assert_eq!(resolve("some-other", Init::Dinit), Some("some-other"));
}

#[test]
fn dinit_enabled() {
    let d = tempfile::tempdir().unwrap();
    let dirs = [d.path().join("missing"), d.path().to_path_buf()];
    assert!(!dinit_service_enabled(&dirs, "a"));
    std::fs::create_dir(d.path().join("x.waits-for.d")).unwrap();
    std::fs::write(d.path().join("x.waits-for.d/a"), "").unwrap();
    assert!(dinit_service_enabled(&dirs, "a"));
    assert!(!dinit_service_enabled(&dirs, "b"));
}

#[test]
fn a_queued_stop_does_not_wait() {
    let dir = tempfile::tempdir().unwrap();
    let services = ["arctis-manager", "filter-chain"];
    let argvs = |init| {
        let (c, fake, _) = standalone(dir.path(), 100.0);
        assert!(c.with_init(init).stop_no_block(Opts::timeout(3.0), &services));
        let events = fake.events.lock().unwrap();
        events.iter().map(|e| strs(e.get("argv")).join(" ")).collect::<Vec<_>>()
    };
    assert_eq!(
        argvs(Init::Systemd),
        ["/usr/bin/systemctl --user stop --no-block arctis-manager filter-chain"]
    );
    assert_eq!(
        argvs(Init::Dinit),
        [
            "/usr/bin/dinitctl stop --no-wait arctis-manager",
            "/usr/bin/dinitctl stop --no-wait pipewire-filter-chain"
        ]
    );
}
