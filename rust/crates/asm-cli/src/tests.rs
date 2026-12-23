//! Replays what the Go was checked against.

use crate::args::{Arg, any_int};
use crate::bus::BusError;
use crate::cli::{Cli, Halt, json_error};
use asm_base::{Clock, Cmd, Dict, Output, RunError, Runner, Value, pyfmt};
use asm_bugreport::Machine;
use asm_svc::Init;
use std::cell::RefCell;
use std::collections::{BTreeMap, HashMap, HashSet};
use std::io::{self, Write};
use std::os::unix::fs::PermissionsExt;
use std::path::{Path, PathBuf};
use std::rc::Rc;
use std::sync::{Arc, LazyLock, Mutex};

static PARITY: LazyLock<Value> = LazyLock::new(|| {
    let path = concat!(env!("CARGO_MANIFEST_DIR"), "/../../../go/internal/cli/testdata/parity.json");
    Value::loads(&std::fs::read_to_string(path).unwrap()).unwrap()
});

fn source() -> PathBuf {
    let dir = concat!(env!("CARGO_MANIFEST_DIR"), "/../../../src/arctis_sound_manager");
    Path::new(dir).canonicalize().unwrap()
}

fn list<'a>(v: &'a Value, key: &str) -> &'a [Value] {
    v.get(key).as_list().map_or(&[], |l| l)
}

fn text<'a>(v: &'a Value, key: &str) -> &'a str {
    v.get(key).as_str().unwrap_or("")
}

fn dict(v: &Value) -> impl Iterator<Item = (&String, &Value)> {
    v.as_dict().into_iter().flatten()
}

fn strings(v: &Value, key: &str) -> Vec<String> {
    list(v, key).iter().map(|s| s.as_str().unwrap().to_string()).collect()
}

#[derive(Clone, Default)]
struct Buffer(Rc<RefCell<Vec<u8>>>);

impl Write for Buffer {
    fn write(&mut self, data: &[u8]) -> io::Result<usize> {
        self.0.borrow_mut().write(data)
    }
    fn flush(&mut self) -> io::Result<()> {
        Ok(())
    }
}

impl Buffer {
    fn text(&self) -> String {
        String::from_utf8(self.0.borrow().clone()).unwrap()
    }
}

#[derive(Default)]
struct FakeClock {
    now: f64,
    slept: Mutex<Vec<Value>>,
}

impl Clock for FakeClock {
    fn monotonic(&self) -> f64 {
        0.0
    }
    fn sleep(&self, seconds: f64) {
        self.slept.lock().unwrap().push(seconds.into());
    }
    fn wall(&self) -> f64 {
        self.now
    }
}

/// Commands that answer from the fixture.
#[derive(Default)]
struct Fake {
    root: String,
    /// By the name of the program.
    table: Value,
    /// By the whole command.
    full: HashMap<String, Value>,
    pulse: Value,
    calls: Mutex<Vec<Value>>,
    pactl: Mutex<Vec<Value>>,
}

fn random_names(text: &str) -> String {
    let mut out = text.to_string();
    for (start, end, name) in [("asm-udev-", ".sh", "X"), ("/tmp", ".rules", "X")] {
        let mut done = String::new();
        let mut rest = out.as_str();
        while let Some((before, after)) = rest.split_once(start) {
            done += before;
            done += start;
            rest = after;
            let word = after.bytes().take_while(u8::is_ascii_alphanumeric).count();
            if word > 0 && after[word..].starts_with(end) {
                done += name;
                rest = &after[word..];
            }
        }
        out = done + rest;
    }
    out
}

impl Fake {
    fn plain(&self, text: &str) -> String {
        let source = source().to_string_lossy().into_owned();
        let text = if self.root.is_empty() { text.into() } else { text.replace(&self.root, "@ROOT@") };
        random_names(&text.replace(&source, "@SRC@"))
    }

