//! Replays what the Go was checked against.

use crate::*;
use asm_base::{Clock, Cmd, Output, RunError, Runner, Value, dict};
use std::collections::HashSet;
use std::os::unix::fs::PermissionsExt;
use std::path::Path;
use std::sync::{Arc, LazyLock, Mutex};

static PARITY: LazyLock<Value> = LazyLock::new(|| {
    let path = concat!(env!("CARGO_MANIFEST_DIR"), "/../../../go/internal/bugreport/testdata/parity.json");
    Value::loads(&std::fs::read_to_string(path).unwrap()).unwrap()
});

fn list<'a>(v: &'a Value, key: &str) -> &'a [Value] {
    v.get(key).as_list().map_or(&[], |l| l)
}

fn text<'a>(v: &'a Value, key: &str) -> &'a str {
    v.get(key).as_str().unwrap_or("")
}

struct FakeClock(f64);

impl Clock for FakeClock {
    fn monotonic(&self) -> f64 {
        0.0
    }
    fn sleep(&self, _: f64) {}
    fn wall(&self) -> f64 {
        self.0
    }
}

/// Seconds of "2026-12-07T14:03:09.123456", as UTC.
fn seconds(iso: &str) -> f64 {
    let n: Vec<f64> = iso.split(['-', 'T', ':']).map(|p| p.parse().unwrap()).collect();
    // SAFETY: `tm` is a plain struct, and timegm only reads and fixes it.
    let whole = unsafe {
        let mut tm: libc::tm = std::mem::zeroed();
        (tm.tm_year, tm.tm_mon, tm.tm_mday) = (n[0] as i32 - 1900, n[1] as i32 - 1, n[2] as i32);
        (tm.tm_hour, tm.tm_min) = (n[3] as i32, n[4] as i32);
        libc::timegm(&mut tm)
    };
    whole as f64 + n[5]
}

fn utc(seconds: i64) -> libc::tm {
    // SAFETY: as for `localtime_r` in machine.rs.
    unsafe {
        let mut tm = std::mem::zeroed();
        libc::gmtime_r(&seconds, &mut tm);
        tm
    }
}

/// Answers from a table of the fixture.
#[derive(Default)]
struct Table {
    answers: Value,
    ran: Mutex<Vec<Value>>,
}

impl Runner for Table {
    fn run(&self, cmd: &Cmd) -> Result<Output, RunError> {
        let argv = Value::List(cmd.argv.iter().map(|a| a.as_str().into()).collect());
        // The Go asked with an option `command` does not have.
        let key = argv.dumps().replace("type -aP", "command -v -a");
        self.ran.lock().unwrap().push(argv);
        let answer = self.answers.get(&key);
        if answer.is_null() {
            return Err(RunError::NotFound(cmd.argv[0].clone()));
        }
        if text(answer, "exc") == "timeout" {
            return Err(RunError::Timeout(cmd.argv[0].clone()));
        }
        Ok(Output {
            code: answer.get("rc").as_i64().unwrap_or(0) as i32,
            stdout: text(answer, "stdout").into(),
            stderr: text(answer, "stderr").into(),
        })
    }
}

fn machine(root: &Path, answers: &Value) -> (Machine, Arc<Table>) {
    let table = Arc::new(Table { answers: answers.clone(), ..Default::default() });
    let machine = Machine {
        runner: table.clone(),
        clock: Arc::new(FakeClock(seconds(text(&PARITY, "now")))),
        which: Arc::new(|_| None),
        lookup: Arc::new(|_| None),
        calendar: utc,
        root: root.into(),
        home: "/home/u".into(),
        uid: 1000,
        version: "1.7.15".into(),
        kernel: String::new(),
        program: String::new(),
        setting: Box::new(|_| Value::Null),
        screencast_portal: || false,
        behaviour: |_| vec!["(not asked)".into()],
        udev_rules_valid: Box::new(|| false),
    };
    (machine, table)
}

