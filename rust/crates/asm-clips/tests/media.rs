//! The library's functions with the real ffmpeg on a generated clip, in a
//! home of their own.

#![cfg(target_os = "linux")]

use asm_base::{Cmd, ExecRunner, Output, RunError, Runner};
use asm_clips::*;
use std::path::{Path, PathBuf};
use std::process::Command;

/// Everything but the trash, which would be the user's.
struct NoTrash;
impl Runner for NoTrash {
    fn run(&self, cmd: &Cmd) -> Result<Output, RunError> {
        assert!(!cmd.argv[0].ends_with("gio"));
        ExecRunner.run(cmd)
    }
    fn look_path(&self, name: &str) -> bool {
        name != "gio" && ExecRunner.look_path(name)
    }
}

/// What `ffprobe -show_entries` says, one line per stream or format.
fn probe(path: &Path, entries: &str) -> Vec<String> {
    let args = ["-v", "error", "-count_packets", "-show_entries", entries, "-of", "csv=p=0"];
    let out = Command::new("ffprobe").args(args).arg(path).output().unwrap();
    let lines = String::from_utf8(out.stdout).unwrap();
    lines.lines().filter(|l| !l.is_empty()).map(str::to_string).collect()
}

/// Six seconds of moving pictures, a loud track and a silent one.
fn generate(path: &Path) {
    let ok = Command::new("ffmpeg")
        .args(["-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=640x360:r=60:d=6"])
        .args(["-f", "lavfi", "-i", "sine=440:d=6", "-f", "lavfi", "-i", "anullsrc=d=6"])
        .args(["-map", "0", "-map", "1", "-map", "2", "-c:v", "libx264", "-preset", "ultrafast"])
        .args(["-g", "60", "-c:a", "libopus", "-t", "6"])
        .args(["-metadata:s:a:0", "title=Game, \"loud\"", "-metadata:s:a:1", "title=Mic"])
        .arg(path)
        .status()
        .unwrap();
    assert!(ok.success());
}

#[test]
fn library_on_real_media() {
    if !ExecRunner.look_path("ffmpeg") || !ExecRunner.look_path("ffprobe") {
        eprintln!("skipped: needs ffmpeg and ffprobe");
        return;
    }
    let home = tempfile::tempdir().unwrap();
    // SAFETY: this binary's only test; no other thread is running yet.
    unsafe {
        for (k, _) in std::env::vars().filter(|(k, _)| k.starts_with("XDG_")) {
            std::env::remove_var(k);
        }
        std::env::set_var("HOME", home.path());
    }
    asm_base::logging::init(asm_base::logging::Style::Text, log::LevelFilter::Info);
    let run = &NoTrash;
    let dir = home.path().join("clips é");
    std::fs::create_dir(&dir).unwrap();
    let clip = dir.join("a 'b'.mkv");
    generate(&clip);

    assert_eq!(probe_tracks(run, &clip), ["Game, \"loud\"", "Mic"]);
    let whole = duration_s(run, &clip);
    assert!((5.9..6.1).contains(&whole), "{whole}");
    assert_eq!(recorded_fps(run, &clip, whole).map(f64::round), Some(60.0));
    assert_eq!(silent_tracks(run, &clip, 2), [false, true]);

    exports(run, &clip);

    let parts = split_tracks(run, &clip, 2, &dir).unwrap();
    for p in &parts {
        assert_eq!(probe(p, "stream=codec_name"), ["opus"], "{p:?}");
    }
    assert!(split_tracks(run, &clip, 3, &dir).is_none());

    let poster = thumbnail(run, &clip, THUMB_WIDTH).unwrap();
    assert!(poster.starts_with(home.path()));
    assert_eq!(probe(&poster, "stream=codec_name,width,height"), ["mjpeg,480,270"]);
    // The clip is shorter than half a minute, and so is one of a second.
    let short = dir.join("short.mkv");
    let made = Command::new("ffmpeg")
        .args(["-v", "error", "-ss", "5", "-i"]).arg(&clip).args(["-t", "0.5"]).arg(&short)
        .status().unwrap();
    assert!(made.success() && thumbnail(run, &short, THUMB_WIDTH).is_some());
    assert!(thumbnail(run, &dir.join("none.mkv"), THUMB_WIDTH).is_none());
    std::fs::write(dir.join("broken.mkv"), "not a clip").unwrap();
    assert!(thumbnail(run, &dir.join("broken.mkv"), THUMB_WIDTH).is_none());
    prune_thumbs(std::slice::from_ref(&clip), THUMB_WIDTH);
    let left: Vec<PathBuf> =
        std::fs::read_dir(thumb_cache_dir()).unwrap().map(|e| e.unwrap().path()).collect();
    assert_eq!(left, [poster]);

    // Deleting takes the notes along.
    assert!(write_trim(&clip, 1.0, 2.0));
    assert!(write_mix(&clip, &[TrackMix { name: "Mic".into(), volume: 0.5, muted: true }]));
    let missing = dir.join("none.mkv");
    assert_eq!(delete_clips(run, &[clip.clone(), missing.clone()]), (1, vec![missing]));
    assert!(!clip.exists() && read_trim(&clip).is_none() && read_mix(&clip).is_empty());
}

