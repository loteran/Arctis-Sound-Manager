use super::*;
use std::collections::HashMap;
use std::sync::Mutex;

fn parity() -> Value {
    let path = concat!(env!("CARGO_MANIFEST_DIR"), "/../../../go/internal/updatecheck/testdata/parity.json");
    Value::loads(&std::fs::read_to_string(path).unwrap()).unwrap()
}

fn list(v: &Value) -> &[Value] {
    v.as_list().unwrap()
}

/// Answers commands as recorded, and records them: `[argv, timeout]`.
struct Fake {
    responses: Value,
    calls: Mutex<Vec<Value>>,
}

impl Runner for Fake {
    fn run(&self, cmd: &Cmd) -> Result<Output, RunError> {
        let timeout = cmd.timeout.map(|t| t.as_secs_f64() as i64);
        self.calls.lock().unwrap().push(vec![Value::from(cmd.argv.clone()), timeout.into()].into());
        match self.responses.get(&cmd.argv.join(" ")) {
            Value::List(r) => Ok(Output {
                code: r[0].as_i64().unwrap() as i32,
                stdout: r[1].as_str().unwrap().into(),
                stderr: Vec::new(),
            }),
            r if r.as_str() == Some("timeout") => Err(RunError::Timeout(cmd.argv[0].clone())),
            _ => Err(RunError::NotFound(cmd.argv[0].clone())),
        }
    }
}

struct FixedClock(f64);
impl Clock for FixedClock {
    fn monotonic(&self) -> f64 {
        self.0
    }
    fn sleep(&self, _: f64) {}
    fn wall(&self) -> f64 {
        self.0
    }
}

/// 2026-05-04T12:00:00.123456
const NOW: f64 = 1777896000.123456;

fn github(kind: &str) -> HashMap<String, String> {
    let release = |tag: &str, wheel: bool, draft: bool| {
        let asset = |name: String, url: String| dict! {"name" => name, "browser_download_url" => url};
        let assets = if wheel {
            vec![
                asset("other.tar.gz".into(), "u0".into()),
                asset(format!("arctis_sound_manager-{tag}-py3-none-any.whl"), format!("https://w/{tag}.whl")),
            ]
        } else {
            vec![]
        };
        let url = format!("https://github.com/x/releases/tag/{tag}");
        dict! {"tag_name" => tag, "html_url" => url, "draft" => draft, "assets" => assets}
    };
    let (latest, all) = match kind {
        "ok" => (release("v1.8.0", true, false), vec![release("v1.9.0b", true, true), release("v1.8.1b", true, false)]),
        "old" => (release("v1.0.0", false, false), vec![release("v0.1", true, true)]),
        _ => return HashMap::new(),
    };
    let url = "https://api.github.com/repos/loteran/Arctis-Sound-Manager/releases";
    [
        (format!("{url}/latest"), Value::from(latest).dumps()),
        (format!("{url}?per_page=5"), Value::from(all).dumps()),
    ]
    .into()
}

fn checker(runner: Arc<Fake>, programs: &Value, cache_file: PathBuf, fetch: Fetch) -> Checker {
    let programs = programs.clone();
    Checker {
        runner,
        which: Arc::new(move |n| {
            list(&programs).iter().any(|p| p.as_str() == Some(n)).then(|| format!("/usr/bin/{n}"))
        }),
        fetch,
        clock: Arc::new(FixedClock(NOW)),
        module_path: "/fake/site/arctis_sound_manager/update_checker.py".into(),
        cache_file,
        root: "/nonexistent".into(),
    }
}

#[test]
fn versions() {
    let data = parity();
    for row in list(data.get("gt")) {
        let row = list(row);
        let (a, b) = (row[0].as_str().unwrap(), row[1].as_str().unwrap());
        assert_eq!(Some(version_gt(a, b)), row[2].as_bool(), "{a} > {b}");
    }
    for row in list(data.get("norm")) {
        let row = list(row);
        assert_eq!(Some(normalize_pkg_version(row[0].as_str().unwrap()).as_str()), row[1].as_str());
    }
}

