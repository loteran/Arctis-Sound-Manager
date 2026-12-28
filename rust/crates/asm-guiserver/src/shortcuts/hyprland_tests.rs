use super::*;
use crate::testing::FakeRunner;
use asm_base::{Dict, Output, dict};
use std::io::Write;
use std::os::unix::net::UnixListener;
use std::sync::mpsc::Receiver;

fn bind(key: &str, code: i64, mods: i64, more: Dict) -> Value {
    let mut b = dict! {"key" => key, "keycode" => code, "modmask" => mods};
    b.extend(more);
    b.into()
}

fn keys(all: &[(&str, &str)]) -> Keys {
    all.iter().map(|(ch, key)| (ch.to_string(), key.to_string())).collect()
}

fn conflicting(wanted: &[(&str, &str)], binds: &[Value]) -> Vec<String> {
    // Hyprland's own default.
    conflicts(&keys(wanted), binds, || Ok(Value::List(vec![Dict::new().into()]))).unwrap()
}

/// Names and codes that can be one key, as the Python version has them.
#[test]
fn a_key_in_use_is_not_taken() {
    let has_xkb = keymap::canonical("Page_Up") == "prior";
    for (wanted, key, code, mods) in [
        ("F16", "", 194, 0),
        ("F16", "XF86Launch7", 0, 0),
        ("Launch (7)", "F16", 0, 0),
        ("F20", "XF86AudioMicMute", 0, 0),
        ("Ctrl+F8", "F8", 0, 4),
        ("Ctrl+F8", "", 74, 4),
        ("Ctrl+Space", "", 65, 4),
        ("Ctrl+PgUp", "Page_Up", 0, 4),
        ("Alt+PgDown", "Page_Down", 0, 8),
        ("F11", "L1", 0, 0),
        ("Ctrl+G", "U0067", 0, 4),
        ("Launch (7)", "XF86_Launch7", 0, 0),
        ("Ctrl+G", "", 42, 4),
        ("Ctrl+Right", "", 114, 4),
        ("Touchpad Toggle", "", 199, 0),
        ("Microphone Mute", "F20", 0, 0),
        ("Microphone Mute", "", 256, 0),
        ("Tools", "", 179, 0),
        ("Meta+K", "k", 0, 64),
        ("Alt+F", "F", 0, 8),
    ] {
        if has_xkb {
            assert_eq!(conflicting(&[("micro", wanted)], &[bind(key, code, mods, dict! {})]), ["micro"], "{wanted}");
        }
    }
    let modifiers_count = bind("", 194, 0, dict! {"ignore_mods" => false});
    assert!(conflicting(&[("game", "Ctrl+F16")], &[modifiers_count]).is_empty());
    assert_eq!(conflicting(&[("game", "Ctrl+F16")], &[bind("", 194, 0, dict! {})]), ["game"]);
    assert_eq!(conflicting(&[("micro", "F16"), ("game", "Launch (7)")], &[]), ["game"]);
    let ours = dict! {"description" => "Arctis Sound Manager / cycle-micro", "dispatcher" => DISPATCHER};
    assert!(conflicting(&[("micro", "F16")], &[bind("", 194, 0, ours)]).is_empty());
}

struct Desktop {
    _dir: tempfile::TempDir,
    runner: Arc<FakeRunner>,
    listener: UnixListener,
    hyprland: Hyprland,
    told: Receiver<Told>,
    marker: PathBuf,
}

/// A Hyprland that has the binding `code:194` when `taken` says so.
fn desktop(taken: Arc<Mutex<bool>>) -> Desktop {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join(".socket2.sock");
    let listener = UnixListener::bind(&path).unwrap();
    let runner = Arc::new(FakeRunner::default());
    let ours = Arc::<Mutex<Vec<Value>>>::default();
    let said = |text: String| Ok(Output { code: 0, stdout: text.into(), stderr: vec![] });
    runner.answer("hyprctl eval", {
        let ours = ours.clone();
        move |cmd| {
            let made = cmd.argv[2].split("description=\"").skip(1).map(|d| d.split('"').next().unwrap());
            let row = |d: &str| bind("x", 0, 0, dict! {"description" => d, "dispatcher" => DISPATCHER});
            *lock(&ours) = made.map(row).collect();
            said("ok".into())
        }
    });
    runner.answer("hyprctl -j binds", move |_| {
        let mut all = lock(&ours).clone();
        all.extend(lock(&taken).then(|| bind("", 194, 0, dict! {})));
        said(Value::List(all).dumps())
    });
    let (tx, told) = channel();
    let hyprland = Hyprland::start(path, runner.clone(), move |t| drop(tx.send(t))).unwrap();
    let marker = dir.path().join("asm-device-shortcuts.lock");
    Desktop { _dir: dir, runner, listener, hyprland, told, marker }
}

