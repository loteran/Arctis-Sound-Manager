use super::*;
use asm_base::{Dict, Output, dict};
use std::collections::BTreeMap;
use std::sync::Mutex;

/// The commands of a recorded case. Its paths have the temporary directory
/// taken out.
struct Fake {
    base: PathBuf,
    which: Vec<String>,
    rules: Value,
    calls: Mutex<Vec<Value>>,
    sleeps: Mutex<Vec<Value>>,
}

const OWN_CLI: &str = "/opt/asm/asm-cli";

fn riff(length: usize) -> String {
    format!("RIFF{}", "x".repeat(length))
}

fn expand(text: &str) -> String {
    text.replace("@RIFF_BIG@", &riff(10001))
        .replace("@RIFF_SMALL@", &riff(100))
        .replace("@UNIT@", systemd::FILTER_CHAIN_SERVICE)
}

impl Fake {
    fn norm(&self, text: &str) -> String {
        let base = self.base.to_string_lossy();
        text.replace(&format!("{base}/root"), "").replace(&format!("{base}/home"), "~HOME~")
    }

    fn answer(&self, argv: &[String], capture: bool, timeout: Option<f64>) -> std::result::Result<Output, RunError> {
        let line: Vec<_> = argv.iter().map(|a| self.norm(a)).collect();
        self.calls.lock().unwrap().push(
            dict! {"argv" => line.clone(), "capture" => capture, "timeout" => timeout.map(|t| t as i64)}.into(),
        );
        let program = &argv[0];
        let name = program.rsplit('/').next().unwrap();
        if program != OWN_CLI && !self.which.iter().any(|w| w == name) {
            return Err(RunError::NotFound(program.clone()));
        }
        let line = line.join(" ");
        let rules = self.rules.as_list().unwrap_or_default();
        let none = Value::Null;
        let rule = rules.iter().find(|r| line.starts_with(r.get("match").as_str().unwrap())).unwrap_or(&none);
        match rule.get("exc").as_str().filter(|e| !e.is_empty()) {
            Some("notfound") => return Err(RunError::NotFound(program.clone())),
            Some("timeout") => return Err(RunError::Timeout(program.clone())),
            Some(_) => return Err(RunError::Other("Permission denied".into())),
            None => {}
        }
        if let Some(text) = rule.get("write").as_str() {
            let i = argv.iter().position(|a| a == "-o" || a == "-O").unwrap();
            std::fs::write(&argv[i + 1], expand(text)).unwrap();
        }
        let text = |k| rule.get(k).as_str().unwrap_or_default().as_bytes().to_vec();
        let code = rule.get("rc").as_i64().unwrap_or(0) as i32;
        Ok(Output { code, stdout: text("stdout"), stderr: text("stderr") })
    }
}

struct Handle(Arc<Fake>);

impl Runner for Handle {
    fn run(&self, cmd: &Cmd) -> std::result::Result<Output, RunError> {
        self.0.answer(&cmd.argv, true, cmd.timeout.map(|t| t.as_secs_f64()))
    }
}

impl Clock for Handle {
    fn monotonic(&self) -> f64 {
        0.0
    }
    fn sleep(&self, seconds: f64) {
        self.0.sleeps.lock().unwrap().push(seconds.into());
    }
    fn wall(&self) -> f64 {
        0.0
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
        let base = dir.path().to_path_buf();
        let home = base.join("home");
        for d in ["home", "root", "pkg/devices", "pkg/hrir_assets"] {
            std::fs::create_dir_all(base.join(d)).unwrap();
        }
        let put = |path: PathBuf, text: &Value| {
            std::fs::create_dir_all(path.parent().unwrap()).unwrap();
            let text = expand(text.as_str().unwrap()).replace("~HOME~", &home.to_string_lossy());
            std::fs::write(path, text).unwrap();
        };
        let dict = |k| case.get(k).as_dict().into_iter().flatten();
        for (path, text) in dict("files") {
            put(
                match path.strip_prefix("~/") {
                    Some(p) => home.join(p),
                    None => base.join("root").join(&path[1..]),
                },
                text,
            );
        }
        for (name, text) in dict("packaged") {
            put(base.join("pkg/devices").join(name), text);
        }
        for (name, text) in dict("hrir_assets") {
            put(base.join("pkg/hrir_assets").join(name), text);
        }
        let which = case.get("which").as_list().unwrap_or_default().iter();
        let which: Vec<String> = which.map(|w| w.as_str().unwrap().into()).collect();
        let fake = Arc::new(Fake {
            base: base.clone(),
            which: which.clone(),
            rules: case.get("cmds").clone(),
            calls: Mutex::default(),
            sleeps: Mutex::default(),
        });
        let front = fake.clone();
        let env = case.get("env").clone();
        let valid = case.get("udev_valid").truthy();
        let pids = case.get("expected_pids").as_list().unwrap_or_default().iter();
        let pids: BTreeSet<_> = pids.filter_map(Value::as_i64).collect();
        let system = System {
            config: home.join(".config"),
            root: base.join("root"),
            packaged_devices: base.join("pkg/devices"),
            hrir_assets: base.join("pkg/hrir_assets"),
            is_root: case.get("euid").as_i64() == Some(0),
            which: Arc::new(move |n| which.iter().any(|w| w == n).then(|| format!("/usr/bin/{n}"))),
            lookup: Arc::new(move |k| env.get(k).as_str().map(String::from)),
            init: Some(match case.get("init").as_str() {
                Some("dinit") => Init::Dinit,
                Some("unknown") => Init::Unknown,
                _ => Init::Systemd,
            }),
            runner: Arc::new(Handle(fake.clone())),
            foreground: Box::new(move |argv, timeout| {
                let argv: Vec<_> = argv.iter().map(|a| a.to_string()).collect();
                front.answer(&argv, false, timeout).map(|o| o.code)
            }),
            clock: Arc::new(Handle(fake.clone())),
            own_cli: OWN_CLI.into(),
            udev_status: Box::new(move || if valid { Status::Ok } else { Status::Missing }),
            expected_pids: Box::new(move || pids.clone()),
            home,
        };
        Rig { dir, fake, system }
    }

