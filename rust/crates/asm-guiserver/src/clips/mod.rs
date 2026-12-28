//! The Clips page: the recorder it drives and the library of clips. The
//! capture runs in this process.

mod editor;
mod setup;

use crate::http::{self, Exchange};
use crate::{Answer, Call, Ctx, links, lock};
use asm_base::{Dict, Value, dict};
use asm_clips::{Recorder, Status, THUMB_WIDTH};
use std::collections::HashMap;
use std::io;
use std::os::unix::ffi::OsStrExt;
use std::path::{Component, Path, PathBuf};
use std::sync::{Arc, Condvar, Mutex};
use std::time::{SystemTime, UNIX_EPOCH};

#[derive(Default)]
pub(crate) struct State {
    recorder: Mutex<Option<Arc<Recorder>>>,
    editors: Mutex<(u64, HashMap<String, Arc<editor::Editor>>)>,
    thumbs: Turns,
}

/// Lets two at a time through.
#[derive(Default)]
struct Turns(Mutex<usize>, Condvar);

struct Turn<'a>(&'a Turns);

impl Turns {
    fn take(&self) -> Turn<'_> {
        let busy = lock(&self.0);
        let mut busy = self.1.wait_while(busy, |n| *n >= 2).unwrap_or_else(|e| e.into_inner());
        *busy += 1;
        Turn(self)
    }
}

impl Drop for Turn<'_> {
    fn drop(&mut self) {
        *lock(&self.0.0) -= 1;
        self.0.1.notify_one();
    }
}

/// Makes the recorder when Clips is on and can run, and drops it when not.
/// Tells which.
pub(crate) fn sync(ctx: &Arc<Ctx>) -> bool {
    let active = asm_clips::clips_active(ctx.tools.runner.as_ref());
    // A second GUI beside the user's must not start another capture.
    let allowed = std::env::var_os("ASM_NO_CLIP_RECORDER").is_none_or(|v| v.is_empty());
    let mut recorder = lock(&ctx.clips.recorder);
    if active && recorder.is_none() && allowed {
        let hub = ctx.hub.clone();
        let publish = move |s: asm_clips::State| hub.publish("clips", s.to_dict());
        let new = Recorder::new(ctx.tools.clone(), ctx.game_name.clone(), ctx.shortcuts.desktop.clone(), publish);
        *recorder = Some(new.clone());
        drop(recorder);
        new.run();
    } else if !active && let Some(old) = recorder.take() {
        drop(recorder);
        std::thread::spawn(move || old.shutdown());
    }
    active
}

impl Ctx {
    fn recorder(&self) -> Option<Arc<Recorder>> {
        lock(&self.clips.recorder).clone()
    }

    fn library_changed(&self) {
        if let Some(r) = self.recorder() {
            r.note_library_changed();
        }
    }

    /// The path to use for a file a page names, if it may: one among the
    /// clips, the poster frames, or an open editor's files.
    fn servable(&self, path: &str) -> Result<PathBuf, String> {
        let forbidden = || "forbidden".to_string();
        // As the check sees it: through a link, `..` leads elsewhere.
        let path = lexical(Path::new(path)).ok_or_else(forbidden)?;
        let editors: Vec<_> = lock(&self.clips.editors).1.values().cloned().collect();
        let within = |dir: &Path| lexical(dir).is_some_and(|d| path.starts_with(d));
        let ok = within(&asm_clips::clip_dir())
            || within(&asm_clips::thumb_cache_dir())
            || editors.iter().any(|e| within(e.work.path()) || e.path.parent().is_some_and(within));
        ok.then_some(path).ok_or_else(forbidden)
    }

    fn thumbnail(&self, clip: &Path, width: u32) -> Option<PathBuf> {
        let _turn = self.clips.thumbs.take();
        asm_clips::thumbnail(self.tools.runner.as_ref(), clip, width)
    }

    fn open_externally(&self, path: &Path) -> Value {
        (self.spawn)(&["xdg-open", &path.to_string_lossy()], "").is_ok().into()
    }
}

/// An absolute path without `.` and `..`, taken by its text alone.
fn lexical(path: &Path) -> Option<PathBuf> {
    let mut out = PathBuf::from("/");
    if !path.is_absolute() || path.as_os_str().as_bytes().contains(&0) {
        return None;
    }
    for c in path.components() {
        match c {
            Component::Normal(n) => out.push(n),
            Component::ParentDir => {
                out.pop();
            }
            _ => {}
        }
    }
    Some(out)
}

// ── files ───────────────────────────────────────────────────────────────────

