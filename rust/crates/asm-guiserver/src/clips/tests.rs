use super::*;
use crate::testing::{self, Test};

fn clip(t: &Test, name: &str) -> PathBuf {
    let dir = asm_clips::clip_dir();
    assert!(dir.starts_with(&t.ctx.home), "{dir:?}");
    std::fs::create_dir_all(&dir).unwrap();
    let path = dir.join(name);
    std::fs::write(&path, "0123456789").unwrap();
    path
}

fn text(p: &Path) -> &str {
    p.to_str().unwrap()
}

#[test]
fn only_clips_are_served() {
    let (t, _home) = testing::at_home();
    let path = clip(&t, "a b.mkv");
    let ok = |p: &str| t.ctx.servable(p);
    assert_eq!(ok(text(&path)), Ok(path.clone()));
    let dir = path.parent().unwrap();
    // The path used is the one that was checked.
    assert_eq!(ok(&format!("{}/x/../a b.mkv", text(dir))), Ok(path.clone()));
    for bad in [
        "", "a.mkv", "/etc/passwd", "~/x", "..",
        &format!("{}/../../../../../../../../etc/passwd", text(dir)),
        &format!("{}-other/a.mkv", text(dir)),
        &format!("{}\0/../../../etc/passwd", text(&path)),
        text(&t.ctx.config.join("general.yaml")),
    ] {
        assert!(ok(bad).is_err(), "{bad:?}");
    }
    let outside = t.ctx.home.join("letter.txt");
    std::fs::write(&outside, "x").unwrap();
    for call in ["clips.rename", "clips.open_external", "clips.thumb_data"] {
        assert_eq!(t.call(call, dict! {"path" => text(&outside), "stem" => "y"}), Err("forbidden".into()), "{call}");
    }
    let gone = t.call("clips.delete", dict! {"paths" => vec![text(&outside), "/etc/passwd"]}).unwrap();
    assert_eq!((gone.get("gone"), gone.get("failed")), (&0.into(), &0.into()));
    assert!(outside.exists() && t.spawned().is_empty());
}

#[test]
fn renaming() {
    let (t, _home) = testing::at_home();
    let path = clip(&t, "Old.mkv");
    let taken = clip(&t, "Taken.mkv");
    let sidecars = asm_clips::sidecars(&path);
    for s in &sidecars {
        std::fs::create_dir_all(s.parent().unwrap()).unwrap();
        std::fs::write(s, "side").unwrap();
    }
    let rename = |stem: &str| t.call("clips.rename", dict! {"path" => text(&path), "stem" => stem}).unwrap();
    assert_eq!(rename(" Old "), dict! {"unchanged" => true}.into());
    for bad in ["../x", "a/b", "..", ".", "a\0b"] {
        assert_eq!(rename(bad), dict! {"error" => "clips_rename_invalid"}.into(), "{bad:?}");
    }
    assert_eq!(rename("Taken"), dict! {"error" => "clips_rename_taken"}.into());
    // A failure leaves what belongs to the clip in its place.
    assert_eq!(rename(&"x".repeat(300)), dict! {"error" => "clips_rename_failed"}.into());
    assert!(path.exists() && sidecars.iter().all(|s| s.exists()));
    let new = path.with_file_name("Nëw.mkv");
    assert_eq!(rename("Nëw"), dict! {"ok" => true, "path" => text(&new)}.into());
    assert!(new.exists() && taken.exists() && !path.exists());
    assert!(asm_clips::sidecars(&new).iter().all(|s| s.exists()) && !sidecars.iter().any(|s| s.exists()));
}

#[test]
fn addresses() {
    let p = Path::new("/a b/ü&?.mkv");
    assert_eq!(file_url(p), "/clips/file?p=%2Fa%20b%2F%C3%BC%26%3F.mkv");
    assert_eq!(file_uri(p), "file:///a%20b/%C3%BC&%3F.mkv");
    assert_eq!(lexical(Path::new("/a/./b/../../../c")), Some("/c".into()));
    assert_eq!(lexical(Path::new("a")), None);
}

#[test]
fn without_a_recorder() {
    let (t, _home) = testing::at_home();
    assert_eq!(t.call("clips.state", Value::Null), Err("clips is off".into()));
    let set = |path: Value| t.call("clips.folder.set", dict! {"path" => path}).unwrap();
    assert_eq!(set("/no/such/folder".into()), dict! {"unwritable" => true}.into());
    let folder = t.dir.path().join("clips");
    std::fs::create_dir(&folder).unwrap();
    assert_eq!(set(text(&folder).into()).get("folder").get("current").as_str(), Some(text(&folder)));
    assert_eq!(set(Value::Null).get("folder").get("configured"), &false.into());
    let path = clip(&t, "One.mkv");
    let library = t.call("clips.library", Value::Null).unwrap();
    let first = &library.get("clips").as_list().unwrap()[0];
    assert_eq!((first.get("name").as_str(), first.get("path").as_str()), (Some("One.mkv"), Some(text(&path))));
}