#[test]
fn replays_the_recorded_systems() {
    let data = parity();
    let methods = [Method::Rpm, Method::Pacman, Method::Apt, Method::Pipx, Method::Pip];
    for case in list(data.get("cases")) {
        let name = case.get("system").as_str().unwrap();
        let fake = Arc::new(Fake { responses: case.get("responses").clone(), calls: Mutex::default() });
        let none: Fetch = Arc::new(|_, _, _| Err("network down".into()));
        let c = checker(fake.clone(), case.get("which"), PathBuf::new(), none);

        let found: Vec<_> = c.detect_all_install_methods().into_iter().map(Method::as_str).collect();
        assert_eq!(Value::from(found).dumps(), case.get("methods").dumps(), "{name}");

        for method in methods {
            let want = case.get("per_method").get(method.as_str());
            let what = format!("{name}/{}", method.as_str());
            if want.is_null() {
                continue;
            }
            fake.calls.lock().unwrap().clear();
            assert_eq!(c.installed_package_name(method).as_deref(), want.get("pkg").as_str(), "{what}");
            assert_eq!(c.package_manager_command(method).as_deref(), want.get("cmd").as_str(), "{what}");
            let version = want.get("repo_version").as_str().filter(|v| !v.is_empty());
            // The recording has the calls of a function not ported in between.
            let before: Vec<_> = std::mem::take(&mut *fake.calls.lock().unwrap());
            assert_eq!(c.repo_available_version(method).as_deref(), version, "{what}");
            let after: Vec<_> = std::mem::take(&mut *fake.calls.lock().unwrap());
            let calls = want.get("calls").as_list().unwrap_or_default();
            let dumps = |l: &[Value]| Value::from(l.to_vec()).dumps().replace(".0]", "]");
            assert_eq!(dumps(&before), dumps(&calls[..before.len()]), "{what}");
            assert_eq!(dumps(&after), dumps(&calls[calls.len() - after.len()..]), "{what}");
        }

        let terminal = build_terminal_cmd(&c.which, "sudo pacman -Syu x && asm-setup");
        assert_eq!(Value::from(terminal).dumps(), case.get("terminal").dumps(), "{name}");

        for (i, check) in list(case.get("checks")).iter().enumerate() {
            let what = format!("{name}, check {i}: {}", check.dumps());
            let dir = tempfile::tempdir().unwrap();
            let cache_file = dir.path().join("cache");
            match check.get("cache") {
                Value::Null => {}
                Value::Str(s) => std::fs::write(&cache_file, s).unwrap(),
                cache => std::fs::write(&cache_file, cache.dumps()).unwrap(),
            }
            let (pages, urls) = (github(check.get("github").as_str().unwrap()), Arc::new(Mutex::new(vec![])));
            let seen = urls.clone();
            let fetch: Fetch = Arc::new(move |url, headers, timeout| {
                let headers: asm_base::Dict = headers.iter().map(|(k, v)| (k.to_string(), (*v).into())).collect();
                seen.lock().unwrap().push(Value::from(vec![url.into(), headers.into(), Value::from(timeout as i64)]));
                pages.get(url).map(|b| b.clone().into_bytes()).ok_or("network down".into())
            });
            let c = checker(fake.clone(), case.get("which"), cache_file.clone(), fetch);
            let got = c.check(check.get("current").as_str().unwrap(), check.get("force").truthy());
            let got = got.map_or([const { String::new() }; 3], |o| [o.version, o.url, o.wheel_url]);
            assert_eq!(Value::from(got.to_vec()).dumps(), check.get("result").dumps(), "{what}");
            assert_eq!(Value::from(urls.lock().unwrap().clone()).dumps(), check.get("urls").dumps(), "{what}");
            let after = std::fs::read_to_string(&cache_file).ok();
            assert_eq!(after.as_deref(), check.get("cache_after").as_str(), "{what}");
        }
    }
}

