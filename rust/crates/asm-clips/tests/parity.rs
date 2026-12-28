//! Replays the data recorded from the Python implementation, in its scratch
//! home.

use asm_base::{Dict, ExecRunner, Value, dict};
use asm_clips::buffer::{ClipBuffer, Frame, SECOND};
use asm_clips::*;
use std::collections::BTreeMap;
use std::fs;
use std::io::Read;
use std::path::{Path, PathBuf};
use std::time::{Duration, UNIX_EPOCH};

fn parity() -> Value {
    let p = Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../../../go/internal/clips/testdata/parity.json.gz");
    let mut s = String::new();
    flate2::read::GzDecoder::new(fs::File::open(p).unwrap()).read_to_string(&mut s).unwrap();
    Value::loads(&s).unwrap()
}

fn list(v: &Value) -> &[Value] {
    v.as_list().unwrap_or(&[])
}
fn text(v: &Value) -> String {
    v.as_str().unwrap_or_default().into()
}
fn path(v: &Value) -> PathBuf {
    text(v).into()
}
fn num(v: &Value) -> f64 {
    v.as_f64().unwrap()
}
fn strs(v: &Value) -> Vec<String> {
    list(v).iter().map(text).collect()
}
fn argvs(v: &Value) -> Vec<Vec<String>> {
    list(v).iter().map(strs).collect()
}
fn shown(p: &Path) -> Value {
    p.to_str().unwrap().into()
}
fn mix(v: &Value) -> Vec<TrackMix> {
    let one = |m: &Value| {
        let m = list(m);
        TrackMix { name: text(&m[0]), volume: num(&m[1]), muted: m[2].truthy() }
    };
    list(v).iter().map(one).collect()
}

fn same(a: &Value, b: &Value) -> bool {
    match (a, b) {
        (Value::List(a), Value::List(b)) => {
            a.len() == b.len() && a.iter().zip(b).all(|(a, b)| same(a, b))
        }
        (Value::Dict(a), Value::Dict(b)) => {
            a.len() == b.len() && a.iter().all(|(k, v)| b.get(k).is_some_and(|w| same(v, w)))
        }
        (Value::Int(_) | Value::Float(_), Value::Int(_) | Value::Float(_)) => {
            let (a, b) = (num(a), num(b));
            a == b || (a - b).abs() <= 1e-9 * a.abs().max(1.0)
        }
        _ => a == b,
    }
}

fn buffer(a: &Value) -> Value {
    let mut b = ClipBuffer::<()>::new(num(a.get("window")));
    if a.get("video").truthy() {
        b.add_video("video");
    }
    for n in strs(a.get("audio")) {
        b.add_audio(&n);
    }
    for op in list(a.get("ops")) {
        let op = list(op);
        let f = Frame { pts: op[2].as_i64().unwrap(), duration: 0, keyframe: op[3].truthy(), payload: () };
        b.track_mut(op[1].as_str().unwrap()).unwrap().push(f);
    }
    let tracks: Dict = b
        .tracks()
        .map(|t| {
            let about = dict! {"span" => t.span_ns(), "latest" => t.latest_pts(),
                "rate" => t.rate_hz(3 * SECOND), "rate1" => t.rate_hz(SECOND), "count" => t.len()};
            (t.name.clone(), about.into())
        })
        .collect();
    let takes: Vec<Value> = [0.5, 3.0, 10.0, 30.0, 120.0]
        .map(|s| {
            let cut = b.take(s);
            let actual = cut.as_ref().map_or(0.0, |c| c.seconds);
            let pts = |f: Vec<Frame<()>>| Value::from(f.iter().map(|f| f.pts).collect::<Vec<_>>());
            let frames: Dict = cut
                .map(|c| c.tracks.into_iter().map(|(n, f)| (n, pts(f))).collect())
                .unwrap_or_default();
            dict! {"seconds" => s, "actual" => actual, "frames" => frames}.into()
        })
        .into();
    let mut out = dict! {"ready" => b.ready_s(), "now" => b.now_ns(), "tracks" => tracks, "takes" => takes};
    if let Some(v) = &b.video {
        let starts = [1, 5, 20, 200].map(|s| {
            Value::List(vec![(s * SECOND).into(), v.start_for(s * SECOND, b.now_ns()).into()])
        });
        out.insert("start_for".into(), Vec::from(starts).into());
    }
    out.into()
}

fn planned(r: Result<Value, PlanError>, key: &str) -> Value {
    match r {
        Ok(v) => dict! {key => v},
        Err(e) => dict! {"error" => e.to_string()},
    }
    .into()
}

fn put(p: &Path, content: &str, mtime_ns: u64) {
    fs::create_dir_all(p.parent().unwrap()).unwrap();
    fs::write(p, content).unwrap();
    let at = UNIX_EPOCH + Duration::from_nanos(mtime_ns);
    fs::File::options().write(true).open(p).unwrap().set_modified(at).unwrap();
}

