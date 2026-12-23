//! The clip editor and what it exports.

use super::{file_uri, file_url, name, path_arg, thumb_url};
use crate::{Answer, Ctx, lock};
use asm_base::{Value, dict};
use asm_clips::{ExportPlan, TrackMix};
use std::path::{Path, PathBuf};
use std::sync::Arc;
use tempfile::TempDir;

/// A clip open in the editor.
pub(super) struct Editor {
    pub path: PathBuf,
    /// Its audio tracks, a file each. Goes with the editor.
    pub work: TempDir,
    tracks: Vec<String>,
}

fn editor(ctx: &Ctx, a: &Value) -> Result<Arc<Editor>, String> {
    let id = a.get("id").as_str().unwrap_or_default();
    lock(&ctx.clips.editors).1.get(id).cloned().ok_or_else(|| "no such editor".into())
}

/// `{path}` -> what the dialog is made from
pub(super) fn open(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let path = path_arg(ctx, a)?;
    if !path.exists() {
        return Err("forbidden".into());
    }
    let run = ctx.tools.runner.as_ref();
    let work = tempfile::Builder::new().prefix("asm-clip-").tempdir().map_err(|e| e.to_string())?;
    let duration = asm_clips::duration_s(run, &path);
    let tracks = asm_clips::probe_tracks(run, &path);
    let trim = asm_clips::read_trim(&path).map(|(start, end)| vec![start, end]);
    let mix = asm_clips::read_mix(&path);
    let row = |track: &String| {
        let saved = mix.iter().rfind(|m| m.name == *track);
        dict! {
            "name" => track,
            "position" => asm_clips::slider_position(saved.map_or(1.0, |m| m.volume)),
            "muted" => saved.is_some_and(|m| m.muted),
        }
    };
    let rows: Vec<_> = tracks.iter().map(row).collect();
    let rates = asm_clips::fps_options(asm_clips::recorded_fps(run, &path, duration));
    let editor = Arc::new(Editor { path: path.clone(), work, tracks });
    let id = {
        let mut editors = lock(&ctx.clips.editors);
        editors.0 += 1;
        let id = editors.0.to_string();
        editors.1.insert(id.clone(), editor);
        id
    };
    Ok(dict! {
        "id" => id,
        "path" => path.to_string_lossy().into_owned(),
        "name" => name(&path),
        "duration" => duration,
        "trim" => trim,
        "tracks" => rows,
        "fps_options" => rates.iter().map(|r| r.to_dict()).collect::<Vec<_>>(),
        "sizes" => vec![None, Some(10), Some(25), Some(50), Some(100)],
        "video" => file_url(&path),
        "hooks" => true,
        "has_ffmpeg" => run.look_path("ffmpeg"),
    }
    .into())
}

/// `{id}` -> the address of each track's file; none when it failed
pub(super) fn split(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let e = editor(ctx, a)?;
    let files = asm_clips::split_tracks(ctx.tools.runner.as_ref(), &e.path, e.tracks.len(), e.work.path());
    Ok(files.unwrap_or_default().iter().map(|f| file_url(f)).collect::<Vec<_>>().into())
}

/// `{id}` -> which tracks are silent
pub(super) fn scan(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let e = editor(ctx, a)?;
    Ok(asm_clips::silent_tracks(ctx.tools.runner.as_ref(), &e.path, e.tracks.len()).into())
}

/// `{target, length, tracks}` -> `{kbps}` or `{error}`
pub(super) fn estimate(_: &Arc<Ctx>, a: &Value) -> Answer {
    let number = |k: &str| a.get(k).as_f64().unwrap_or(0.0);
    let tracks = a.get("tracks").as_i64().unwrap_or(1).clamp(1, 1000) as usize;
    Ok(match asm_clips::video_bitrate_kbps(number("target"), number("length"), tracks) {
        Ok(kbps) => dict! {"kbps" => kbps}.into(),
        Err(e) => dict! {"error" => e.to_string()}.into(),
    })
}