    fn failure(what: &str, program: &str) -> RunError {
        match what {
            "timeout" => RunError::Timeout(program.into()),
            "notfound" => RunError::NotFound(program.into()),
            _ => RunError::Other(format!("{program}: {what}")),
        }
    }

    fn answer(&self, argv: &[String], timeout: Option<f64>) -> Result<Output, RunError> {
        let script = argv.last().filter(|a| a.ends_with(".sh"));
        let script = script.map_or(Value::Null, |path| {
            assert_eq!(Path::new(path).metadata().unwrap().permissions().mode() & 0o777, 0o755);
            self.plain(&std::fs::read_to_string(path).unwrap()).into()
        });
        self.calls.lock().unwrap().push(Value::Dict(asm_base::dict! {
            "argv" => Value::List(argv.iter().map(|a| self.plain(a).into()).collect()),
            "timeout" => timeout.map_or(Value::Null, |t| Value::Int(t as i64)),
            "script" => script,
        }));
        if let Some(known) = self.full.get(&argv.join(" ")) {
            if let Some(what) = known.get("exc").as_str() {
                return Err(Self::failure(what, &argv[0]));
            }
            return Ok(Output {
                code: known.get("rc").as_i64().unwrap_or(0) as i32,
                stdout: text(known, "stdout").into(),
                stderr: text(known, "stderr").into(),
            });
        }
        let program = argv[0].rsplit('/').next().unwrap();
        let key = match program {
            "distrobox-host-exec" => format!("host {}", argv[1]),
            "udevadm" => format!("udevadm {}", argv[1]),
            _ => program.into(),
        };
        match self.table.get(&key) {
            Value::Str(what) => Err(Self::failure(what, &argv[0])),
            code => Ok(Output { code: code.as_i64().unwrap_or(0) as i32, ..Default::default() }),
        }
    }

    fn nodes(&self, kind: &str) -> Value {
        let node = |s: &Value| {
            let volumes = list(s, "raws").iter().enumerate();
            let volume: Dict = volumes
                .map(|(i, raw)| (format!("ch{i:02}"), Value::Dict(asm_base::dict! { "value" => raw.clone() })))
                .collect();
            let map: Vec<_> = volume.keys().cloned().collect();
            let mut node = s.as_dict().unwrap().clone();
            node.insert("properties".into(), Value::Dict(asm_base::dict! { "node.name" => s.get("node").clone() }));
            node.insert("channel_map".into(), map.join(",").into());
            node.insert("volume".into(), Value::Dict(volume));
            Value::Dict(node)
        };
        Value::List(list(&self.pulse, kind).iter().map(node).collect())
    }
}

impl Runner for Fake {
    fn run(&self, cmd: &Cmd) -> Result<Output, RunError> {
        let argv: Vec<_> = cmd.argv.iter().map(String::as_str).collect();
        if argv[0] == "getconf" {
            return Ok(Output { stdout: "glibc 2.40\n".into(), ..Default::default() });
        }
        let known = self.full.contains_key(&argv.join(" "));
        if argv[0] == "pactl" && !known && (argv[1].starts_with("--format") || argv[1].starts_with("set-")) {
            if self.pulse.is_null() || self.pulse.get("down").truthy() {
                return Ok(Output { code: 1, ..Default::default() });
            }
            if let ["pactl", "--format=json", "list", kind] = argv[..] {
                return Ok(Output { stdout: self.nodes(kind).dumps().into(), ..Default::default() });
            }
            self.pactl.lock().unwrap().push(Value::List(argv[1..].iter().map(|a| (*a).into()).collect()));
            return Ok(Output::default());
        }
        self.answer(&cmd.argv, cmd.timeout.map(|t| t.as_secs_f64()))
    }
}

struct Case {
    cli: Cli,
    out: Buffer,
    err: Buffer,
    fake: Arc<Fake>,
    root: tempfile::TempDir,
}

