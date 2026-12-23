//! What the library holds, where exports go, how clips are removed, and the
//! trim / mix remembered per clip.

use crate::paths::{name, resolve, stem};
use crate::{clip_dir, share_dir, sidecar_dir};
use asm_base::{Cmd, Dict, Runner, Value, dict, pyfmt};
use sha1::{Digest, Sha1};
use std::path::{Path, PathBuf};
use std::time::SystemTime;

/// Where exports live, under the library.
pub const SHARE_DIR_NAME: &str = "Shared";
pub const SHARE_SUFFIX: &str = ".mp4";

const TRIM_SUFFIX: &str = ".trim.json";
const MIX_SUFFIX: &str = ".mix.json";
/// Written by old versions; only ever removed.
const TRACKS_SUFFIX: &str = ".tracks.json";
const SIDECAR_SUFFIXES: [&str; 3] = [TRIM_SUFFIX, MIX_SUFFIX, TRACKS_SUFFIX];

/// The first 4 bytes of a digest and so on, as hex.
pub(crate) fn hex(digest: &[u8], chars: usize) -> String {
    let mut s: String = digest.iter().map(|b| format!("{b:02x}")).collect();
    s.truncate(chars);
    s
}

/// The state-directory file for a clip: its name plus a hash of its folder.
fn stored(clip: &Path, suffix: &str) -> PathBuf {
    use std::os::unix::ffi::OsStrExt;
    let folder = resolve(clip).parent().map(Path::to_path_buf).unwrap_or_default();
    let hash = hex(&Sha1::digest(folder.as_os_str().as_bytes()), 8);
    sidecar_dir().join(format!("{}.{hash}{suffix}", stem(clip)))
}

/// The file older versions kept beside the clip.
fn beside(clip: &Path, suffix: &str) -> PathBuf {
    clip.with_file_name(stem(clip) + suffix)
}

/// The sidecar to use, moving one left beside the clip out of the way.
fn sidecar(clip: &Path, suffix: &str) -> PathBuf {
    let (new, old) = (stored(clip, suffix), beside(clip, suffix));
    if let Err(e) = std::fs::create_dir_all(sidecar_dir()) {
        log::debug!("cannot create sidecar dir — keeping sidecars beside the clip: {e}");
        return old;
    }
    if old.exists() && !new.exists()
        && let Err(e) = move_file(&old, &new)
    {
        log::debug!("could not move sidecar {} aside: {e}", name(&old));
        return old;
    }
    new
}

/// A rename that also works between filesystems: clips are often kept on
/// another disk than the state directory.
fn move_file(from: &Path, to: &Path) -> std::io::Result<()> {
    std::fs::rename(from, to).or_else(|_| {
        std::fs::copy(from, to)?;
        std::fs::remove_file(from)
    })
}

/// Moves every sidecar left in `dir` into the state directory and drops the
/// obsolete ones.
fn sweep_sidecars(dir: &Path) {
    for path in std::fs::read_dir(dir).into_iter().flatten().flatten().map(|e| e.path()) {
        let file = name(&path);
        let Some((base, suffix)) =
            SIDECAR_SUFFIXES.iter().find_map(|s| Some((file.strip_suffix(s)?, *s)))
        else {
            continue;
        };
        if !path.is_file() {
            continue;
        }
        let target = stored(&dir.join(format!("{base}.mkv")), suffix);
        let done = if suffix == TRACKS_SUFFIX || target.exists() {
            std::fs::remove_file(&path)
        } else {
            std::fs::create_dir_all(sidecar_dir()).and_then(|_| move_file(&path, &target))
        };
        if let Err(e) = done {
            log::debug!("could not move sidecar {file} aside: {e}");
        }
    }
}

/// Every file that may belong to `clip`: the stored ones, then the same
/// kinds beside it.
pub fn sidecars(clip: &Path) -> Vec<PathBuf> {
    let new = SIDECAR_SUFFIXES.iter().map(|s| stored(clip, s));
    new.chain(SIDECAR_SUFFIXES.iter().map(|s| beside(clip, s))).collect()
}

/// Whether this app produced the file by exporting a clip.
pub fn is_export(path: &Path) -> bool {
    let stem = stem(path);
    stem.ends_with("_share")
        || stem.rsplit_once("_share-").is_some_and(|(_, n)| {
            !n.is_empty() && n.chars().all(|c| c.is_ascii_digit())
        })
}

/// The recordings in `dir`, newest first.
pub fn list_clips(dir: &Path) -> Vec<PathBuf> {
    if !dir.exists() {
        return Vec::new();
    }
    sweep_sidecars(dir);
    let entries = match std::fs::read_dir(dir) {
        Ok(e) => e,
        Err(e) => {
            log::warn!("cannot read the clips folder {} — showing none: {e}", dir.display());
            return Vec::new();
        }
    };
    let mut clips: Vec<(SystemTime, PathBuf)> = Vec::new();
    for path in entries.flatten().map(|e| e.path()) {
        let recording = path.extension().is_some_and(|x| x.eq_ignore_ascii_case("mkv"));
        if !recording || is_export(&path) {
            continue;
        }
        match path.metadata() {
            Ok(m) if m.is_file() => clips.push((m.modified().unwrap_or(SystemTime::UNIX_EPOCH), path)),
            Ok(_) => {}
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => {}
            Err(e) => log::warn!("skipping unreadable clip {}: {e}", path.display()),
        }
    }
    clips.sort_by(|a, b| b.0.cmp(&a.0).then_with(|| a.1.cmp(&b.1)));
    clips.into_iter().map(|(_, p)| p).collect()
}

