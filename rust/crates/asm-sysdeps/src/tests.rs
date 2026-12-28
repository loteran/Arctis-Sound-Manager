use super::*;
use asm_base::{Cmd, Output, RunError, Runner, Value, dict};
use asm_svc::Init;
use std::path::PathBuf;
use std::sync::{Arc, Mutex, OnceLock};

pub(crate) fn parity() -> &'static Value {
    static DATA: OnceLock<Value> = OnceLock::new();
    DATA.get_or_init(|| {
        let path = concat!(env!("CARGO_MANIFEST_DIR"), "/../../../go/internal/sysdeps/testdata/parity.json");
        Value::loads(&std::fs::read_to_string(path).unwrap()).unwrap()
    })
}

pub(crate) fn list(v: &Value) -> &[Value] {
    v.as_list().unwrap_or_default()
}

pub(crate) fn text(v: &Value) -> &str {
    v.as_str().unwrap_or_default()
}

pub(crate) fn strings(v: &Value) -> Vec<String> {
    list(v).iter().map(|s| text(s).to_string()).collect()
}

/// Checks this version does not have: they were for the Python modules.
fn python_only(name: &str) -> bool {
    name.ends_with("(python module)") || name == "libusb-1.0" || name == "PyGObject (gi)"
}

/// An id in two kinds of quotes at once is understood now.
fn double_quoted(spec: &Value) -> bool {
    text(spec.get("osrel")).contains("'\"")
}

/// Answers from a list of rules and records what was run.
struct Fake {
    root: String,
    rules: Vec<Value>,
    log: Arc<Mutex<Vec<Value>>>,
}

impl Runner for Fake {
    fn run(&self, cmd: &Cmd) -> Result<Output, RunError> {
        let argv: Vec<_> = cmd.argv.iter().map(|a| a.replace(&self.root, "<ROOT>")).collect();
        let event = dict! {"argv" => argv.clone(), "timeout" => cmd.timeout.unwrap().as_secs() as i64};
        self.log.lock().unwrap().push(Value::Dict(event));
        let fits = |rule: &&Value| {
            let prefix = strings(rule.get("prefix"));
            let Some((last, first)) = prefix.split_last() else { return true };
            argv.len() >= prefix.len() && argv[..first.len()] == *first && argv[first.len()].starts_with(last)
        };
        let Some(rule) = self.rules.iter().find(fits) else { return Err(RunError::NotFound(String::new())) };
        match text(rule.get("exc")) {
            "" => {}
            "timeout" => return Err(RunError::Timeout(String::new())),
            _ => return Err(RunError::NotFound(String::new())),
        }
        let stdout = text(rule.get("stdout")).as_bytes().to_vec();
        Ok(Output { code: rule.get("rc").as_i64().unwrap_or(0) as i32, stdout, stderr: Vec::new() })
    }

    fn look_path(&self, _: &str) -> bool {
        false
    }
}

struct Rig {
    system: System,
    root: String,
    log: Arc<Mutex<Vec<Value>>>,
    _dir: tempfile::TempDir,
}