fn wrote(ok: bool, clip: &Path, kind: usize, read: Value) -> Value {
    let file = fs::read_to_string(&sidecars(clip)[kind]).ok();
    dict! {"ok" => ok, "file" => file, "read" => read}.into()
}

fn run_case(f: &str, a: &Value) -> Value {
    let run = &ExecRunner;
    let pair = |(s, e): (f64, f64)| Value::List(vec![s.into(), e.into()]);
    match f {
        "buffer" => buffer(a),
        "is_export" => is_export(&path(a.get("path"))).into(),
        "clip_title" => clip_title(&path(a.get("path"))).unwrap_or("Clip".into()).into(),
        "sidecars" => {
            sidecars(&path(a.get("path"))).iter().map(|p| shown(p)).collect::<Vec<_>>().into()
        }
        "export_destination" => {
            let dir = path(a.get("dir"));
            let dir = Some(&*dir).filter(|d| !d.as_os_str().is_empty());
            shown(&export_destination(&path(a.get("source")), &text(a.get("suffix")), dir))
        }
        "list_clips" => {
            let dir = path(a.get("dir"));
            for (name, mtime) in a.get("files").as_dict().unwrap() {
                match mtime.as_i64() {
                    Some(s) => put(&dir.join(name), "x", s as u64 * 1_000_000_000),
                    None => fs::create_dir_all(dir.join(name)).unwrap(),
                }
            }
            let names = list_clips(&dir);
            names.iter().map(|p| shown(Path::new(p.file_name().unwrap()))).collect::<Vec<_>>().into()
        }
        "trim" => {
            let clip = path(a.get("clip"));
            let ok = write_trim(&clip, num(a.get("start")), num(a.get("end")));
            wrote(ok, &clip, 0, read_trim(&clip).map(pair).into())
        }
        "read_trim" => {
            let clip = path(a.get("clip"));
            put(&sidecars(&clip)[0], &text(a.get("raw")), 0);
            read_trim(&clip).map(pair).into()
        }
        "mix" => {
            let clip = path(a.get("clip"));
            let ok = write_mix(&clip, &mix(a.get("mix")));
            let read: Vec<Value> = read_mix(&clip)
                .into_iter()
                .map(|m| Value::List(vec![m.name.into(), m.volume.into(), m.muted.into()]))
                .collect();
            wrote(ok, &clip, 1, read.into())
        }
        "bitrate" => {
            let tracks = a.get("tracks").as_i64().unwrap() as usize;
            let k = video_bitrate_kbps(num(a.get("target")), num(a.get("duration")), tracks);
            planned(k.map(Value::from), "kbps")
        }
        "build_command" => {
            let plan = ExportPlan {
                source: path(a.get("source")),
                destination: path(a.get("dest")),
                start_s: num(a.get("start")),
                end_s: num(a.get("end")),
                target_mb: a.get("target").as_f64().filter(|t| *t != 0.0),
                tracks: mix(a.get("tracks")),
                fps: a.get("fps").as_i64().filter(|f| *f != 0).map(|f| f as u32),
            };
            let encoder = match a.get("encoder").as_str() {
                Some("h264_nvenc") => Encoder::Nvenc,
                Some("libx264") => Encoder::X264,
                e => panic!("encoder {e:?}"),
            };
            planned(build_command(run, &plan, encoder).map(Value::from), "argv")
        }
        "thumb_cache" => {
            let clip = path(a.get("clip"));
            put(&clip, "", a.get("mtime_ns").as_i64().unwrap() as u64);
            shown(&thumb_cache_path(&clip, a.get("width").as_i64().unwrap() as u32))
        }
        "thumb_command" => {
            let width = a.get("width").as_i64().unwrap() as u32;
            let (clip, dest) = (path(a.get("clip")), path(a.get("dest")));
            thumb_command(run, &clip, &dest, width, num(a.get("offset"))).into()
        }
        "is_not_a_game" => is_not_a_game(&text(a.get("name"))).into(),
        "track_label" => track_label(&text(a.get("app"))).into(),
        #[cfg(target_os = "linux")]
        "capture_stream_properties" => {
            // As the launch syntax the original wrote, unquoted (which
            // GStreamer cannot read back for every name).
            let s = capture_stream_properties(&text(a.get("track")));
            let field = |k: &gstreamer::glib::GStr| {
                format!("{k}=(string){}", s.get::<String>(k.as_str()).unwrap())
            };
            let fields: Vec<String> = s.fields().map(field).collect();
            format!("{},{}", s.name(), fields.join(",")).into()
        }
        "track_title" => track_title(&text(a.get("track"))).into(),
        "unique_tracks" => {
            let tracks = argvs(a.get("tracks")).into_iter();
            let tracks = tracks.map(|t| AudioTrack { name: t[0].clone(), source: t[1].clone() });
            let out = unique_tracks(tracks.collect()).into_iter();
            out.map(|t| vec![t.name, t.source].into()).collect::<Vec<Value>>().into()
        }
        "convert_chain" => {
            convert_chain(a.get("gl").truthy(), a.get("fps").as_i64().unwrap() as u32).into()
        }
        "video_branch" => video_branch(
            &text(a.get("source")), &text(a.get("convert")), &text(a.get("encoder")),
        )
        .into(),
        "tokens" => {
            let step = |s: &Value| {
                let s = list(s);
                let (window, game) = (s[2].truthy(), s[3].as_str());
                if s[0].as_str() == Some("save") {
                    save_token(&text(&s[1]), window, game);
                    fs::read_to_string(token_file()).unwrap().into()
                } else {
                    load_token(window, game).into()
                }
            };
            forget();
            list(a.get("steps")).iter().map(step).collect::<Vec<Value>>().into()
        }
        "clip_size" => clip_size(a.get("size").as_i64().unwrap() as u64).into(),
        "clip_caption" => {
            clip_caption(num(a.get("mtime")), a.get("size").as_i64().unwrap() as u64).into()
        }
        "fps_options" => {
            let one = |o: FpsOption| {
                let (label, value) = match o {
                    FpsOption::AsRecorded => ("As recorded".into(), None),
                    FpsOption::Original(n) => (format!("{n} fps (original)"), None),
                    FpsOption::Fps(n) => (format!("{n} fps"), Some(n)),
                };
                Value::List(vec![label.into(), value.into()])
            };
            let options = fps_options(a.get("recorded").as_f64());
            options.into_iter().map(one).collect::<Vec<_>>().into()
        }
        "slider_gain" => slider_gain(a.get("position").as_i64().unwrap()).into(),
        "slider_position" => slider_position(num(a.get("gain"))).into(),
        "context_actions" => {
            let one = |e: Dict| {
                let e = Value::Dict(e);
                let label = match e.get("key").as_str().unwrap() {
                    "clips_open_folder" => "Open folder".into(),
                    "clips_open" => "Open".into(),
                    "clips_rename_menu" => "Rename…".into(),
                    "clips_delete_one_menu" => "Delete".into(),
                    "clips_delete_many_menu" => format!("Delete {} clips", e.get("n").as_i64().unwrap()),
                    _ => String::new(),
                };
                Value::List(vec![e.get("name").clone(), label.into(), e.get("enabled").clone()])
            };
            let n = a.get("n").as_i64().unwrap() as usize;
            context_actions(n).into_iter().map(one).collect::<Vec<_>>().into()
        }
        "packages_in" => packages_in(&strs(a.get("argv"))).into(),
        "manual_command" => manual_command(&argvs(a.get("argvs"))).into(),
        "last_line" => last_line(&text(a.get("output"))).into(),
        "dependency_conflict" => looks_like_dependency_conflict(&text(a.get("output"))).into(),
        "batch_argv" => {
            batch_argv(&["pkexec"], &argvs(a.get("argvs")), a.get("keep").truthy()).into()
        }
        _ => panic!("unknown parity fn {f}"),
    }
}

