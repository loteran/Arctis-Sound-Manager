//! Poster frames for the clip library.

use crate::export::ffmpeg;
use crate::library::hex;
use crate::paths::{name, resolve, size};
use crate::{find, thumb_cache_dir};
use asm_base::{Cmd, Runner};
use sha2::{Digest, Sha256};
use std::collections::HashSet;
use std::os::unix::ffi::OsStrExt;
use std::path::{Path, PathBuf};

pub const THUMB_WIDTH: u32 = 480;
/// The frame shown is this far from the end: what was worth saving.
const TAIL_OFFSET_S: f64 = 5.0;
const TIMEOUT_S: f64 = 20.0;

/// The cache file for `clip`'s poster frame at `width`.
pub fn thumb_cache_path(clip: &Path, width: u32) -> PathBuf {
    let mtime = clip.metadata().and_then(|m| m.modified()).ok();
    let stamp = mtime
        .and_then(|t| t.duration_since(std::time::UNIX_EPOCH).ok())
        .map_or(0, |d| d.as_nanos());
    let mut key = resolve(clip).as_os_str().as_bytes().to_vec();
    key.extend(format!("|{stamp}|{width}").bytes());
    thumb_cache_dir().join(hex(&Sha256::digest(&key), 32) + ".jpg")
}

/// The ffmpeg invocation writing `clip`'s frame to `dest`.
pub fn thumb_command(
    run: &dyn Runner, clip: &Path, dest: &Path, width: u32, offset_s: f64,
) -> Vec<String> {
    let mut cmd: Vec<String> =
        [&ffmpeg(run), "-hide_banner", "-loglevel", "error", "-y"].map(String::from).into();
    if offset_s > 0.0 {
        cmd.extend(["-sseof".into(), format!("-{offset_s:.3}")]);
    }
    let (clip, dest) = (clip.to_string_lossy(), dest.to_string_lossy());
    let scale = format!("scale={width}:-2,format=yuvj420p");
    cmd.extend(
        ["-i", &clip, "-an", "-frames:v", "1", "-vf", &scale, "-q:v", "4", &dest].map(String::from),
    );
    cmd
}

/// `clip`'s poster frame, generated if the cache has none.
pub fn thumbnail(run: &dyn Runner, clip: &Path, width: u32) -> Option<PathBuf> {
    let dest = thumb_cache_path(clip, width);
    if size(&dest) > 0 {
        return Some(dest);
    }
    if !clip.exists() {
        return None;
    }
    if find(run, "ffmpeg").is_none() {
        log::debug!("no ffmpeg — clip cards will use the placeholder");
        return None;
    }
    if let Err(e) = std::fs::create_dir_all(thumb_cache_dir()) {
        log::debug!("cannot create the thumbnail cache: {e}");
        return None;
    }
    // A clip shorter than the offset has no frame there.
    for offset in [TAIL_OFFSET_S, 0.0] {
        let cmd = Cmd::new(&thumb_command(run, clip, &dest, width, offset)).timeout(TIMEOUT_S);
        match run.run(&cmd) {
            Ok(r) if r.ok() && size(&dest) > 0 => return Some(dest),
            Ok(_) => {}
            Err(e) => log::debug!("thumbnail of {} failed to run: {e}", name(clip)),
        }
        let _ = std::fs::remove_file(&dest);
    }
    log::debug!("no frame could be extracted from {}", name(clip));
    None
}

/// Deletes cached frames that belong to no clip in `current`.
pub fn prune_thumbs(current: &[PathBuf], width: u32) {
    let keep: HashSet<PathBuf> = current.iter().map(|c| thumb_cache_path(c, width)).collect();
    for f in std::fs::read_dir(thumb_cache_dir()).into_iter().flatten().flatten() {
        let path = f.path();
        if path.extension().is_some_and(|x| x == "jpg") && !keep.contains(&path) {
            let _ = std::fs::remove_file(path);
        }
    }
}