impl Desktop {
    #[track_caller]
    fn told(&self) -> String {
        match self.told.recv_timeout(Duration::from_secs(5)).unwrap() {
            Told::Pressed(ch) => format!("pressed {ch}"),
            Told::Busy(key) => format!("busy {key}"),
            Told::Failed => "failed".into(),
            Told::Changed => "changed".into(),
        }
    }
}

#[test]
fn bindings_follow_the_desktop() {
    let taken = Arc::new(Mutex::new(false));
    let d = desktop(taken.clone());
    // Nobody who does not use it has anything to do with Hyprland.
    d.hyprland.apply(Keys::new(), false);
    assert!(d.runner.commands().is_empty());

    let wanted = keys(&[("micro", "F16"), ("game", "Ctrl+Shift+F8")]);
    assert_eq!(d.hyprland.check(&wanted), None);
    d.runner.commands();
    d.hyprland.apply(wanted.clone(), false);
    assert_eq!(d.told(), "changed");
    assert_eq!(d.hyprland.active(), wanted);
    assert!(d.marker.exists());
    let lua = d.runner.commands().into_iter().find(|c| c.starts_with("hyprctl eval")).unwrap();
    assert!(lua.contains(r#"_G.__asm_cycles.micro = hl.bind("code:194", hl.dsp.event("asm-cycle-micro")"#), "{lua}");
    assert!(lua.contains(r#"hl.bind("CTRL + SHIFT + F8""#) && !lua.contains("hl.unbind"), "{lua}");
    d.hyprland.apply(wanted.clone(), false);
    assert!(d.runner.commands().is_empty());

    let (mut socket, _) = d.listener.accept().unwrap();
    socket.write_all(b"custom>>asm-cycle-chat\nworkspace>>2\ncustom>>asm-cycle-game\n").unwrap();
    assert_eq!(d.told(), "pressed game");
    // The new configuration has a binding of its own for one of them.
    *lock(&taken) = true;
    socket.write_all(b"configreloaded>>\n").unwrap();
    assert_eq!((d.told(), d.told()), ("busy F16".into(), "changed".into()));
    assert_eq!(d.hyprland.active(), keys(&[("game", "Ctrl+Shift+F8")]));
    assert_eq!(d.hyprland.check(&wanted), Some(("micro".into(), true)));

    // Hyprland closes the connection: bound anew by itself.
    drop(socket);
    assert_eq!(d.told(), "changed");
    let (_socket, _) = d.listener.accept().unwrap();
    assert_eq!((d.told(), d.told()), ("busy F16".into(), "changed".into()));

    d.runner.commands();
    d.hyprland.apply(Keys::new(), false);
    assert_eq!(d.told(), "changed");
    assert!(d.hyprland.active().is_empty() && !d.marker.exists());
    assert!(!d.runner.commands()[0].contains("hl.bind("));
}

#[test]
fn a_hyprland_without_lua() {
    let d = desktop(Arc::default());
    d.runner.on("hyprctl eval", 0, "unknown request");
    let wanted = keys(&[("game", "F16")]);
    assert_eq!(d.hyprland.check(&wanted), Some(("game".into(), false)));
    d.hyprland.apply(wanted.clone(), false);
    assert_eq!((d.told(), d.told()), ("failed".into(), "changed".into()));
    // Left for the next ASM, that removes them although it has no shortcuts.
    assert!(d.hyprland.active().is_empty() && d.marker.exists());
    d.runner.on("hyprctl eval", 0, "ok");
    d.hyprland.apply(Keys::new(), false);
    assert!(!d.marker.exists());
    d.runner.on("hyprctl -j binds", 0, "{");
    assert_eq!(d.hyprland.check(&wanted), Some(("game".into(), false)));
}

/// Nothing but known keys and channels gets into Lua code.
#[test]
fn only_known_names_are_bound() {
    let runner = Arc::new(FakeRunner::default());
    let ctl = Ctl(runner.clone());
    assert!(ctl.replace(&keys(&[("other", "F18")])).is_err());
    assert!(ctl.replace(&keys(&[("game", "F8\"); bogus()")])).is_err());
    assert!(runner.commands().is_empty());
}