fn mime(path: &Path) -> &'static str {
    let name = path.to_string_lossy();
    match name.rsplit_once('.').map(|(_, ext)| ext.to_ascii_lowercase()).as_deref() {
        Some("mkv") => "video/x-matroska",
        Some("mka") => "audio/x-matroska",
        Some("mp4") => "video/mp4",
        Some("webm") => "video/webm",
        _ => http::mime(&name),
    }
}

fn send(ex: &mut Exchange, path: &Path) -> io::Result<()> {
    ex.file(path, mime(path), &[("Cache-Control", "no-cache")])
}

/// `/clips/file?p=<path>`
pub(crate) fn serve_file(ctx: &Ctx, ex: &mut Exchange) -> io::Result<()> {
    match ctx.servable(&ex.req.query("p").unwrap_or_default()) {
        Ok(path) => send(ex, &path),
        Err(e) => ex.text(403, &e),
    }
}

/// `/clips/thumb?p=<path>&w=<width>`
pub(crate) fn serve_thumb(ctx: &Ctx, ex: &mut Exchange) -> io::Result<()> {
    let path = match ctx.servable(&ex.req.query("p").unwrap_or_default()) {
        Ok(p) => p,
        Err(e) => return ex.text(403, &e),
    };
    let width = ex.req.query("w").and_then(|w| w.parse().ok()).filter(|w| *w > 0);
    match ctx.thumbnail(&path, width.map_or(THUMB_WIDTH, |w: u32| w.clamp(16, 1920))) {
        Some(thumb) => send(ex, &thumb),
        None => ex.not_found(),
    }
}

/// Percent-encoded, but for `keep`.
fn escape(path: &Path, keep: &str) -> String {
    let plain = |b: u8| b.is_ascii_alphanumeric() || b"-_.~".contains(&b) || keep.as_bytes().contains(&b);
    let encode = |b: &u8| if plain(*b) { char::from(*b).to_string() } else { format!("%{b:02X}") };
    path.as_os_str().as_bytes().iter().map(encode).collect()
}

fn file_url(path: &Path) -> String {
    format!("/clips/file?p={}", escape(path, ""))
}

/// `m` makes it another address when the clip changes.
fn thumb_url(path: &Path, width: u32, modified: SystemTime) -> String {
    let m = modified.duration_since(UNIX_EPOCH).unwrap_or_default().as_nanos();
    format!("/clips/thumb?p={}&w={width}&m={m}", escape(path, ""))
}

fn file_uri(path: &Path) -> String {
    format!("file://{}", escape(path, "/$&+,:;=@"))
}

fn name(path: &Path) -> String {
    path.file_name().map(|n| n.to_string_lossy().into_owned()).unwrap_or_default()
}

fn stem(path: &Path) -> String {
    path.file_stem().map(|n| n.to_string_lossy().into_owned()).unwrap_or_default()
}

// ── the recorder ────────────────────────────────────────────────────────────

/// Does something with the recorder and returns its state.
fn with_recorder(ctx: &Ctx, f: impl FnOnce(&Arc<Recorder>)) -> Answer {
    let recorder = ctx.recorder().ok_or("clips is off")?;
    f(&recorder);
    Ok(recorder.state().to_dict().into())
}

fn sync_page(ctx: &Arc<Ctx>, _: &Value) -> Answer {
    // "hooks": the /clips/ addresses are there, as always.
    Ok(dict! {"active" => sync(ctx), "hooks" => true}.into())
}

/// Everything the page draws at once.
fn page(ctx: &Arc<Ctx>, _: &Value) -> Answer {
    Ok(dict! {
        "state" => with_recorder(ctx, |_| {})?,
        "fps" => asm_clips::FPS_CHOICES.to_vec(),
        "window" => asm_clips::capture_window_enabled(),
        "autostart" => asm_clips::autostart_enabled(),
        "folder" => folder_info(),
        "hooks" => true,
    }
    .into())
}

