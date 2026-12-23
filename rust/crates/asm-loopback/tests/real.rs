//! The real operating system, with programs that make no sound.

use asm_base::RealClock;
use asm_loopback::*;
use std::os::unix::fs::{PermissionsExt, symlink};
use std::path::Path;
use std::sync::Arc;

/// A /proc-shaped tree: only the first process is an orphan of ours.
#[test]
fn orphans_in_proc() {
    let root = tempfile::tempdir().unwrap();
    let exe = "/nonexistent/asm-test/bin/pw-loopback";
    let add = |pid: &str, cmdline: &str, link: &str| {
        let d = root.path().join(pid);
        std::fs::create_dir(&d).unwrap();
        std::fs::write(d.join("cmdline"), cmdline).unwrap();
        if !link.is_empty() {
            symlink(link, d.join("exe")).unwrap();
        }
    };
    add("10", &format!("{exe}\0--capture-props=node.name=Arctis_Game media.class=Audio/Sink\0"), exe);
    add("11", "pw-loopback\0--capture-props=node.name=Arctis_Game_sink_out\0", exe);
    add("12", "pw-loopback\0--capture-props=node.name=Arctis_Game\0", "/usr/bin/python3");
    add("13", "pw-loopback\0--capture-props=node.name=Arctis_Game\0", "");
    add("14", "", exe);
    add("15", "/x/pw-loopback\0--capture-props=node.name=Arctis_Game\0", exe);
    add("self", "", "");
    let host = RealHost::with_proc(root.path());
    assert_eq!(find_orphans(&host, exe, "Arctis_Game", &[15]), [10]);
    assert!(RealHost::with_proc("/nonexistent/proc").pids().is_err());
}

fn script(dir: &Path, name: &str, body: &str) -> String {
    let p = dir.join(name);
    std::fs::write(&p, format!("#!/bin/sh\n{body}\n")).unwrap();
    std::fs::set_permissions(&p, std::fs::Permissions::from_mode(0o755)).unwrap();
    p.to_str().unwrap().into()
}

#[test]
fn children() {
    let dir = tempfile::tempdir().unwrap();
    // A daemon has SIGTERM blocked; a child must not inherit that.
    let _signals = asm_base::run::block_signals(&[libc::SIGTERM]);
    let exe = script(dir.path(), "pw-loopback", "exec sleep 30");
    let m = Manager::new(Arc::new(RealHost::default()), Arc::new(RealClock), exe);
    let spec = Spec { channel: "game".into(), capture_name: "Asm_Test_Sink".into(), ..Default::default() };
    m.start(spec.clone()).unwrap();
    assert!(m.is_running("game"));
    let t = std::time::Instant::now();
    m.stop("game");
    assert!(t.elapsed().as_secs_f64() < 1.0, "SIGTERM was not delivered");
    assert!(!m.is_running("game") && m.specs().is_empty());

    // One that dies is reaped and comes back.
    let exe = script(dir.path(), "dies", "exit 3");
    let m = Manager::new(Arc::new(RealHost::default()), Arc::new(RealClock), exe);
    m.start(spec).unwrap();
    while m.is_running("game") {
        std::thread::sleep(std::time::Duration::from_millis(5));
    }
    assert!(m.restart_dead(&["game"]).is_empty());
    assert_eq!(m.restart_dead(&[]), ["game"]);
    m.stop_all();
}