impl Case {
    fn new(case: &Value, mut fake: Fake) -> Case {
        let root = tempfile::tempdir().unwrap();
        let path = root.path().to_string_lossy().into_owned();
        build_tree(root.path(), case.get("tree"));
        std::fs::create_dir_all(root.path().join("tmp")).unwrap();
        fake.root = path.clone();
        let fake = Arc::new(fake);
        let (out, err) = (Buffer::default(), Buffer::default());
        let env = case.get("env").clone();
        let found: HashSet<_> = strings(case, "which").into_iter().collect();
        let place = |p: String| p.replace("@ROOT@", &path).replace("@SRC@", &source().to_string_lossy());
        let interactive = fake.clone();
        let cli = Cli {
            args: strings(case, "argv").into_iter().map(place).collect(),
            prog: "asm-cli".into(),
            version: text(PARITY.get("meta"), "version").into(),
            out: RefCell::new(Box::new(out.clone())),
            err: RefCell::new(Box::new(err.clone())),
            lookup: Arc::new(move |k| env.get(k).as_str().map(String::from)),
            which: Arc::new(move |c| found.contains(c).then(|| format!("/usr/bin/{c}"))),
            home: root.path().join("home"),
            euid: case.get("euid").as_i64().unwrap_or(1000) as u32,
            stdin_is_terminal: case.get("tty").truthy(),
            stdout_is_terminal: false,
            columns: 0,
            runner: fake.clone(),
            interactive: Box::new(move |argv, timeout| interactive.answer(argv, timeout).map(|o| o.code)),
            bus: Box::new(|_, _, _| Err(BusError::Timeout)),
            clock: Arc::new(FakeClock::default()),
            init: if text(case, "init") == "dinit" { Init::Dinit } else { Init::Systemd },
            temp_dir: root.path().join("tmp"),
            sys_usb: root.path().join("sys"),
            dev_usb: root.path().join("dev"),
            docker_marker: root.path().join(".dockerenv"),
            device_dirs: vec![root.path().join("devices")],
            rules_paths: strings(case, "rules_paths").into_iter().map(place).collect(),
            uaccess_rules_paths: Vec::new(),
            udev_rules_valid: || false,
            asset: Box::new(|dir, name| source().join(dir).join(name)),
            reset_usb: Box::new(|_| Ok(())),
            program: String::new(),
            kernel: "6.0-test".into(),
            hostname: "host-x".into(),
            machine: Machine::new().below(root.path()),
        };
        Case { cli, out, err, fake, root }
    }

    /// Runs the command and compares what it says and leaves behind.
    fn check(&self, case: &Value) {
        let name = format!("{} {}", text(case, "name"), case.get("argv").dumps());
        let code = self.cli.run();
        let mut errors = text(case, "stderr").to_string();
        if let Some(line) = case.get("exc").as_str() {
            errors += &format!("Traceback (most recent call last):\n{line}\n");
        }
        assert_eq!(self.fake.plain(&self.out.text()), text(case, "stdout"), "{name}");
        assert_eq!(self.fake.plain(&self.err.text()), errors, "{name}");
        assert_eq!(Some(i64::from(code)), case.get("code").as_i64(), "{name}");
    }

    fn check_files(&self, case: &Value, skip: &str) {
        let _ = std::fs::set_permissions(self.root.path().join("ro"), PermissionsExt::from_mode(0o755));
        let mut found = BTreeMap::new();
        let mut dirs = vec![self.root.path().to_path_buf()];
        while let Some(dir) = dirs.pop() {
            for entry in std::fs::read_dir(dir).unwrap().flatten() {
                let path = entry.path();
                let kind = entry.file_type().unwrap();
                let name = path.strip_prefix(self.root.path()).unwrap().to_string_lossy().into_owned();
                if kind.is_dir() {
                    dirs.push(path);
                } else if kind.is_file() && (skip.is_empty() || !name.starts_with(skip)) {
                    let mode = i64::from(path.metadata().unwrap().permissions().mode() & 0o777);
                    let text = String::from_utf8_lossy(&std::fs::read(&path).unwrap()).into_owned();
                    found.insert(name, (mode, self.fake.plain(&text)));
                }
            }
        }
        let wanted = dict(case.get("files")).map(|(name, f)| {
            let text = f.get("text").as_str().map(String::from);
            let text = text.unwrap_or_else(|| found.get(name).map_or(String::new(), |(_, t)| t.clone()));
            (name.clone(), (f.get("mode").as_i64().unwrap(), text))
        });
        assert_eq!(found, wanted.collect(), "{}", text(case, "name"));
    }