fn state(ctx: &Arc<Ctx>, _: &Value) -> Answer {
    with_recorder(ctx, |_| {})
}
fn toggle(ctx: &Arc<Ctx>, _: &Value) -> Answer {
    with_recorder(ctx, |r| r.toggle())
}
fn save(ctx: &Arc<Ctx>, _: &Value) -> Answer {
    with_recorder(ctx, |r| r.save())
}
fn change_source(ctx: &Arc<Ctx>, _: &Value) -> Answer {
    with_recorder(ctx, |r| r.change_source())
}
fn configure_shortcut(ctx: &Arc<Ctx>, _: &Value) -> Answer {
    with_recorder(ctx, |r| r.configure_shortcut())
}
fn source_kind(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    with_recorder(ctx, |r| r.source_kind_changed(a.get("window").truthy()))
}
fn fps(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let fps = a.get("fps").as_i64().unwrap_or(0).clamp(0, 1000) as u32;
    with_recorder(ctx, |r| r.fps_changed(fps))
}
fn autostart(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    with_recorder(ctx, |r| r.autostart_toggled(a.get("on").truthy()))
}
fn seconds(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    with_recorder(ctx, |r| r.set_seconds(a.get("n").as_i64().unwrap_or(0)))
}
fn status(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    with_recorder(ctx, |r| r.set_status(Status::from_value(a)))
}

fn power_off(ctx: &Arc<Ctx>, _: &Value) -> Answer {
    match ctx.recorder() {
        Some(r) => r.power_off(),
        None => asm_clips::set_enabled(false),
    }
    Ok(dict! {"active" => sync(ctx)}.into())
}

// ── the folder ──────────────────────────────────────────────────────────────

fn folder_info() -> Dict {
    let current = asm_clips::clip_dir().to_string_lossy().into_owned();
    dict! {"current" => current, "configured" => asm_clips::configured_clip_dir().is_some()}
}

fn folder(_: &Arc<Ctx>, _: &Value) -> Answer {
    Ok(folder_info().into())
}

fn open_folder(ctx: &Arc<Ctx>, _: &Value) -> Answer {
    Ok(ctx.open_externally(&asm_clips::clip_dir()))
}

/// `{title}` -> `{path}`, `{cancelled}` or `{error}`
fn pick_folder(_: &Arc<Ctx>, a: &Value) -> Answer {
    let title = a.get("title").as_str().unwrap_or_default();
    Ok(match asm_clips::pick_folder(title, &asm_clips::clip_dir()) {
        Ok(Some(p)) => dict! {"path" => p.to_string_lossy().into_owned()},
        Ok(None) => dict! {"cancelled" => true},
        Err(e) => dict! {"error" => e},
    }
    .into())
}

fn writable(path: &str) -> bool {
    std::ffi::CString::new(path).is_ok_and(|p| {
        // SAFETY: a NUL-terminated string that outlives the call.
        unsafe { libc::access(p.as_ptr(), libc::W_OK) == 0 }
    })
}

/// `{path}`, null for the usual one -> `{ok, folder}`, `{unwritable}` or
/// `{save_failed}`
fn set_folder(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let path = a.get("path").as_str();
    if path.is_some_and(|p| !writable(p)) {
        return Ok(dict! {"unwritable" => true}.into());
    }
    if let Err(e) = ctx.general().set("clips_directory", path) {
        log::warn!("could not persist clips_directory: {e}");
        return Ok(dict! {"save_failed" => true}.into());
    }
    ctx.library_changed();
    Ok(dict! {"ok" => true, "folder" => folder_info()}.into())
}

// ── the library ─────────────────────────────────────────────────────────────

fn library(_: &Arc<Ctx>, _: &Value) -> Answer {
    let clips = asm_clips::list_clips(&asm_clips::clip_dir());
    let item = |p: &PathBuf| {
        let meta = p.metadata().ok()?;
        let modified = meta.modified().ok()?;
        let seconds = modified.duration_since(UNIX_EPOCH).unwrap_or_default().as_secs_f64();
        let title = asm_clips::clip_title(p);
        Some(dict! {
            "path" => p.to_string_lossy().into_owned(),
            "name" => name(p),
            "untitled" => title.is_none(),
            "title" => title.unwrap_or_default(),
            "caption" => asm_clips::clip_caption(seconds, meta.len()),
            "cached" => asm_clips::thumb_cache_path(p, THUMB_WIDTH).exists(),
            "thumb" => thumb_url(p, THUMB_WIDTH, modified),
            "uri" => file_uri(p),
        })
    };
    let items: Vec<Dict> = clips.iter().filter_map(item).collect();
    asm_clips::prune_thumbs(&clips, THUMB_WIDTH);
    Ok(dict! {"clips" => items, "hooks" => true}.into())
}

fn path_arg(ctx: &Ctx, a: &Value) -> Result<PathBuf, String> {
    ctx.servable(a.get("path").as_str().unwrap_or_default())
}

/// `{path}` -> its poster frame as a `data:` URL
fn thumb_data(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let thumb = ctx.thumbnail(&path_arg(ctx, a)?, THUMB_WIDTH);
    let data = thumb.and_then(|t| std::fs::read(t).ok());
    Ok(data.map(|d| format!("data:image/jpeg;base64,{}", links::base64(&d))).into())
}

