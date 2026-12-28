use super::*;
use asm_base::{Dict, Value};
use std::collections::BTreeMap;
use std::os::unix::fs::PermissionsExt;
use std::path::Path;
use std::sync::Mutex;

#[derive(Clone, Default)]
struct Fake {
    calls: Arc<Mutex<Vec<Vec<String>>>>,
    enabled: Dict,
    dinit: bool,
    systemd_user: bool,
    broken: bool,
}

impl Fake {
    fn call(&self, words: &[&str]) -> bool {
        self.calls.lock().unwrap().push(words.iter().map(|w| w.to_string()).collect());
        !self.broken
    }
    fn is_set(&self, service: &str) -> bool {
        self.enabled.get(service).is_some_and(Value::truthy)
    }
}

impl Services for Fake {
    fn init(&self) -> Init {
        if self.dinit { Init::Dinit } else { Init::Systemd }
    }
    fn systemd_user_available(&self) -> bool {
        self.systemd_user
    }
    fn dinit_enabled(&self, service: &str) -> bool {
        self.is_set(service)
    }
    fn enable(&self, service: &str) -> bool {
        self.call(&["enable", service])
    }
    fn disable(&self, service: &str) -> bool {
        self.call(&["disable", service])
    }
    fn is_enabled(&self, service: &str) -> bool {
        self.call(&["is_enabled", service]);
        self.is_set(service)
    }
    fn daemon_reload(&self) -> bool {
        self.call(&["daemon_reload"])
    }
}

fn autostart(home: &Path, programs: &[&str], env: Dict, fake: &Fake) -> Autostart {
    let programs: Vec<String> = programs.iter().map(|p| p.to_string()).collect();
    let desktop = Desktop {
        home: home.into(),
        which: Arc::new(move |n| programs.iter().any(|p| p == n).then(|| format!("/usr/bin/{n}"))),
        lookup: Arc::new(move |k| env.get(k).and_then(Value::as_str).map(String::from)),
    };
    Autostart { desktop, services: Box::new(fake.clone()), packaged_units: home.join("packaged"), launchd: None }
}

fn put(path: &Path, text: impl AsRef<[u8]>) {
    std::fs::create_dir_all(path.parent().unwrap()).unwrap();
    std::fs::write(path, text).unwrap();
}

fn snapshot(home: &Path) -> BTreeMap<String, String> {
    let (mut out, mut dirs) = (BTreeMap::new(), vec![home.to_path_buf()]);
    while let Some(dir) = dirs.pop() {
        for path in std::fs::read_dir(dir).unwrap().map(|e| e.unwrap().path()) {
            if path.is_dir() {
                dirs.push(path);
                continue;
            }
            let name = path.strip_prefix(home).unwrap().to_str().unwrap().to_string();
            out.insert(name, std::fs::read_to_string(&path).unwrap());
        }
    }
    out
}

fn texts(v: &Value) -> BTreeMap<String, String> {
    let dict = v.as_dict().unwrap().iter();
    dict.map(|(k, v)| (k.clone(), v.as_str().unwrap().into())).collect()
}

fn strs(v: &Value) -> Vec<&str> {
    v.as_list().unwrap_or_default().iter().filter_map(Value::as_str).collect()
}

#[test]
fn replays_the_recorded_cases() {
    let path = concat!(env!("CARGO_MANIFEST_DIR"), "/../../../go/internal/autostart/testdata/parity.json");
    let cases = Value::loads(&std::fs::read_to_string(path).unwrap()).unwrap();
    let cases = cases.as_list().unwrap();
    assert!(cases.len() > 4000);
    for (i, c) in cases.iter().enumerate() {
        let dir = tempfile::tempdir().unwrap();
        for (name, text) in texts(c.get("pre")) {
            put(&dir.path().join(name), text);
        }
        let fake = Fake {
            enabled: c.get("enabled").as_dict().cloned().unwrap_or_default(),
            dinit: c.get("init").as_str() == Some("dinit"),
            systemd_user: c.get("systemd_user").truthy(),
            ..Fake::default()
        };
        let env = c.get("env").as_dict().cloned().unwrap_or_default();
        let a = autostart(dir.path(), &strs(c.get("which")), env, &fake);
        let result = match c.get("op").as_str().unwrap() {
            "enable" => {
                a.set(true);
                None
            }
            "disable" => {
                a.set(false);
                None
            }
            _ => Some(a.enabled()),
        };
        let calls: Vec<Vec<String>> = std::mem::take(&mut *fake.calls.lock().unwrap());
        let want: Vec<Vec<&str>> = c.get("calls").as_list().unwrap_or_default().iter().map(strs).collect();
        assert_eq!(calls, want, "calls of case {i}: {}", c.dumps());
        assert_eq!(snapshot(dir.path()), texts(c.get("files")), "files of case {i}: {}", c.dumps());
        assert_eq!(result, c.get("result").as_bool(), "result of case {i}: {}", c.dumps());
        assert_eq!(Some(a.pick().name()), c.get("backend").as_str(), "backend of case {i}: {}", c.dumps());
    }
}