/// The tracks' levels as the page has them, with `gain` for a fader's
/// position.
fn mix(a: &Value, gain: impl Fn(i64) -> f64) -> Vec<TrackMix> {
    let rows = a.get("mix").as_list().unwrap_or_default().iter();
    rows.map(|m| TrackMix {
        name: m.get("name").as_str().unwrap_or_default().into(),
        volume: gain(m.get("position").as_i64().unwrap_or(0)),
        muted: m.get("muted").truthy(),
    })
    .collect()
}

fn span(a: &Value) -> (f64, f64) {
    (a.get("start").as_f64().unwrap_or(0.0), a.get("end").as_f64().unwrap_or(0.0))
}

impl Editor {
    fn remember(&self, a: &Value) {
        let (start, end) = span(a);
        asm_clips::write_trim(&self.path, start, end);
        let mix = mix(a, |position| position as f64 / 100.0);
        if !mix.is_empty() {
            asm_clips::write_mix(&self.path, &mix);
        }
    }
}

/// `{id, start, end, mix}`
pub(super) fn remember(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    editor(ctx, a)?.remember(a);
    Ok(true.into())
}

/// What the share step shows of an exported file.
fn share_info(path: &Path) -> Value {
    let mut info = dict! {
        "path" => path.to_string_lossy().into_owned(),
        "name" => name(path),
        "uri" => file_uri(path),
        "url" => file_url(path),
    };
    if let Ok(meta) = path.metadata() {
        info.insert("size_mb".into(), (meta.len() as f64 / (1024.0 * 1024.0)).into());
        if let Ok(modified) = meta.modified() {
            info.insert("thumb".into(), thumb_url(path, 320, modified).into());
        }
    }
    info.into()
}

/// `{id, start, end, target, fps, mix}` -> `{path, name, size_mb, …}`,
/// `{error}` or `{failed}`
pub(super) fn export(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let e = editor(ctx, a)?;
    // Without the share folder, beside the clip.
    let dir = match std::fs::create_dir_all(asm_clips::share_dir()) {
        Ok(()) => None,
        Err(error) => {
            log::warn!("cannot prepare the share folder: {error}");
            e.path.parent()
        }
    };
    let destination = asm_clips::export_destination(&e.path, asm_clips::SHARE_SUFFIX, dir);
    e.remember(a);
    let (start_s, end_s) = span(a);
    let plan = ExportPlan {
        source: e.path.clone(),
        destination,
        start_s,
        end_s,
        target_mb: a.get("target").as_f64().filter(|t| *t != 0.0),
        tracks: mix(a, asm_clips::slider_gain),
        fps: a.get("fps").as_i64().filter(|f| (1..=1000).contains(f)).map(|f| f as u32),
    };
    Ok(match asm_clips::export(ctx.tools.runner.as_ref(), &plan) {
        Err(e) => dict! {"error" => e.to_string()}.into(),
        Ok(None) => dict! {"failed" => true}.into(),
        Ok(Some(path)) => {
            ctx.library_changed();
            share_info(&path)
        }
    })
}

/// `{id, remember, start, end, mix}`
pub(super) fn close(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let e = editor(ctx, a)?;
    if a.get("remember").truthy() {
        e.remember(a);
    }
    lock(&ctx.clips.editors).1.remove(a.get("id").as_str().unwrap_or_default());
    ctx.library_changed();
    Ok(true.into())
}

pub(super) fn share_folder(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let path = path_arg(ctx, a)?;
    Ok(ctx.open_externally(path.parent().unwrap_or(&path)))
}

/// `{path}` -> `{copied}`: whether a clipboard tool took the file
pub(super) fn share_copy(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let uri = file_uri(&path_arg(ctx, a)?) + "\r\n";
    let tools: [&[&str]; 2] = [
        &["wl-copy", "--type", "text/uri-list"],
        &["xclip", "-selection", "clipboard", "-t", "text/uri-list"],
    ];
    let mut found = tools.into_iter().filter(|argv| (ctx.which)(argv[0]).is_some());
    Ok(dict! {"copied" => found.any(|argv| (ctx.spawn)(argv, &uri).is_ok())}.into())
}