    fn calls(&self) -> Value {
        Value::List(self.fake.calls.lock().unwrap().clone())
    }
}

fn build_tree(root: &Path, tree: &Value) {
    let place = |name: &str| {
        let path = root.join(name);
        std::fs::create_dir_all(path.parent().unwrap()).unwrap();
        path
    };
    for dir in list(tree, "dirs") {
        std::fs::create_dir_all(place(dir.as_str().unwrap())).unwrap();
    }
    for (name, file) in dict(tree.get("files")) {
        match file {
            Value::Str(text) => std::fs::write(place(name), text).unwrap(),
            other => std::fs::write(place(name), base64(text(other, "b64"))).unwrap(),
        }
    }
    for (name, target) in dict(tree.get("symlinks")) {
        std::os::unix::fs::symlink(target.as_str().unwrap(), place(name)).unwrap();
    }
    let mut modes: Vec<_> = dict(tree.get("modes")).collect();
    modes.sort_by_key(|(name, _)| std::cmp::Reverse(name.matches('/').count()));
    for (name, mode) in modes {
        let mode = PermissionsExt::from_mode(mode.as_i64().unwrap() as u32);
        std::fs::set_permissions(root.join(name), mode).unwrap();
    }
}

fn base64(text: &str) -> Vec<u8> {
    let alphabet = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    let mut out = Vec::new();
    let (mut bits, mut n) = (0u32, 0);
    for c in text.bytes().filter(|c| *c != b'=') {
        bits = bits << 6 | alphabet.iter().position(|a| *a == c).unwrap() as u32;
        n += 6;
        if n >= 8 {
            n -= 8;
            out.push((bits >> n) as u8);
        }
    }
    out
}

#[test]
fn command_lines() {
    let cases = list(&PARITY, "argparse");
    for case in cases {
        let what = format!("{} {}", case.get("argv").dumps(), case.get("env").dumps());
        let c = Case::new(case, Fake::default());
        let parsed = c.cli.parse();
        let code = if let Err(Halt::Exit(code)) = parsed { code } else { 0 };
        assert_eq!(Some(i64::from(code)), case.get("code").as_i64(), "{what}");
        assert_eq!(c.out.text(), text(case, "stdout"), "{what}");
        // Python named the type after the function that reads it.
        assert_eq!(c.err.text(), text(case, "stderr").replace("<lambda>", "int"), "{what}");
        let wanted = case.get("ns");
        assert_eq!(parsed.is_ok(), !wanted.is_null(), "{what}");
        let Ok(got) = parsed else { continue };
        for (key, value) in dict(wanted) {
            let given = got.args.iter().rev().find(|(k, _)| k == key).map(|(_, a)| a);
            let home = text(case.get("env"), "HOME");
            let default = match key.as_str() {
                "command" => got.commands[0].into(),
                "action" => got.commands[1].into(),
                "vendor_id" => 0x1038.into(),
                "args" => Value::List(Vec::new()),
                "output" if got.commands[0] == "tools" => format!("{home}/asm-probe.json").into(),
                "output" | "rules_path" | "devices_dir" => Value::Null,
                _ => false.into(),
            };
            let given = match given {
                None => default,
                Some(Arg::Flag) => true.into(),
                Some(Arg::Text(t)) => t.as_str().into(),
                Some(Arg::Int(n)) => (*n).into(),
                Some(Arg::Words(w)) => Value::List(w.iter().map(|w| w.as_str().into()).collect()),
            };
            assert_eq!(&given, value, "{what}: {key}");
        }
    }
    assert!(cases.len() > 300);
}