#[test]
fn parity_cases() {
    let file = parity();
    let home = path(file.get("home"));
    assert_eq!(home, Path::new("/tmp/asm-clips-parity-home"));
    let _ = fs::remove_dir_all(&home);
    let dest = home.join("dest");
    fs::create_dir_all(&dest).unwrap();
    // What the generator had there: the names to avoid.
    for n in ["a_share.mp4", "b_share.mp4", "b_share_2.mp4", "c d_share.mp4"] {
        fs::write(dest.join(n), "").unwrap();
    }
    // SAFETY: this binary's only test; no other thread is running yet.
    unsafe {
        for (k, _) in std::env::vars().filter(|(k, _)| k.starts_with("XDG_")) {
            std::env::remove_var(k);
        }
        std::env::set_var("HOME", &home);
        std::env::set_var("TZ", "UTC");
    }
    assert_eq!(gst_init(), cfg!(target_os = "linux"));

    let mut failed = BTreeMap::<String, usize>::new();
    let cases = list(file.get("cases"));
    for (i, c) in cases.iter().enumerate() {
        let (f, args, want) = (text(c.get("fn")), c.get("args"), c.get("want"));
        // GStreamer's, or with Linux's /usr/bin/ffmpeg and a /tmp that is no link.
        let linux = ["capture_stream_properties", "build_command", "thumb_cache", "thumb_command"];
        if cfg!(not(target_os = "linux")) && linux.contains(&f.as_str()) {
            continue;
        }
        let got = run_case(&f, args);
        if !same(want, &got) {
            let n = failed.entry(f.clone()).or_default();
            *n += 1;
            if *n <= 3 {
                println!("case {i} {f} {}:\n want {}\n  got {}", args.dumps(), want.dumps(), got.dumps());
            }
        }
    }
    let _ = fs::remove_dir_all(&home);
    assert!(failed.is_empty(), "mismatches: {failed:?}");
    println!("{} parity cases", cases.len());
    assert_eq!(cases.len(), 517);
}