fn rig(spec: &Value) -> Rig {
    let dir = tempfile::tempdir().unwrap();
    let root = dir.path().to_str().unwrap().to_string();
    let write = |name: &str, data: &[u8]| {
        let path = dir.path().join(name);
        std::fs::create_dir_all(path.parent().unwrap()).unwrap();
        std::fs::write(path, data).unwrap();
    };
    for (name, size) in spec.get("files").as_dict().into_iter().flatten() {
        write(name, &vec![b'x'; size.as_i64().unwrap() as usize]);
    }
    for name in strings(spec.get("dirs")) {
        std::fs::create_dir_all(dir.path().join(name)).unwrap();
    }
    if let Some(release) = spec.get("osrel").as_str() {
        write("os-release", release.as_bytes());
    }
    let log = Arc::new(Mutex::new(Vec::new()));
    let runner = Fake { root: root.clone(), rules: list(spec.get("runs")).to_vec(), log: log.clone() };
    let mut system = System::new();
    system.plugins = asm_sonarrt::Plugins::new(dir.path().join("home"), Arc::new(runner));
    let env = spec.get("env").clone();
    let r = root.clone();
    system.plugins.lookup = Arc::new(move |k| env.get(k).as_str().map(|v| v.replace("<ROOT>", &r)));
    let which = strings(spec.get("which"));
    system.plugins.which = Arc::new(move |n| which.iter().any(|w| w == n).then(|| format!("/usr/bin/{n}")));
    system.plugins.system_dirs =
        asm_sonarrt::LADSPA_DIRS.iter().map(|d| format!("{root}/lad{d}")).collect();
    system.plugins.docker_marker = dir.path().join("dockerenv");
    system.os_release = dir.path().join("os-release");
    system.uid = 987654;
    system.init = OnceLock::from(if text(spec.get("init")) == "dinit" { Init::Dinit } else { Init::Systemd });
    system.clips_enabled = if spec.get("clips").truthy() { || true } else { || false };
    let udev = spec.get("udev");
    system.udev_rules_valid = if udev.is_null() || udev.as_bool() == Some(true) { || true } else { || false };
    system.fetch = Arc::new(|_, _, _| panic!("no network in tests"));
    system.openh264_encodes = || true;
    system.lib_dirs = vec![dir.path().join("lib")];
    Rig { system, root, log, _dir: dir }
}

fn spec(json: &str) -> Value {
    Value::loads(json).unwrap()
}

fn find(name: &str) -> &'static Check {
    CHECKS.iter().chain(&CLIP_CHECKS).find(|c| c.name == name).unwrap()
}

#[test]
fn distributions() {
    for case in list(parity().get("distro")).iter().filter(|c| !double_quoted(c)) {
        let distro = rig(&dict! {"osrel" => case.get("osrel").clone()}.into()).system.detect_distro();
        assert_eq!(distro, text(case.get("distro")), "{}", case.dumps());
        let manager = PackageManager::of(&distro).map(|m| match m {
            PackageManager::Dnf => "dnf",
            PackageManager::Apt => "apt",
            PackageManager::Pacman => "pacman",
            PackageManager::Zypper => "zypper",
        });
        assert_eq!(manager, case.get("pkgmgr").as_str());
    }
}

#[test]
fn checks_and_their_commands() {
    for case in list(parity().get("commands")).iter().filter(|c| !double_quoted(c.get("spec"))) {
        let rig = rig(case.get("spec"));
        for (checks, recorded) in [(&CHECKS[..], "checks"), (&CLIP_CHECKS[..], "clips")] {
            let recorded = list(case.get(recorded)).iter().filter(|c| !python_only(text(c.get("name"))));
            let got: Vec<_> = checks
                .iter()
                .map(|c| {
                    Value::Dict(dict! {
                        "name" => c.name, "severity" => c.severity.as_str(), "feature" => c.feature,
                        "scope" => c.scope.as_str(), "user_action" => c.user_action,
                        "install" => rig.system.install_command_for(c),
                    })
                    .dumps()
                })
                .collect();
            let want: Vec<_> = recorded
                .map(|c| {
                    let mut c = c.as_dict().unwrap().clone();
                    c.shift_remove("remove");
                    Value::Dict(c).dumps()
                })
                .collect();
            assert_eq!(got, want);
        }
    }
}