fn context_actions(_: &Arc<Ctx>, a: &Value) -> Answer {
    let n = a.get("n").as_i64().unwrap_or(0).max(0);
    Ok(asm_clips::context_actions(n as usize).into())
}

/// `{paths}` -> `{gone, failed}`
fn delete(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let paths = a.get("paths").as_list().unwrap_or_default().iter().filter_map(Value::as_str);
    let paths: Vec<_> = paths.filter_map(|p| ctx.servable(p).ok()).collect();
    let (gone, failed) = asm_clips::delete_clips(ctx.tools.runner.as_ref(), &paths);
    ctx.library_changed();
    Ok(dict! {"gone" => gone, "failed" => failed.len()}.into())
}

/// `{path, stem}` -> `{ok, path}`, `{unchanged}` or `{error: <text key>}`
fn rename(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let clip = path_arg(ctx, a)?;
    let new = a.get("stem").as_str().unwrap_or_default().trim();
    if new.is_empty() || new == stem(&clip) {
        return Ok(dict! {"unchanged" => true}.into());
    }
    let refuse = |key: &str| Ok(dict! {"error" => key}.into());
    if new.contains(['/', '\0']) || new == "." || new == ".." {
        return refuse("clips_rename_invalid");
    }
    let ext = clip.extension().map(|e| format!(".{}", e.to_string_lossy())).unwrap_or_default();
    let target = clip.with_file_name(format!("{new}{ext}"));
    if target.symlink_metadata().is_ok() {
        return refuse("clips_rename_taken");
    }
    // What belongs to it goes by its name; the clip first, so that a failure
    // leaves everything as it was.
    let sidecars = asm_clips::sidecars(&clip).into_iter().zip(asm_clips::sidecars(&target));
    let sidecars: Vec<_> = sidecars.filter(|(old, _)| old.exists()).collect();
    if let Err(e) = std::fs::rename(&clip, &target) {
        log::warn!("could not rename {}: {e}", name(&clip));
        return refuse("clips_rename_failed");
    }
    for (old, new) in sidecars {
        if let Err(e) = std::fs::rename(&old, &new) {
            log::warn!("could not rename {}: {e}", name(&old));
        }
    }
    ctx.library_changed();
    Ok(dict! {"ok" => true, "path" => target.to_string_lossy().into_owned()}.into())
}

fn open_external(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    Ok(ctx.open_externally(&path_arg(ctx, a)?))
}

pub(crate) const CALLS: &[Call] = &[
    Call::plain("clips.sync", sync_page),
    Call::plain("clips.page", page),
    Call::plain("clips.state", state),
    Call::plain("clips.toggle", toggle),
    Call::plain("clips.save", save),
    Call::plain("clips.change_source", change_source),
    Call::plain("clips.configure_shortcut", configure_shortcut),
    Call::plain("clips.source_kind", source_kind),
    Call::plain("clips.fps", fps),
    Call::plain("clips.autostart", autostart),
    Call::plain("clips.seconds", seconds),
    Call::plain("clips.status", status),
    Call::plain("clips.power_off", power_off),
    Call::plain("clips.folder", folder),
    Call::plain("clips.folder.open", open_folder),
    Call::plain("clips.folder.pick", pick_folder),
    Call::plain("clips.folder.set", set_folder),
    Call::plain("clips.library", library),
    Call::plain("clips.thumb_data", thumb_data),
    Call::plain("clips.context_actions", context_actions),
    Call::plain("clips.delete", delete),
    Call::plain("clips.rename", rename),
    Call::plain("clips.open_external", open_external),
    Call::plain("clips.editor.open", editor::open),
    Call::plain("clips.editor.split", editor::split),
    Call::plain("clips.editor.scan", editor::scan),
    Call::plain("clips.editor.estimate", editor::estimate),
    Call::plain("clips.editor.remember", editor::remember),
    Call::plain("clips.editor.export", editor::export),
    Call::plain("clips.editor.close", editor::close),
    Call::plain("clips.share.folder", editor::share_folder),
    Call::plain("clips.share.copy", editor::share_copy),
    Call::plain("clips.install.probe", setup::probe),
    Call::plain("clips.install.run", setup::install),
    Call::plain("clips.install.finish", setup::finish),
    Call::plain("clips.remove.preview", setup::remove_preview),
    Call::plain("clips.remove.run", setup::remove),
];

#[cfg(test)]
mod tests;