/// With the clock set back since, the answer would never have been asked for
/// again.
#[test]
fn a_cache_from_the_future_is_not_used() {
    let dir = tempfile::tempdir().unwrap();
    let cache_file = dir.path().join("cache");
    let cache = r#"{"last_check": "2031-01-01T00:00:00+00:00", "latest_version": "9.9.9", "release_url": "u"}"#;
    std::fs::write(&cache_file, cache).unwrap();
    let fake = Arc::new(Fake { responses: Value::Null, calls: Mutex::default() });
    let pages = github("ok");
    let fetch: Fetch = Arc::new(move |url, _, _| Ok(pages[url].clone().into_bytes()));
    let c = checker(fake, &Vec::<Value>::new().into(), cache_file, fetch);
    assert_eq!(c.check("1.0.0", false).unwrap().version, "1.8.0");
}

#[test]
fn installs_a_wheel() {
    /// A pip that wants to see the file, and fails when told to.
    struct Pip {
        code: i32,
        argv: Mutex<Vec<String>>,
    }
    impl Runner for Pip {
        fn run(&self, cmd: &Cmd) -> Result<Output, RunError> {
            assert_eq!(std::fs::read(cmd.argv.last().unwrap()).unwrap(), b"a wheel");
            *self.argv.lock().unwrap() = cmd.argv.clone();
            Ok(Output { code: self.code, stdout: vec![], stderr: b"warning\nno space left\n".to_vec() })
        }
    }
    let dir = tempfile::tempdir().unwrap();
    let cache_file = dir.path().join("cache");
    std::fs::write(&cache_file, "{}").unwrap();
    for (code, result) in [(1, Err("no space left".to_string())), (0, Ok(()))] {
        let pip = Arc::new(Pip { code, argv: Mutex::default() });
        let c = Checker {
            runner: pip.clone(),
            which: Arc::new(|n| (n == "pip3").then(|| "/usr/bin/pip3".into())),
            fetch: Arc::new(|_, _, _| Ok(b"a wheel".to_vec())),
            clock: Arc::new(FixedClock(NOW)),
            module_path: PathBuf::new(),
            cache_file: cache_file.clone(),
            root: PathBuf::new(),
        };
        assert_eq!(c.install_wheel("https://w/x/asm-1.whl"), result);
        assert_eq!(cache_file.exists(), code != 0);
        let argv = pip.argv.lock().unwrap();
        assert_eq!(argv[..4], ["/usr/bin/pip3", "install", "--user", "--force-reinstall"]);
        assert!(argv[4].ends_with("/asm-1.whl") && !std::path::Path::new(&argv[4]).exists());
    }
}

/// 1.7.0 from the PPA, on 2026-05-04; the release 1.8.0 is ten days old.
struct Ubuntu {
    dir: tempfile::TempDir,
    os_release: &'static str,
    csv: &'static str,
    published: &'static str,
    /// None: there is no network.
    ppa: Option<Result<&'static str, &'static str>>,
}

impl Ubuntu {
    fn new(os_release: &'static str) -> Ubuntu {
        const CSV: &str = "version,codename,series,created,release,eol,eol-server\n\
            24.04 LTS,Noble Numbat,noble,2023-10-26,2024-04-25,2029-05-31,2029-05-31\n\
            25.04,Plucky Puffin,plucky,2024-10-10,2025-04-17,2026-01-15\n";
        let ppa = Some(Ok("Package: other\nVersion: 9.9.9-1\n\nPackage: arctis-sound-manager\n\
            Version: 1.6.0-1~noble1\n\nPackage: arctis-sound-manager\nVersion: 1.7.0-1~noble1\n"));
        Ubuntu { dir: tempfile::tempdir().unwrap(), os_release, csv: CSV, published: "2026-04-24T12:00:00Z", ppa }
    }