fn build_tree(root: &Path, tree: &Value) {
    let place = |path: &str| {
        let path = root.join(&path[1..]);
        std::fs::create_dir_all(path.parent().unwrap()).unwrap();
        path
    };
    for dir in list(tree, "dirs") {
        std::fs::create_dir_all(place(dir.as_str().unwrap())).unwrap();
    }
    for (path, file) in tree.get("files").as_dict().into_iter().flatten() {
        let path = place(path);
        match file.get("text").as_str() {
            Some(text) => std::fs::write(&path, text).unwrap(),
            None => std::fs::write(&path, base64(text(file, "b64"))).unwrap(),
        }
        let mode = file.get("mode").as_i64().unwrap() as u32;
        std::fs::set_permissions(&path, std::fs::Permissions::from_mode(mode)).unwrap();
    }
    for (path, target) in tree.get("symlinks").as_dict().into_iter().flatten() {
        std::os::unix::fs::symlink(target.as_str().unwrap(), place(path)).unwrap();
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

/// The Go's text without the lines about Python, and with this port's
/// redaction.
fn expected(text: &str) -> String {
    let mut lines: Vec<&str> = text.split('\n').filter(|l| !l.starts_with("- **Python**")).collect();
    if let Some(start) = lines.iter().position(|l| *l == "## Python library versions") {
        let end = lines[start + 2..].iter().position(|l| *l == "```").unwrap();
        lines.drain(start..start + 2 + end + 2);
    }
    if let Some(start) = lines.iter().position(|l| *l == "## Library versions") {
        lines.drain(start..start + 3);
    }
    let text = lines.join("\n").replace("/home/u", "~");
    plain(&text).replace("\"password\": \"x\"", "\"password\": \"<redacted>\"")
}

/// Without the section on how the headset is reached: the recordings are of
/// a version that could also use libusb.
fn without_access(report: &str) -> String {
    let start = ["## Headset access (hidraw)", "## USB access (libusb or hidraw)"].iter().find_map(|t| report.find(t));
    let Some(start) = start else { return report.into() };
    let end = start + 2 + report[start + 2..].find("\n## ").unwrap() + 1;
    [&report[..start], &report[end..]].concat()
}

/// Without Python's words for a number that is none and a missing command.
fn plain(text: &str) -> String {
    let error = r#"ValueError("invalid literal for int() with base 10: 'x\\n'")"#;
    let missing = "[Errno 2] No such file or directory: 'gst-inspect-1.0'";
    text.replace(error, "no bus/dev number").replace(missing, "gst-inspect-1.0: not found")
}

fn same(what: &str, got: &str, want: &str) {
    // SAFETY: these calls only return numbers.
    let ids = unsafe { format!("uid {} gid {}", libc::getuid(), libc::getgid()) };
    let got = got.replace(&ids, "uid UID gid GID");
    if let Some((i, (g, w))) = got.split('\n').zip(want.split('\n')).enumerate().find(|(_, (g, w))| g != w) {
        panic!("{what}: line {}:\n got: {g:?}\nwant: {w:?}", i + 1);
    }
    assert_eq!(got.len(), want.len(), "{what}: length");
}

#[test]
fn reports() {
    let mut traceback = "Traceback (most recent call last):\n".to_string();
    for i in 0..20 {
        traceback += &format!("  File \"x.py\", line {i}, in f{i}\n    g()\n");
    }
    traceback += "ValueError: boom ✗\n\n";

    for scenario in list(&PARITY, "scenarios") {
        let name = text(scenario, "name");
        let dir = tempfile::tempdir().unwrap();
        build_tree(dir.path(), scenario.get("tree"));
        let (mut m, _) = machine(dir.path(), scenario.get("run"));
        let commands: HashSet<_> =
            list(scenario, "which").iter().map(|c| c.as_str().unwrap().to_string()).collect();
        m.which = Arc::new(move |c| commands.contains(c).then(|| format!("/usr/bin/{c}")));
        let env = scenario.get("env").clone();
        m.lookup = Arc::new(move |k| env.get(k).as_str().map(String::from));
        let settings = scenario.get("general").clone();
        m.setting = Box::new(move |k| settings.get(k).clone());
        m.version = text(scenario, "version").into();
        m.kernel = text(scenario, "kernel").into();
        m.program = text(scenario, "module_path").into();
        m.screencast_portal = if scenario.get("portal").truthy() { || true } else { || false };
        let out = scenario.get("out");
        // The rules are asm-udevcheck's business.
        let valid = text(out, "report").contains("✅ valid");
        m.udev_rules_valid = Box::new(move || valid);

        let live = m.snapshot();
        let want = out.get("snapshot");
        same(name, &live.taken_at, text(want, "taken_at"));
        same(name, &live.playing, text(want, "playing"));
        same(name, &live.routing_log, text(want, "routing_log"));

        let info = m.collect();
        let attachment = "/home/u/.cache/arctis-sound-manager/reports/bug-report-20261207-140309.md";
        let full = info.report("", Some(&live));
        for (key, got) in [
            ("report", info.report("", None)),
            ("report_tb_live", info.report(&traceback, Some(&live))),
            ("short", info.short_report("", "", None)),
            ("short_full", info.short_report(&traceback, attachment, Some(&live))),
            ("written", full.clone()),
        ] {
            let want = without_access(&expected(text(out, key)));
            same(&format!("{name} {key}"), &without_access(&got), &want);
        }
        let rules = ["/etc/udev/rules.d/91-steelseries-arctis.rules", "/nope.rules"];
        same(name, &m.usb_access(&rules), text(out, "usb_access_direct"));
        // Those with libusb chosen have other lines.
        if scenario.get("general").get("usb_transport").as_i64() == Some(1) {
            let interfaces = |t: &str| t.lines().filter(|l| l.starts_with("  interface")).collect::<Vec<_>>().join("\n");
            same(name, &interfaces(&m.headset_access()), &interfaces(text(out, "usb_access_info")));
        }

        let path = m.write_report(&full).unwrap();
        assert_eq!(path, text(out, "written_path"));
        assert_eq!(m.read(&path).unwrap(), full);
    }
}

/// A stale entry there sends an app back to the wrong output (#444).
#[test]
fn the_saved_routing_and_the_routers_log_are_included() {
    let dir = tempfile::tempdir().unwrap();
    let log = r#"["journalctl", "--user", "-u", "arctis-video-router", "-n", "60", "--no-pager"]"#;
    let (mut m, _) = machine(dir.path(), &dict! {log => dict! {"stdout" => "Manual move detected"}}.into());
    m.which = Arc::new(|c| Some(format!("/usr/bin/{c}")));
    let report = m.collect().report("", None);
    assert!(report.contains("-->\n```json\n(none saved)\n```\n"), "{report}");
    assert!(report.contains("last 60)\n```\nManual move detected\n```\n"), "{report}");
    let file = dir.path().join("home/u/.config/arctis_manager/routing_overrides.json");
    std::fs::create_dir_all(file.parent().unwrap()).unwrap();
    std::fs::write(file, r#"{"Firefox": "alsa_output.hdmi"}"#).unwrap();
    let report = m.collect().report("", None);
    assert!(report.contains(r#"{"Firefox": "alsa_output.hdmi"}"#), "{report}");
}

#[test]
fn graphs() {
    for (i, case) in list(&PARITY, "graphs").iter().enumerate() {
        let objects = case.get("pw_dump").as_str().map(|dump| graph::parse(dump).unwrap());
        let objects = objects.as_deref();
        same(&format!("graph {i}"), &graph::audio_graph(objects), text(case, "graph"));
        same(&format!("clients {i}"), &graph::clients(objects), text(case, "clients"));
        if let Some(want) = case.get("arctis").as_str() {
            same(&format!("arctis {i}"), &graph::arctis_nodes(objects.unwrap()), want);
        }
    }
}

#[test]
fn addresses_and_routing() {
    for case in list(&PARITY, "urls") {
        assert_eq!(github_issue_url(text(case, "title"), text(case, "body")), text(case, "url"));
    }
    for case in list(&PARITY, "routing") {
        assert_eq!(collect::routing_lines(text(case, "text")), text(case, "out"));
    }
}

#[test]
fn github() {
    let report = "/home/u/.cache/arctis-sound-manager/reports/bug-report-20261207-140309.md";
    for case in list(&PARITY, "gh") {
        let (m, table) = machine(Path::new(""), case.get("run"));
        let got = m.submit("Bug report", "## What happened\nbad\n\n## Environment", report);
        assert_eq!(got.as_deref(), case.get("result").as_str(), "{}", text(case, "name"));
        assert_eq!(*table.ran.lock().unwrap(), list(case, "events"));
    }
    for case in list(&PARITY, "gh_ready") {
        let (m, _) = machine(Path::new(""), case.get("run"));
        assert_eq!(Some(m.gh_ready()), case.get("result").as_bool());
    }
}

/// Collecting and writing a report never talks to GitHub.
#[test]
fn nothing_is_sent_unasked() {
    let dir = tempfile::tempdir().unwrap();
    let (mut m, table) = machine(dir.path(), &Value::Null);
    m.which = Arc::new(|c| Some(format!("/usr/bin/{c}")));
    let report = m.collect().report("", Some(&m.snapshot()));
    m.write_report(&report).unwrap();
    let ran = table.ran.lock().unwrap();
    assert!(ran.len() > 20);
    assert!(ran.iter().all(|argv| !argv.dumps().contains("\"gh\"")));
}

/// The final text has none of what the redactor knows, wherever it was.
#[test]
fn reports_are_redacted() {
    let dir = tempfile::tempdir().unwrap();
    let (mut m, _) = machine(
        dir.path(),
        &Value::loads(
            r#"{"[\"pactl\", \"list\", \"sinks\", \"short\"]":
            {"rc": 0, "stdout": "1 alsa_output.usb-Maker_SN123456-00\n2 bluez_output.AA_BB_CC_DD_EE_FF.1"}}"#,
        )
        .unwrap(),
    );
    m.which = Arc::new(|c| Some(format!("/usr/bin/{c}")));
    m.home = "/home/alice".into();
    m.write("/sys/bus/usb/devices/1-2/serial", "SN123456\n").unwrap();
    m.write("/sys/bus/usb/devices/usb1/serial", "polling\n").unwrap();
    let info = m.collect();
    let crash = "No such file: /home/alice/x, asked by alice";
    for text in [info.report(crash, None), info.short_report(crash, "/home/alice/r.md", None)] {
        for secret in ["alice", "SN123456", "AA_BB"] {
            assert!(!text.contains(secret), "{secret}: {text}");
        }
        assert!(text.contains("No such file: ~/x, asked by <user>"));
        assert!(text.contains("backend**: polling"));
    }
    assert!(info.report("", None).contains("usb-Maker_<serial>-00\n2 bluez_output.<mac 1>.1"));
}

#[test]
fn crashes() {
    for case in list(&PARITY, "crash_writes") {
        let dir = tempfile::tempdir().unwrap();
        let (mut m, _) = machine(dir.path(), &Value::Null);
        m.clock = Arc::new(FakeClock(seconds(text(case, "now"))));
        m.version = text(case, "version").into();
        m.write_crash_report(text(case, "traceback"), text(case, "source"));
        let file = m.read("/home/u/.config/arctis_manager/crash_report.json").unwrap();
        assert_eq!(file, text(case, "file"));
    }
    for (i, case) in list(&PARITY, "crash_reads").iter().enumerate() {
        let dir = tempfile::tempdir().unwrap();
        let (mut m, _) = machine(dir.path(), &Value::Null);
        m.version = text(case, "running").into();
        let file = "/home/u/.config/arctis_manager/crash_report.json";
        if let Some(content) = case.get("content").as_str() {
            m.write(file, content).unwrap();
        }
        assert_eq!(&m.read_crash_report().unwrap_or_default(), case.get("result"), "{i}");
        assert_eq!(Some(m.exists(file)), case.get("exists_after").as_bool(), "{i}");
    }
}