    fn set_up(&self) -> (String, Result) {
        let mut out = Vec::new();
        let result = self.system.set_up(&mut out);
        (self.fake.norm(&String::from_utf8(out).unwrap()), result)
    }

    fn files(&self) -> BTreeMap<String, String> {
        let (mut out, mut dirs) = (BTreeMap::new(), vec![self.dir.path().to_path_buf()]);
        while let Some(dir) = dirs.pop() {
            for path in std::fs::read_dir(dir).unwrap().map(|e| e.unwrap().path()) {
                let name = self.fake.norm(path.to_str().unwrap()).replace("~HOME~", "~");
                if path == self.dir.path().join("pkg") {
                    continue;
                }
                if path.is_dir() {
                    dirs.push(path);
                    continue;
                }
                let text = self.fake.norm(&std::fs::read_to_string(&path).unwrap());
                let text = match text {
                    t if t == riff(10001) => "@RIFF_BIG@".into(),
                    t if t == riff(100) => "@RIFF_SMALL@".into(),
                    t => t,
                };
                out.insert(name, text);
            }
        }
        out
    }
}

/// The lines in order; the recording lists directories as the disk did.
fn sorted_lines(text: &str) -> Vec<String> {
    let mut lines: Vec<_> = text
        .lines()
        .map(|l| match l.split_once(": ['").and_then(|(a, b)| Some((a, b.split_once("'] —")?))) {
            Some((a, (list, rest))) => {
                let mut names: Vec<_> = list.split("', '").collect();
                names.sort();
                format!("{a}: {names:?}{rest}")
            }
            None => l.to_string(),
        })
        .collect();
    lines.sort();
    lines
}

fn parity() -> Value {
    let path = concat!(env!("CARGO_MANIFEST_DIR"), "/../../../go/internal/setup/testdata/parity.json");
    Value::loads(&std::fs::read_to_string(path).unwrap()).unwrap()
}

#[test]
fn replays_the_recorded_systems() {
    let data = parity();
    assert_eq!(data.get("unit").as_str(), Some(systemd::FILTER_CHAIN_SERVICE));
    let mut compared = 0;
    for case in data.get("cases").as_list().unwrap() {
        let name = case.get("name").as_str().unwrap();
        if name == "curl_timeout_crash" {
            // Ends well now: see the test below.
            continue;
        }
        let rig = Rig::new(case.get("case"));
        let (out, result) = rig.set_up();
        let code = result.as_ref().err().map_or(0, Failure::exit_code);
        assert_eq!(Some(i64::from(code)), case.get("exit").as_i64(), "{name}");
        if let Some(stderr) = case.get("stderr").as_str().filter(|s| !s.is_empty()) {
            assert_eq!(format!("{}\n", result.unwrap_err()), stderr, "{name}");
        }
        // The daemon does read a file of several documents: its first one.
        let stdout = case.get("stdout").as_str().unwrap().replace("'multi.yaml', ", "");
        // PipeWire was restarted every time: see the test below.
        let restart = |text: &str| text.contains("restart") && text.contains("pipewire") || text.contains("restart filter-chain");
        let lines = |text| sorted_lines(text).into_iter().filter(|l| !restart(l)).collect::<Vec<_>>();
        assert_eq!(lines(&out), lines(&stdout), "{name}");

        let mut calls: Vec<_> = rig.fake.calls.lock().unwrap().iter().map(Value::dumps).collect();
        let want = case.get("calls").as_list().unwrap_or_default().iter();
        // The old fallback for asm-cli was the Python module.
        let python = "\"/usr/bin/python3\", \"-m\", \"arctis_sound_manager.scripts.cli\"";
        let mut want: Vec<_> =
            want.map(|c| c.dumps().replace(": 10.0}", ": 10}").replace(python, &format!("\"{OWN_CLI}\""))).collect();
        // How often this is asked in a row does not matter.
        for list in [&mut calls, &mut want] {
            list.retain(|c| !(c.contains("\"restart\"") && (c.contains("\"pipewire") || c.contains("filter-chain"))));
            list.dedup_by(|a, b| a == b && a.contains("is-system-running"));
        }
        assert_eq!(calls, want, "{name}");
        let sleeps = Value::from(rig.fake.sleeps.lock().unwrap().clone());
        if !name.starts_with("dinit") {
            assert_eq!(sleeps.dumps(), case.get("sleeps").dumps(), "{name}");
        }

        let want: BTreeMap<String, String> = case
            .get("files")
            .as_dict()
            .unwrap_or(&Dict::new())
            .iter()
            .map(|(k, v)| (k.clone(), v.as_str().unwrap().into()))
            .collect();
        assert_eq!(rig.files(), want, "{name}");
        compared += 1;
    }
    assert_eq!(compared, 12);
}