    fn checker(&self) -> Checker {
        let root = self.dir.path();
        std::fs::create_dir_all(root.join("etc")).unwrap();
        std::fs::create_dir_all(root.join("usr/share/distro-info")).unwrap();
        std::fs::write(root.join("etc/os-release"), self.os_release).unwrap();
        std::fs::write(root.join("usr/share/distro-info/ubuntu.csv"), self.csv).unwrap();
        let responses = dict! {
            "dpkg -s arctis-sound-manager" => Value::List(vec![0.into(), "".into()]),
            "apt-cache policy arctis-sound-manager" => Value::List(vec![0.into(), "  Candidate: 1.7.0-1~noble1\n".into()]),
        };
        let fake = Arc::new(Fake { responses: responses.into(), calls: Mutex::default() });
        let (published, ppa) = (self.published, self.ppa);
        let fetch: Fetch = Arc::new(move |url, _, _| {
            if url.starts_with("https://api.github.com/") {
                let release = dict! {
                    "tag_name" => "v1.8.0", "html_url" => "u", "published_at" => published,
                };
                return Ok(Value::from(release).dumps().into_bytes());
            }
            assert!(url.ends_with("/dists/noble/main/binary-amd64/Packages.gz"), "{url}");
            let mut packed = flate2::write::GzEncoder::new(Vec::new(), Default::default());
            std::io::Write::write_all(&mut packed, ppa.ok_or("offline")??.as_bytes()).unwrap();
            Ok(packed.finish().unwrap())
        });
        let none = Vec::<Value>::new().into();
        Checker { root: root.into(), ..checker(fake, &none, root.join("cache"), fetch) }
    }

    /// The version offered, and the release that is said to be stuck.
    fn check(&self) -> (Option<String>, Option<String>) {
        let c = self.checker();
        let offer = c.check("1.7.0", false).map(|o| o.version);
        let stuck = c.ppa_stuck_now();
        let command = c.package_manager_command(Method::Apt).unwrap();
        assert_eq!(command.contains("_all"), stuck.is_some(), "{command}");
        assert_eq!(command.contains("apt upgrade"), stuck.is_none(), "{command}");
        (offer, stuck.map(|s| s.series))
    }
}

const NOBLE: &str = "ID=ubuntu\nVERSION_CODENAME=noble\n";

#[test]
fn an_ubuntu_past_its_end_of_life() {
    let plucky = Ubuntu::new("ID=ubuntu\nVERSION_CODENAME=plucky\nUBUNTU_CODENAME=plucky\n");
    assert_eq!(plucky.check(), (Some("1.8.0".into()), Some("Ubuntu 25.04".into())));
    let mint = "ID=linuxmint\nID_LIKE=\"ubuntu debian\"\nVERSION_CODENAME=xia\nUBUNTU_CODENAME=plucky\n";
    assert_eq!(Ubuntu::new(mint).check().1.as_deref(), Some("Ubuntu 25.04"));
}

#[test]
fn a_ppa_left_behind() {
    let stuck = (Some("1.8.0".to_string()), Some("Ubuntu 24.04".to_string()));
    let fine = (None, None);
    assert_eq!(Ubuntu::new(NOBLE).check(), stuck);
    assert_eq!(Ubuntu { ppa: Some(Err(NOT_FOUND)), ..Ubuntu::new(NOBLE) }.check(), stuck);
    let unnamed = Ubuntu { csv: "", ..Ubuntu::new(NOBLE) };
    assert_eq!(unnamed.check().1.as_deref(), Some("Ubuntu noble"));

    let built = "Package: arctis-sound-manager\nVersion: 1.8.0-1~noble1\n";
    assert_eq!(Ubuntu { ppa: Some(Ok(built)), ..Ubuntu::new(NOBLE) }.check(), fine);
    // Its build may take some days, and no answer says nothing.
    assert_eq!(Ubuntu { published: "2026-05-02T12:00:00Z", ..Ubuntu::new(NOBLE) }.check(), fine);
    assert_eq!(Ubuntu { ppa: None, ..Ubuntu::new(NOBLE) }.check(), fine);
    assert_eq!(Ubuntu { ppa: Some(Err("500")), ..Ubuntu::new(NOBLE) }.check(), fine);
    assert_eq!(Ubuntu::new("ID=debian\nVERSION_CODENAME=bookworm\n").check(), fine);
}