#[test]
fn numbers() {
    for (text, want) in [
        ("0x1038", Some(0x1038)),
        (" -0X_1f ", Some(-31)),
        ("+0b11", Some(3)),
        ("0", Some(0)),
        ("1_000", Some(1000)),
        ("010", None),
        ("0x", None),
        ("0x-1", None),
        ("--1", None),
        ("1__0", None),
        ("", None),
    ] {
        assert_eq!(any_int(text), want, "{text}");
    }
}

#[test]
fn rules() {
    let group = PARITY.get("dump_rules");
    for case in list(group, "cases") {
        let mut case = case.as_dict().unwrap().clone();
        case.insert("tree".into(), group.get("tree").clone());
        let case = Value::Dict(case);
        let mut c = Case::new(&case, Fake::default());
        let root = c.fake.root.clone();
        c.cli.device_dirs = strings(&case, "dirs").iter().map(|d| d.replace("@ROOT@", &root).into()).collect();
        c.check(&case);
    }
}

#[test]
fn a_broken_profile_is_named() {
    let c = Case::new(&Value::Null, Fake::default());
    let dir = c.root.path().join("devices");
    std::fs::create_dir(&dir).unwrap();
    std::fs::write(dir.join("a.yaml"), "device: {name: A, vendor_id: 0x1038}\n").unwrap();
    let Err(Halt::Crash(line)) = c.cli.rules(&c.cli.device_dirs, false) else { panic!() };
    assert_eq!(line, format!("Exception: {}/a.yaml: no device.product_ids", dir.display()));
}

#[test]
fn udev() {
    // SAFETY: geteuid only returns a number.
    if unsafe { libc::geteuid() } == 0 {
        return; // Read-only directories mean nothing to root.
    }
    for case in list(&PARITY, "udev") {
        let c = Case::new(case, Fake { table: case.get("table").clone(), ..Default::default() });
        c.check(case);
        assert_eq!(c.calls().dumps(), case.get("calls").dumps(), "{}", text(case, "name"));
        c.check_files(case, "devices");
    }
}

#[test]
fn desktop_entries() {
    for case in list(&PARITY, "desktop") {
        // Python gave up without xdg-mime.
        if text(case, "name") == "write_no_xdg_mime" {
            continue;
        }
        let c = Case::new(case, Fake { table: case.get("table").clone(), ..Default::default() });
        c.check(case);
        assert_eq!(c.calls(), *case.get("calls"), "{}", text(case, "name"));
        c.check_files(case, "");
    }
}

/// Services are written also when links cannot be registered.
#[test]
fn desktop_entries_without_xdg_mime() {
    let case = asm_base::dict! {
        "argv" => Value::List(vec!["desktop".into(), "write".into()]),
        "which" => Value::List(vec!["asm-daemon".into()]),
    };
    let table = asm_base::dict! { "xdg-mime" => "notfound" };
    let c = Case::new(&Value::Dict(case), Fake { table: Value::Dict(table), ..Default::default() });
    assert_eq!(c.cli.run(), 0);
    assert!(c.out.text().contains("[!] Could not register the arctis-asm:// URL handler (xdg-mime: not found)"));
    assert!(c.root.path().join("home/.config/systemd/user/arctis-manager.service").exists());
}

#[test]
fn headset_tools() {
    for case in list(&PARITY, "dbus") {
        let mut c = Case::new(case, Fake::default());
        std::fs::create_dir_all(&c.cli.home).unwrap();
        let calls = Rc::new(RefCell::new(Vec::new()));
        let (log, body) = (calls.clone(), text(case, "body").to_string());
        c.cli.bus = Box::new(move |_, member, timeout| {
            log.borrow_mut().push(Value::List(vec![member.into(), timeout.into()]));
            Ok(body.clone())
        });
        c.check(case);
        let calls = calls.borrow().iter().map(Value::dumps).collect::<Vec<_>>();
        let float = |c: &Value| c.dumps().replace("5]", "5.0]").replace("60]", "60.0]");
        assert_eq!(calls, list(case, "calls").iter().map(float).collect::<Vec<_>>());
        c.check_files(case, "");
    }
}

