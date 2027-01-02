use asm_base::logging::capture;
use asm_devoverride::*;
use std::fs;

#[test]
fn sorts_out_the_copies() {
    let t = tempfile::tempdir().unwrap();
    let (home, packaged) = (t.path().join("cfg/devices"), t.path().join("devices"));
    fs::create_dir_all(&home).unwrap();
    fs::write(home.join("same.yaml"), "a").unwrap();
    assert_eq!(reconcile(&home, &packaged), Report::default(), "no packaged profiles: nothing is touched");
    fs::create_dir_all(packaged.join("dir.yaml")).unwrap();
    for (name, own, theirs) in [("same", "a", "a"), ("edited", "a", "b")] {
        fs::write(home.join(format!("{name}.yaml")), own).unwrap();
        fs::write(packaged.join(format!("{name}.yaml")), theirs).unwrap();
    }
    fs::write(home.join("mine.yaml"), "a").unwrap();
    fs::write(home.join("dir.yaml"), "a").unwrap();
    fs::write(home.join("notes.txt"), "a").unwrap();
    let r = reconcile(&home, &packaged);
    let names = |l: &[&str]| l.iter().map(|s| s.to_string()).collect::<Vec<_>>();
    assert_eq!(r.removed, names(&["same.yaml"]));
    assert_eq!(r.disabled, names(&["edited.yaml"]));
    assert_eq!(r.kept, names(&["dir.yaml", "mine.yaml"]));
    assert!(!home.join("same.yaml").exists() && home.join("notes.txt").exists());
    assert_eq!(fs::read_to_string(disabled_dir(&home).join("edited.yaml")).unwrap(), "a");
    let (_, logs) = capture(|| log_report(&r, &home));
    assert_eq!(logs.len(), 3);
    assert!(logs[0].1.starts_with("Removed 1 redundant device profile copy from "));
    assert_eq!(reconcile(&t.path().join("none"), &packaged), Report::default());
}

#[test]
fn what_cannot_be_moved_is_kept() {
    let t = tempfile::tempdir().unwrap();
    let (home, packaged) = (t.path().join("devices"), t.path().join("packaged"));
    fs::create_dir_all(&home).unwrap();
    fs::create_dir_all(&packaged).unwrap();
    fs::write(home.join("a.yaml"), "a").unwrap();
    fs::write(packaged.join("a.yaml"), "b").unwrap();
    fs::write(disabled_dir(&home), "a file in the way").unwrap();
    let (r, logs) = capture(|| reconcile(&home, &packaged));
    assert_eq!((r.kept.len(), r.disabled.len(), logs.len()), (1, 0, 1));
    assert!(home.join("a.yaml").exists());
}