#[test]
fn the_choice_is_remembered() {
    let dir = tempfile::tempdir().unwrap();
    let on = [("arctis-manager".into(), true.into()), ("arctis-gui".into(), true.into())];
    let fake = Fake { enabled: on.into_iter().collect(), systemd_user: true, ..Fake::default() };
    let a = autostart(dir.path(), &[], Dict::new(), &fake);
    assert!(!a.declined());
    a.choose(false);
    assert!(a.declined());
    for unit in ["arctis-manager", "arctis-gui"] {
        assert!(fake.calls.lock().unwrap().contains(&vec!["disable".to_string(), unit.into()]), "{unit}");
    }
    a.choose(true);
    assert!(!a.declined());
}

/// The user's own config: a link into their dotfiles, with bytes that are
/// not UTF-8, that only they may read.
#[test]
fn the_users_config_is_kept_as_it_is() {
    let dir = tempfile::tempdir().unwrap();
    let real = dir.path().join("dotfiles/hyprland.conf");
    let link = dir.path().join(".config/hypr/hyprland.conf");
    let config = b"# caf\xe9\nmonitor = , preferred\n";
    put(&real, config);
    std::fs::set_permissions(&real, std::fs::Permissions::from_mode(0o600)).unwrap();
    std::fs::create_dir_all(link.parent().unwrap()).unwrap();
    std::os::unix::fs::symlink(&real, &link).unwrap();
    let env = [("HYPRLAND_INSTANCE_SIGNATURE".to_string(), Value::from("x"))].into_iter().collect();
    let a = autostart(dir.path(), &["asm-gui"], env, &Fake::default());

    a.set(true);
    let on = std::fs::read(&real).unwrap();
    assert!(on.starts_with(config));
    assert!(on.ends_with(b"-autostart\nexec-once = /usr/bin/asm-gui --systray\n"));
    a.set(false);
    assert_eq!(std::fs::read(&real).unwrap(), config);
    assert!(link.is_symlink());
    assert_eq!(real.metadata().unwrap().permissions().mode() & 0o777, 0o600);
    assert_eq!(std::fs::read_dir(real.parent().unwrap()).unwrap().count(), 1);
}

/// A config that cannot be read must not be replaced by our line alone.
#[test]
fn an_unreadable_config_is_left_alone() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("config");
    std::fs::create_dir(&path).unwrap();
    assert!(files::add_marked_line(&path, "", "exec = asm-gui").is_err());
    assert!(files::remove_marked_lines(&path).is_err());
    assert!(path.is_dir());
}

#[test]
fn the_old_tray_unit_is_carried_over() {
    let dir = tempfile::tempdir().unwrap();
    let units = dir.path().join(".config/systemd/user");
    let link = units.join("graphical-session.target.wants").join(LEGACY_GUI_SERVICE);
    let broken = Fake { broken: true, ..Fake::default() };
    let old_unit = || {
        put(&units.join(LEGACY_GUI_SERVICE), "[Unit]\n");
        std::fs::create_dir_all(link.parent().unwrap()).unwrap();
        let _ = std::os::unix::fs::symlink(units.join(LEGACY_GUI_SERVICE), &link);
    };
    let migrate = |programs: &[&str], fake: &Fake| {
        autostart(dir.path(), programs, Dict::new(), fake).migrate_legacy_gui_autostart()
    };
    assert!(!migrate(&["asm-gui"], &Fake::default()));

    old_unit();
    assert!(!migrate(&[], &Fake::default()));
    assert!(link.is_symlink());
    // Not enabled under its new name: the old one still starts the tray.
    assert!(!migrate(&["asm-gui"], &broken));
    assert!(link.is_symlink());

    assert!(migrate(&["asm-gui"], &Fake::default()));
    assert!(!link.is_symlink() && !units.join(LEGACY_GUI_SERVICE).exists());
    let unit = std::fs::read_to_string(units.join(GUI_SERVICE)).unwrap();
    assert!(unit.contains("\nExecStart=/usr/bin/asm-gui --systray\n"));
}