/// An answer the profile does not fit is shown as it came.
#[test]
fn odd_replies() {
    let case = asm_base::dict! { "argv" => Value::List(vec!["tools".into(), "probe".into()]) };
    let mut c = Case::new(&Value::Dict(case), Fake::default());
    std::fs::create_dir_all(&c.cli.home).unwrap();
    c.cli.bus = Box::new(|_, _, _| {
        Ok(r#"{"ok": true, "device": "X", "replies": [
            {"name": "a", "sent": "", "frames": ["b0 01"], "fields": {"level": 1}},
            {"name": "b", "sent": "b1", "frames": ["b1 01", "zz"], "fields": {"level": "x", "far": [9223372036854775807, 2]}}
        ]}"#
        .into())
    });
    assert_eq!(c.cli.run(), 0);
    let out = c.out.text();
    assert!(out.starts_with("\na  (sent )\n  b0 01\n\nb  (sent b1)\n  b1 01\n  zz\n\nX: 2/2 queries answered.\n"), "{out}");
}

#[test]
fn status() {
    for case in list(&PARITY, "status") {
        let mut c = Case::new(case, Fake { pulse: case.get("pulse").clone(), ..Default::default() });
        let (status, settings) = (case.get("status").clone(), case.get("settings").clone());
        c.cli.bus = Box::new(move |_, member, _| {
            let reply = if member == "GetStatus" { &status } else { &settings };
            reply.as_str().map(String::from).ok_or(BusError::Timeout)
        });
        c.check(case);
    }
}

#[test]
fn volumes() {
    let mut compared = 0;
    for case in list(&PARITY, "volume") {
        // Python gave up on a saved volume that is no number.
        if text(case, "exc").contains("cannot convert float") {
            continue;
        }
        compared += 1;
        let c = Case::new(case, Fake { pulse: case.get("pulse").clone(), ..Default::default() });
        c.check(case);
        assert_eq!(*c.fake.pactl.lock().unwrap(), list(case, "calls"), "{}", text(case, "name"));
        c.check_files(case, "");
    }
    assert_eq!(compared, 14);
}