#[test]
fn whole_systems() {
    let compare = |what: &str, got: Value, want: Value| assert_eq!(got.dumps(), want.dumps(), "{what}");
    for case in list(parity().get("systems")) {
        let name = text(case.get("name"));
        let rig = rig(case.get("spec"));
        let system = &rig.system;
        let first = system.run_all_checks();
        for (results, key) in [(first.clone(), "results"), (system.run_all_checks(), "results2")] {
            let got = results.iter().map(|r| Value::Dict(dict! {"name" => r.check.name, "ok" => r.ok}));
            let want = list(case.get(key)).iter().filter(|r| !python_only(text(r.get("name"))));
            compare(name, Value::List(got.collect()), Value::List(want.cloned().collect()));
        }
        let floors = [
            (Severity::Degraded, "failing"),
            (Severity::Optional, "failing_optional"),
            (Severity::Blocking, "failing_blocking"),
        ];
        for (least, key) in floors {
            let got: Vec<_> = failing(&first, least).iter().map(|r| r.check.name).collect();
            let want: Vec<_> = strings(case.get(key)).into_iter().filter(|n| !python_only(n)).collect();
            assert_eq!(got, want, "{name} {key}");
        }
        for (pattern, want) in case.get("finds").as_dict().unwrap() {
            let got = system.plugins.find_ladspa_plugin(pattern).map(|p| p.replace(&rig.root, "<ROOT>"));
            assert_eq!(got.as_deref(), want.as_str(), "{name} {pattern}");
        }
        let best = system.plugins.find_best_deep_filter().map(|p| p.replace(&rig.root, "<ROOT>"));
        assert_eq!(best.as_deref(), case.get("best_deepfilter").as_str(), "{name}");
        let helpers = dict! {
            "in_container" => system.running_in_container(),
            "host_exec" => system.plugins.host_exec(),
            "host_distro" => system.host_distro(),
            "host_is_immutable" => system.host_is_immutable(),
            "container_env" => system.plugins.container_env().unwrap_or("native".into()),
        };
        compare(name, helpers.into(), case.get("helpers").clone());
        let events = list(case.get("events")).iter().filter(|e| !e.dumps().contains("apt-cache"));
        compare(name, Value::List(rig.log.lock().unwrap().clone()), Value::List(events.cloned().collect()));
    }
}

/// Records what an [`Installer`] does to the dialog.
#[derive(Default)]
struct Recorder {
    events: Mutex<Vec<Value>>,
    outcomes: Mutex<Vec<Value>>,
}

impl Recorder {
    fn add(&self, event: Vec<Value>) {
        self.events.lock().unwrap().push(Value::List(event));
    }
}

impl Dialog for Recorder {
    fn status(&self, parts: Vec<Msg>) {
        let show = |m: &Msg| match m {
            Msg::Text(text) => text.clone(),
            Msg::Key("sysdeps_no_path_for", args) => format!("no_path_for[{}]", args[0].1),
            Msg::Key("sysdeps_immutable_blocked", args) => format!("immutable_blocked[{}|{}]", args[0].1, args[1].1),
            Msg::Key(key, _) | Msg::Count(key, _) => key.to_string(),
        };
        self.add(vec!["status".into(), parts.iter().map(show).collect::<Vec<_>>().join(" ").into()]);
    }
    fn busy(&self, busy: bool) {
        self.add(vec!["busy".into(), busy.into()]);
    }
    fn elevate(&self, argv: &[String]) -> (String, i32) {
        self.add(vec!["elevate".into(), argv.to_vec().into()]);
        let mut outcomes = self.outcomes.lock().unwrap();
        if outcomes.is_empty() {
            return (String::new(), 0);
        }
        let outcome = outcomes.remove(0);
        let [code, output] = list(&outcome) else { panic!("{}", outcome.dumps()) };
        (text(output).into(), code.as_i64().unwrap() as i32)
    }
    fn user(&self, commands: &[Vec<String>]) {
        self.add(vec!["user".into(), commands.to_vec().into()]);
    }
    fn refresh(&self) {
        self.add(vec!["refresh".into()]);
    }
}