fn exports(run: &dyn Runner, clip: &Path) {
    std::fs::create_dir_all(share_dir()).unwrap();
    let track = |name: &str, volume, muted| TrackMix { name: name.into(), volume, muted };
    let plan = |target_mb, fps, tracks| ExportPlan {
        source: clip.into(),
        destination: export_destination(clip, SHARE_SUFFIX, None),
        start_s: 1.0,
        end_s: 4.0,
        target_mb,
        tracks,
        fps,
    };
    let two = || vec![track("Game", 1.0, false), track("Mic", 0.5, false)];
    for (target_mb, fps, tracks, frames) in [
        (None, None, two(), 180..=240), // cut at keyframes, nothing encoded
        (Some(1.0), None, two(), 178..=182),
        (None, Some(30), two(), 89..=91),
        (Some(1.0), Some(15), vec![track("Game", 1.0, false), track("Mic", 1.0, true)], 44..=46),
    ] {
        let p = plan(target_mb, fps, tracks);
        let out = export(run, &p).unwrap().unwrap();
        assert!(is_export(&out) && out == p.destination);
        let streams = probe(&out, "stream=codec_name,nb_read_packets");
        assert_eq!(streams.len(), 2, "{streams:?}");
        assert!(streams[1].starts_with("aac,"), "{streams:?}");
        let n: i64 = streams[0].strip_prefix("h264,").unwrap().parse().unwrap();
        assert!(frames.contains(&n), "{n} frames for {target_mb:?} {fps:?}");
        let s = duration_s(run, &out);
        assert!((2.9..4.2).contains(&s), "{s}s for {target_mb:?} {fps:?}");
        if let Some(mb) = target_mb {
            let bytes = out.metadata().unwrap().len() as f64;
            assert!(bytes <= mb * 1024.0 * 1024.0, "{bytes} for {mb} MB");
        }
        let decodes = Command::new("ffmpeg")
            .args(["-v", "error", "-i"]).arg(&out).args(["-f", "null", "-"]).output().unwrap();
        assert!(decodes.stderr.is_empty(), "{}", String::from_utf8_lossy(&decodes.stderr));
    }
    // What cannot work says why, and leaves nothing.
    assert!(export(run, &plan(None, None, Vec::new())).is_err());
    assert!(export(run, &plan(Some(0.01), None, two())).is_err());
    let mut p = plan(None, None, two());
    p.source = clip.with_file_name("none.mkv");
    assert_eq!(export(run, &p), Ok(None));
    assert!(!p.destination.exists());
}