/// A download that takes too long used to end the whole setup, before any
/// service was enabled.
#[test]
fn a_slow_download_does_not_end_the_setup() {
    let data = parity();
    let cases = data.get("cases").as_list().unwrap();
    let case = cases.iter().find(|c| c.get("name").as_str() == Some("curl_timeout_crash")).unwrap();
    let rig = Rig::new(case.get("case"));
    let (out, result) = rig.set_up();
    assert!(result.is_ok());
    assert!(out.contains("  [!] Could not download HRIR."), "{out}");
    assert!(out.contains("  [ok] systemctl --user enable --now arctis-manager.service\n"), "{out}");
    assert!(out.ends_with("==> Setup complete!\n"), "{out}");
}

/// "atmos-" sorts before the default "atmos" and is too small to pass for a
/// whole file, so the default was always downloaded.
#[test]
fn the_packaged_default_hrir_is_used() {
    let rig = Rig::new(&Value::Null);
    let assets = &rig.system.hrir_assets;
    for (name, length) in [("atmos-", 100), ("aaa", 10002), ("atmos", 10001), ("razer", 200)] {
        std::fs::write(assets.join(format!("{name}.wav")), riff(length)).unwrap();
    }
    let wav = rig.system.home.join(".local/share/pipewire/hrir_hesuvi/hrir.wav");
    let (out, _) = rig.set_up();
    assert!(out.contains("  [ok] HRIR copied from package"), "{out}");
    assert_eq!(std::fs::read_to_string(&wav).unwrap(), riff(10001));
    // A small one the user chose stays.
    std::fs::write(&wav, riff(200)).unwrap();
    assert!(rig.set_up().0.contains("  [ok] HRIR file already present"));
    assert_eq!(std::fs::read_to_string(&wav).unwrap(), riff(200));
}

#[test]
fn the_real_system_is_read_by_absolute_paths() {
    let path = Path::new("/usr/share/arctis-sound-manager");
    assert_eq!(System::real().at(path), path);
}

/// The profiles the daemon reads follow XDG_CONFIG_HOME; those in ~/.config
/// were checked instead.
#[test]
fn profiles_are_checked_where_they_are_read() {
    let mut rig = Rig::new(&Value::Null);
    rig.system.config = rig.dir.path().join("home/xdg");
    let dir = rig.system.config.join("arctis_manager/devices");
    std::fs::create_dir_all(&dir).unwrap();
    std::fs::write(dir.join("bad.yaml"), "- 1\n").unwrap();
    let (out, result) = rig.set_up();
    assert!(matches!(result, Err(Failure::BadProfiles)));
    assert!(out.contains("Invalid device YAMLs in ~HOME~/xdg/arctis_manager/devices: ['bad.yaml']"), "{out}");
}

#[test]
fn commands_in_the_foreground() {
    assert_eq!(foreground(&["sh", "-c", "exit 3"], None), Ok(3));
    assert_eq!(foreground(&["true"], Some(5.0)), Ok(0));
    assert_eq!(foreground(&["sleep", "5"], Some(0.1)), Err(RunError::Timeout("sleep".into())));
    assert_eq!(foreground(&["/nonexistent"], None), Err(RunError::NotFound("/nonexistent".into())));
}

/// Discord loses its microphone for good when PipeWire restarts.
#[test]
fn pipewire_restarts_only_for_its_own_files() {
    let data = parity();
    let cases = data.get("cases").as_list().unwrap();
    let case = cases.iter().find(|c| c.get("name").as_str() == Some("systemd_fresh")).unwrap();
    let rig = Rig::new(case.get("case"));
    let restarted = |out: &str| out.contains("restart pipewire pipewire-pulse");
    rig.set_up().1.unwrap();
    let (out, _) = rig.set_up();
    assert!(!restarted(&out), "{out}");
    let share = rig.system.at(Path::new("/usr/share/arctis-sound-manager/pipewire"));
    std::fs::create_dir_all(&share).unwrap();
    std::fs::write(share.join("20-new.conf"), "x").unwrap();
    assert!(restarted(&rig.set_up().0));
    assert!(!restarted(&rig.set_up().0));
}