fn install(rig: &Rig, action: &str, fails: &[String], outcomes: &[Value]) -> Vec<String> {
    let dialog = Recorder { outcomes: Mutex::new(outcomes.to_vec()), ..Recorder::default() };
    let host = rig.system.host_distro();
    let installer = Installer { system: &rig.system, host_distro: host.as_deref(), dialog: &dialog };
    let ok = |check: &'static Check| CheckResult { check, ok: !fails.iter().any(|f| f == check.name) };
    match action.strip_prefix("one:") {
        Some(name) => installer.install_one(find(name)),
        None => installer.install_all(&CHECKS.iter().chain(&CLIP_CHECKS).map(ok).collect::<Vec<_>>()),
    }
    let events = dialog.events.lock().unwrap();
    events.iter().map(Value::dumps).collect()
}

#[test]
fn installations() {
    let mut compared = 0;
    for case in list(parity().get("flows")) {
        let fails = strings(case.get("fails"));
        // Fixed here, see the tests below.
        let dinit = text(case.get("spec").get("init")) == "dinit";
        let stuck = case.get("events").dumps().contains("elevate") && case.get("events").dumps().contains("no_host");
        if fails.iter().any(|f| python_only(f)) || dinit || stuck {
            continue;
        }
        let got = install(&rig(case.get("spec")), text(case.get("action")), &fails, list(case.get("outcomes")));
        let want: Vec<_> = list(case.get("events")).iter().map(Value::dumps).collect();
        assert_eq!(got, want, "{}", case.dumps());
        compared += 1;
    }
    assert_eq!(compared, 19);
}

const SWH: &str = "LADSPA SWH plugins (plate_1423 / sc4m_1916 / gate_1410)";