/// A free file name for an export of `source`, in `dir` or the share folder.
pub fn export_destination(source: &Path, suffix: &str, dir: Option<&Path>) -> PathBuf {
    let dir = dir.map_or_else(share_dir, Path::to_path_buf);
    let stem = stem(source);
    let mut out = dir.join(format!("{stem}_share{suffix}"));
    let mut n = 2;
    while out.exists() {
        out = dir.join(format!("{stem}_share-{n}{suffix}"));
        n += 1;
    }
    out
}

fn read_json(path: &Path) -> Option<Value> {
    Value::loads(&String::from_utf8(std::fs::read(path).ok()?).ok()?).ok()
}

/// The span (start, end) last chosen for `clip`.
pub fn read_trim(clip: &Path) -> Option<(f64, f64)> {
    let v = read_json(&sidecar(clip, TRIM_SUFFIX))?;
    let (start, end) = (pyfmt::float_of(v.get("start_s"))?, pyfmt::float_of(v.get("end_s"))?);
    (start >= 0.0 && end > start).then_some((start, end))
}

/// `round(x, digits)`, correctly rounded.
pub(crate) fn round(x: f64, digits: usize) -> f64 {
    format!("{x:.digits$}").parse().unwrap_or(x)
}

fn write(path: &Path, body: String) -> bool {
    std::fs::write(path, body)
        .inspect_err(|e| log::debug!("could not write {}: {e}", path.display()))
        .is_ok()
}

/// Remembers `clip`'s span.
pub fn write_trim(clip: &Path, start: f64, end: f64) -> bool {
    if end.is_nan() || start.is_nan() || end <= start {
        return false;
    }
    let d = dict! {"start_s" => round(start, 3), "end_s" => round(end, 3)};
    write(&sidecar(clip, TRIM_SUFFIX), Value::Dict(d).dumps())
}

/// The level of one audio track.
#[derive(Clone, Debug, PartialEq)]
pub struct TrackMix {
    pub name: String,
    pub volume: f64,
    pub muted: bool,
}

/// The per-track levels last chosen for `clip`, in file order.
pub fn read_mix(clip: &Path) -> Vec<TrackMix> {
    let v = read_json(&sidecar(clip, MIX_SUFFIX)).unwrap_or_default();
    let tracks = v.get("tracks").as_dict().into_iter().flatten();
    tracks
        .filter_map(|(name, e)| {
            let e = e.as_dict()?;
            let volume = pyfmt::float_of(e.get("volume")?)?.clamp(0.0, 1.5);
            Some(TrackMix { name: name.clone(), volume, muted: e.get("muted")?.truthy() })
        })
        .collect()
}

/// Remembers `clip`'s track levels.
pub fn write_mix(clip: &Path, mix: &[TrackMix]) -> bool {
    let tracks: Dict = mix
        .iter()
        .map(|m| {
            (m.name.clone(), Value::Dict(dict! {"volume" => round(m.volume, 3), "muted" => m.muted}))
        })
        .collect();
    write(&sidecar(clip, MIX_SUFFIX), Value::Dict(dict! {"tracks" => tracks}).dumps_indent2())
}

fn trash(run: &dyn Runner, path: &Path) -> bool {
    let Some(gio) = crate::find(run, "gio") else { return false };
    let path = path.to_string_lossy();
    match run.run(&Cmd::new(&[gio.as_str(), "trash", "--", &path]).timeout(15.0)) {
        Ok(r) if r.ok() => true,
        Ok(r) => {
            log::debug!("gio trash refused {path}: {}", crate::complaint(&r, 200));
            false
        }
        Err(e) => {
            log::debug!("gio trash failed to run on {path}: {e}");
            false
        }
    }
}

/// Removes `clip` and its sidecars, to the trash when there is one.
fn delete_clip(run: &dyn Runner, clip: &Path) -> bool {
    if !trash(run, clip)
        && let Err(e) = std::fs::remove_file(clip)
    {
        log::warn!("could not delete {}: {e}", name(clip));
        return false;
    }
    for s in sidecars(clip).iter().filter(|s| s.exists()) {
        if !trash(run, s) {
            let _ = std::fs::remove_file(s);
        }
    }
    true
}

/// Deletes several clips: how many went, and which refused.
pub fn delete_clips(run: &dyn Runner, clips: &[PathBuf]) -> (usize, Vec<PathBuf>) {
    let (gone, failed): (Vec<_>, Vec<_>) = clips.iter().partition(|c| delete_clip(run, c));
    (gone.len(), failed.into_iter().cloned().collect())
}

/// `clip_<stamp>[_<game>].mkv`. A title may hold what a file name cannot.
pub fn clip_file_name(stamp: &str, game: Option<&str>) -> String {
    let game: String = game
        .unwrap_or_default()
        .chars()
        .map(|c| match c {
            ' ' => '_',
            '/' => '-',
            c if c.is_control() => '_',
            c => c,
        })
        .scan(0, |bytes, c| {
            *bytes += c.len_utf8();
            (*bytes <= 150).then_some(c)
        })
        .collect();
    let sep = if game.is_empty() { "" } else { "_" };
    format!("clip_{stamp}{sep}{game}.mkv")
}

/// Where a clip saved now goes; its folder is created.
pub(crate) fn new_clip_path(game: Option<&str>) -> PathBuf {
    let dir = clip_dir();
    if let Err(e) = std::fs::create_dir_all(&dir) {
        log::warn!("cannot create {}: {e}", dir.display());
    }
    dir.join(clip_file_name(&crate::view::local_time("%Y-%m-%d_%H-%M-%S", None), game))
}