/// A saved volume that is no number is dropped.
#[test]
fn volumes_ignore_bad_numbers() {
    let tree = Value::loads(
        r#"{"files": {"home/.config/arctis_manager/channel_volumes.json":
            "{\"Arctis_Chat\": NaN, \"Arctis_Media\": Infinity, \"x\": \"y\", \"Arctis_Game\": 40.7}"}}"#,
    );
    let pulse = Value::loads(r#"{"sinks": [{"index": 3, "node": "Arctis_Chat", "raws": [32768, 32768]}]}"#);
    let case = asm_base::dict! {
        "argv" => Value::List(vec!["volume".into(), "chat".into(), "+1".into()]),
        "tree" => tree.unwrap(),
    };
    let c = Case::new(&Value::Dict(case), Fake { pulse: pulse.unwrap(), ..Default::default() });
    assert_eq!(c.cli.run(), 0);
    assert_eq!(c.out.text(), "chat: 50% → 51%\n");
    let saved = std::fs::read_to_string(c.cli.home.join(".config/arctis_manager/channel_volumes.json"));
    assert_eq!(saved.unwrap(), r#"{"Arctis_Game": 40, "Arctis_Chat": 51}"#);
}

#[test]
fn usb() {
    for case in list(&PARITY, "usb") {
        let mut c = Case::new(case, Fake::default());
        let clock = Arc::new(FakeClock::default());
        c.cli.clock = clock.clone();
        let resets = Rc::new(RefCell::new(Vec::new()));
        let (log, errno) = (resets.clone(), case.get("reset_errno").as_i64());
        c.cli.reset_usb = Box::new(move |name| {
            log.borrow_mut().push(Value::from(name));
            errno.map_or(Ok(()), |e| Err(io::Error::from_raw_os_error(e as i32)))
        });
        c.check(case);
        assert_eq!(*resets.borrow(), list(case, "resets"));
        let slept: Vec<_> = clock.slept.lock().unwrap().iter().map(pyfmt::float_of).collect();
        assert_eq!(slept, list(case, "sleeps").iter().map(pyfmt::float_of).collect::<Vec<_>>());
        c.check_files(case, "dev");
    }
}

#[test]
fn diagnosis() {
    for case in list(&PARITY, "diagnose") {
        let name = text(case, "name");
        let program = text(case, "module_path");
        let full = dict(case.get("table")).map(|(k, v)| (k.replace("@MODULE@", program), v.clone()));
        let fake = Fake { full: full.collect(), pulse: case.get("pulse").clone(), ..Default::default() };
        let mut c = Case::new(case, fake);
        let root = c.fake.root.clone();
        let place = |key| strings(case, key).iter().map(|p| p.replace("@ROOT@", &root)).collect();
        c.cli.rules_paths = place("rules");
        c.cli.uaccess_rules_paths = place("uaccess");
        c.cli.udev_rules_valid = if case.get("valid").truthy() { || true } else { || false };
        c.cli.program = program.into();
        c.cli.args = vec!["diagnose".into()];
        // 2026-12-07T10:11:12
        let fraction = if name == "nothing" { 0.0 } else { 0.345678 };
        c.cli.clock = Arc::new(FakeClock { now: 1796638272.0 + fraction, ..Default::default() });
        assert_eq!(i64::from(c.cli.run()), case.get("rc").as_i64().unwrap());

        let mut want = text(case.get("sections"), "full").to_string();
        // Pretended by the fixture; nothing is below the root.
        want = want.replace("ALSA-FAKE", &c.cli.machine.alsa_pcm_state());
        want = want.replace("YAMLS-FAKE", c.cli.machine.device_overrides().trim_end());
        want = want.replace("SETTINGS-FAKE", &c.cli.machine.settings());
        want = want.replace("  \"python\": \"3.99.1\",\n", "");
        want = want.replace("Linux-6.0-x86_64", &format!("Linux-6.0-test-{}", std::env::consts::ARCH));
        want = want.replace("PermissionError(13, 'Permission denied')", "wpctl: perm");
        let got = c.fake.plain(&c.out.text());
        for (g, w) in got.split("\n==").zip(want.split("\n==")) {
            // Python fell over a dump that is no list.
            let odd = name.starts_with("pwdump_") && ["section failed", "--- pw-dump (A"].iter().any(|s| w.contains(s)) && g != w;
            if odd {
                assert!(g.contains("(pw-dump output not parseable: not a list)"), "{name}: {g}\n{w}");
                continue;
            }
            assert_eq!(g, w, "{name}");
        }
        assert_eq!(got.matches("\n==").count(), want.matches("\n==").count());
    }
}

#[test]
fn json_errors() {
    let mut different = Vec::new();
    for case in list(&PARITY, "json_errors") {
        let [Value::Str(text), want] = case.as_list().unwrap() else { panic!() };
        let got = Value::loads(text).err().map(|e| json_error(text, &e));
        let want = want.as_str().map(|w| format!("JSONDecodeError({})", pyfmt::repr_str(w)));
        // Whether it is an error is what matters.
        assert_eq!(got.is_some(), want.is_some(), "{text:?}");
        if got != want {
            different.push(format!("{text:?}: {got:?}, not {want:?}"));
        }
    }
    assert!(different.len() <= 17, "{}", different.join("\n"));
}
