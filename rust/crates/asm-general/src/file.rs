//! Writing settings files that other processes read and write too.

use std::fs::{DirBuilder, File, OpenOptions, Permissions};
use std::io::{self, Write};
use std::os::unix::fs::{DirBuilderExt, PermissionsExt};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};

/// `$XDG_CONFIG_HOME/arctis_manager/settings`.
pub fn settings_dir() -> PathBuf {
    std::env::var_os("XDG_CONFIG_HOME")
        .filter(|d| !d.is_empty())
        .map_or_else(|| asm_base::assets::home().join(".config"), PathBuf::from)
        .join("arctis_manager/settings")
}

fn make_parent(path: &Path) -> io::Result<()> {
    match path.parent() {
        Some(dir) => DirBuilder::new().recursive(true).mode(0o755).create(dir),
        None => Ok(()),
    }
}

fn beside(path: &Path, suffix: &str) -> PathBuf {
    let mut p = path.as_os_str().to_owned();
    p.push(suffix);
    p.into()
}

/// Replaces `path` through a synced temporary file next to it: a reader or a
/// crash never meets half a file.
pub fn atomic_write(path: &Path, data: &[u8]) -> io::Result<()> {
    make_parent(path)?;
    // A name of its own: two writers must not share one file.
    static N: AtomicU64 = AtomicU64::new(0);
    let (tmp, mut f) = loop {
        let n = N.fetch_add(1, Ordering::Relaxed);
        let tmp = beside(path, &format!(".{}-{n}.tmp", std::process::id()));
        match OpenOptions::new().write(true).create_new(true).open(&tmp) {
            Ok(f) => break (tmp, f),
            Err(e) if e.kind() == io::ErrorKind::AlreadyExists => {}
            Err(e) => return Err(e),
        }
    };
    let done = f
        .set_permissions(Permissions::from_mode(0o644))
        .and_then(|()| f.write_all(data))
        .and_then(|()| f.sync_all())
        .and_then(|()| std::fs::rename(&tmp, path));
    if done.is_err() {
        let _ = std::fs::remove_file(&tmp);
    }
    done
}

/// Serialises the writers of `path` across processes until dropped. Without
/// a lock the write still goes ahead.
pub fn lock(path: &Path) -> Option<File> {
    make_parent(path).ok()?;
    let f = OpenOptions::new().read(true).append(true).create(true).open(beside(path, ".lock")).ok()?;
    f.lock().ok()?;
    Some(f)
}