#[test]
fn the_users_dinit_services_are_not_restarted_as_root() {
    let rig = rig(&spec(r#"{"osrel": "ID=artix\n", "which": ["pkexec"], "init": "dinit"}"#));
    let events = install(&rig, "one:pipewire-pulse running", &[], &[]).join(" ");
    assert!(events.contains(r#"["user", [["sh", "-c", "dinitctl restart"#), "{events}");
    assert!(!events.contains("elevate"));
    let all = install(&rig, "all", &["pipewire-pulse running".into(), SWH.into()], &[]).join(" ");
    assert!(all.contains(r#"["elevate", ["pkexec", "pacman", "-S", "--noconfirm", "swh-plugins"]]"#), "{all}");
    assert!(all.contains(r#"["user", [["sh", "-c", "dinitctl restart"#), "{all}");
}

#[test]
fn the_dialog_does_not_stay_busy_when_the_host_is_out_of_reach() {
    let rig = rig(&spec(r#"{"osrel": "ID=debian\n", "env": {"CONTAINER_ID": "deb"}}"#));
    let events = install(&rig, "all", &[SWH.into(), "pkexec (polkit)".into()], &[]);
    let end = [r#"["status", "sysdeps_container_no_host"]"#, r#"["busy", false]"#, r#"["refresh"]"#];
    assert_eq!(events[events.len() - 3..], end);
}

#[test]
fn every_gstreamer_package_is_installed() {
    let rig = rig(&spec(r#"{"osrel": "ID=arch\n", "which": ["pkexec"]}"#));
    let events = install(&rig, "all", &["GStreamer: encoding and muxing".into()], &[]).join(" ");
    let want = r#""gst-plugins-base", "gst-plugins-good", "gst-plugins-bad-libs", "gst-plugins-ugly"]"#;
    assert!(events.contains(want), "{events}");
}

#[test]
fn the_dialog_on_a_plain_system() {
    let rig = rig(&spec(
        r#"{"osrel": "ID=fedora\n", "which": ["pactl", "pkexec"], "env": {"DBUS_SESSION_BUS_ADDRESS": "x"}}"#,
    ));
    let (view, _) = rig.system.refresh(None);
    assert_eq!(view.sub, Msg::Key("sysdeps_sub", vec![("distro", "fedora".into())]));
    assert_eq!(view.status, Msg::Count("issue_count", view.rows.len()));
    assert!(view.install_all_enabled);
    assert!(view.rows.is_sorted_by_key(|r| std::cmp::Reverse(r.check.severity)));
    let json = view.to_value();
    let row = |name: &str| list(json.get("rows")).iter().find(|r| text(r.get("name")) == name).unwrap().dumps();
    assert_eq!(
        row("HRIR file (EAC_Default.wav)"),
        r#"{"name": "HRIR file (EAC_Default.wav)", "severity": "blocking", "feature": "Spatial Audio (HeSuVi convolution)", "scope": "container", "argv": ["asm-setup"], "copy_line": "asm-setup", "copy_enabled": true, "action": "run"}"#
    );
    assert!(row(SWH).contains(r#""copy_line": "sudo dnf install -y ladspa-swh-plugins""#));
    let marker = skip_marker_path(&rig.system.plugins.home);
    assert!(rig.system.should_show_dialog(&marker, "1.2.3"));
    write_skip_marker(&marker, "1.2.3").unwrap();
    assert!(!rig.system.should_show_dialog(&marker, "1.2.3"));
}

#[test]
fn rows_for_an_immutable_host() {
    let rig = rig(&spec(
        r#"{"osrel": "ID=arch\n", "which": ["distrobox-host-exec"], "env": {"CONTAINER_ID": "arch"}, "runs": [
            {"prefix": ["/usr/bin/distrobox-host-exec", "cat"], "stdout": "ID=bazzite\n"},
            {"prefix": ["/usr/bin/distrobox-host-exec", "sh", "-c", "test -e"]}]}"#,
    ));
    let host = rig.system.host_distro();
    assert_eq!(host.as_deref(), Some("bazzite"));
    let (view, _) = rig.system.refresh(host.as_deref());
    let row = |name| view.rows.iter().find(|r| r.check.name == name).unwrap();
    let pkexec = row("pkexec (polkit)");
    assert!(pkexec.argv.is_none() && pkexec.immutable_script == Some("bazzite.sh"));
    assert!(pkexec.copy_line.as_ref().unwrap().ends_with("/main/scripts/distrobox/bazzite.sh)"));
    assert_eq!(row(SWH).copy_line.as_deref(), Some("sudo pacman -S --noconfirm swh-plugins"));
    let args = vec![("container_distro", "arch".into()), ("host_distro", "bazzite".into())];
    assert_eq!(view.sub, Msg::Key("sysdeps_sub_container", args));
    assert!(matches!(rig.system.refresh(None).0.sub, Msg::Key("sysdeps_sub_container_unknown_host", _)));
}

#[test]
fn the_deep_filter_plugin_is_downloaded_once() {
    let mut rig = rig(&spec("{}"));
    let Some((url, name)) = rig.system.deep_filter_asset() else { return };
    assert!(url.ends_with(&format!("/v0.5.6/{name}")));
    rig.system.fetch = Arc::new(|_, _, _| Ok(b"<html>nope</html>".to_vec()));
    assert!(rig.system.ensure_deep_filter().is_err());
    rig.system.fetch = Arc::new(|_, headers, _| {
        assert_eq!(headers, [("User-Agent", "arctis-sound-manager")]);
        Ok([b"\x7fELF".to_vec(), vec![0; 200_000]].concat())
    });
    let path = rig.system.plugins.home.join(".ladspa").join(&name);
    assert_eq!(rig.system.ensure_deep_filter().map(PathBuf::from), Ok(path));
    rig.system.fetch = Arc::new(|_, _, _| panic!("downloaded again"));
    assert!(rig.system.ensure_deep_filter().is_ok());
    std::fs::create_dir_all(&rig.system.lib_dirs[0]).unwrap();
    std::fs::write(rig.system.lib_dirs[0].join("ld-musl-x86_64.so.1"), "").unwrap();
    assert!(rig.system.deep_filter_asset().is_none());
}
