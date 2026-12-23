use super::*;
use asm_base::{Output, RunError};
use std::sync::Mutex;

struct Fake {
    commands: Value,
    calls: Mutex<Vec<Value>>,
}

impl Runner for Fake {
    fn run(&self, cmd: &Cmd) -> Result<Output, RunError> {
        let timeout = cmd.timeout.map(|t| t.as_secs_f64() as i64);
        self.calls.lock().unwrap().push(dict! {"argv" => cmd.argv.clone(), "timeout" => timeout}.into());
        let r = self.commands.get(&cmd.argv.join(" "));
        let text = |k| r.get(k).as_str().unwrap_or_default().as_bytes().to_vec();
        match r.get("exc").as_str() {
            _ if r.is_null() => Err(RunError::NotFound(cmd.argv[0].clone())),
            // Output that is not UTF-8 used to count as a failure.
            _ if !r.get("stdout_b64").is_null() => Err(RunError::Other("not UTF-8".into())),
            Some("timeout") => Err(RunError::Timeout(cmd.argv[0].clone())),
            Some(_) => Err(RunError::Other("Permission denied".into())),
            None => {
                let code = r.get("rc").as_i64().unwrap_or(0) as i32;
                Ok(Output { code, stdout: text("stdout"), stderr: text("stderr") })
            }
        }
    }
}

struct Rig {
    dir: tempfile::TempDir,
    fake: Arc<Fake>,
    system: System,
}

impl Rig {
    fn new(case: &Value) -> Self {
        let dir = tempfile::tempdir().unwrap();
        let (home, root) = (dir.path().join("home"), dir.path().join("root"));
        std::fs::create_dir_all(&home).unwrap();
        std::fs::create_dir_all(&root).unwrap();
        let fake = Arc::new(Fake { commands: case.get("cmds").clone(), calls: Mutex::default() });
        let programs = case.get("which").clone();
        let system = System {
            home,
            root,
            runner: fake.clone(),
            which: Arc::new(move |n| {
                let mut programs = programs.as_list().unwrap_or_default().iter();
                programs.any(|p| p.as_str() == Some(n)).then(|| format!("/usr/bin/{n}"))
            }),
            session_bus: case.get("env").get("DBUS_SESSION_BUS_ADDRESS").as_str().unwrap_or_default().into(),
            version: String::new(),
        };
        let rig = Rig { dir, fake, system };
        for (path, text) in case.get("files").as_dict().into_iter().flatten() {
            let text = text.as_str().unwrap().replace("~HOME~", &rig.system.home.to_string_lossy());
            rig.put(path, text.as_bytes());
        }
        rig
    }
    fn put(&self, path: &str, bytes: &[u8]) {
        let path = match path.strip_prefix("~/") {
            Some(p) => self.system.home.join(p),
            None => self.system.root.join(&path[1..]),
        };
        std::fs::create_dir_all(path.parent().unwrap()).unwrap();
        std::fs::write(path, bytes).unwrap();
    }
    fn report(&self) -> String {
        let mut out = Vec::new();
        self.system.report(&mut out).unwrap();
        let dir = self.dir.path().to_string_lossy();
        let text = String::from_utf8(out).unwrap();
        text.replace(&format!("{dir}/root"), "").replace(&format!("{dir}/home"), "~HOME~")
    }
}

#[test]
fn replays_the_recorded_systems() {
    let path = concat!(env!("CARGO_MANIFEST_DIR"), "/../../../go/internal/diagdinit/testdata/parity.json");
    let cases = Value::loads(&std::fs::read_to_string(path).unwrap()).unwrap();
    let mut compared = 0;
    for case in cases.as_list().unwrap() {
        let name = case.get("name").as_str().unwrap();
        if name == "crash_bad_utf8" {
            // Reported on instead: see the test below.
            continue;
        }
        let mut rig = Rig::new(case.get("case"));
        let want = case.get("stdout").as_str().unwrap();
        // The version used to be read from the source tree as well.
        let (_, summary) = want.split_once("  JSON summary\n").unwrap();
        let summary = &summary[summary.find('{').unwrap()..summary.rfind('}').unwrap() + 1];
        let summary = Value::loads(summary).unwrap();
        rig.system.version = summary.get("asm_version").as_str().unwrap_or_default().into();
        assert_eq!(rig.report(), want, "{name}");
        let calls = Value::from(rig.fake.calls.lock().unwrap().clone()).dumps();
        assert_eq!(calls, case.get("calls").dumps().replace(".0}", "}"), "{name}");
        compared += 1;
    }
    assert_eq!(compared, 6);
}

/// Any process may have odd bytes in its command line; the report used to
/// end there with a traceback.
#[test]
fn bytes_that_are_not_utf8() {
    let rig = Rig::new(&Value::Null);
    rig.put("/proc/1/comm", b"din\xffit\n");
    rig.put("/proc/20/cmdline", b"player\0caf\xe9.mp3\0");
    rig.put("/proc/30/cmdline", b"/usr/bin/pipewire\0-c\0filter-chain.conf\0");
    rig.put("/etc/udev/rules.d/91-steelseries-arctis.rules", b"# \xe9\nATTRS{idVendor}==\"1038\"\n");
    let report = rig.report();
    assert!(report.contains("found: din\u{fffd}it\n"), "{report}");
    assert!(report.contains("\"filter_chain_running\": true"), "{report}");
    assert!(report.contains("[ok]  SteelSeries vendor ID 0x1038 found in rules"), "{report}");
}

#[test]
fn the_real_system_is_read_by_absolute_paths() {
    assert_eq!(System::real().at("/proc/1/comm"), Path::new("/proc/1/comm"));
}
