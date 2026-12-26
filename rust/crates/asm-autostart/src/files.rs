//! Changing files that belong to the user.

use std::io;
use std::path::{Path, PathBuf};

/// Put before each line we add to a file of the user's.
pub const AUTOSTART_MARKER: &str = "# arctis-sound-manager-autostart";

/// Writes a file whole or not at all, keeping its mode. A symlink (dotfiles
/// kept in a repository) stays one: what it points to is written.
pub fn save(path: &Path, bytes: &[u8]) -> io::Result<()> {
    if let Some(dir) = path.parent() {
        std::fs::create_dir_all(dir)?;
    }
    let path = path.canonicalize().unwrap_or_else(|_| path.into());
    let mut tmp = path.as_os_str().to_owned();
    tmp.push(format!(".{}.tmp", std::process::id()));
    let tmp = PathBuf::from(tmp);
    let write = || {
        std::fs::write(&tmp, bytes)?;
        if let Ok(old) = path.metadata() {
            std::fs::set_permissions(&tmp, old.permissions())?;
        }
        std::fs::rename(&tmp, &path)
    };
    write().inspect_err(|_| {
        let _ = std::fs::remove_file(&tmp);
    })
}

/// The file's bytes, None when it does not exist.
pub fn read(path: &Path) -> io::Result<Option<Vec<u8>>> {
    match std::fs::read(path) {
        Err(e) if e.kind() == io::ErrorKind::NotFound => Ok(None),
        r => r.map(Some),
    }
}

pub fn remove(path: &Path) -> io::Result<()> {
    match std::fs::remove_file(path) {
        Err(e) if e.kind() == io::ErrorKind::NotFound => Ok(()),
        r => r,
    }
}

pub fn has_marker(bytes: &[u8]) -> bool {
    bytes.windows(AUTOSTART_MARKER.len()).any(|w| w == AUTOSTART_MARKER.as_bytes())
}

/// Appends the marker and `line` unless the marker is there already; true
/// when the file was changed. A new file starts with `head`.
pub fn add_marked_line(path: &Path, head: &str, line: &str) -> io::Result<bool> {
    let mut bytes = match read(path)? {
        Some(b) if has_marker(&b) => return Ok(false),
        Some(mut b) => {
            if !b.ends_with(b"\n") {
                b.push(b'\n');
            }
            b
        }
        None => head.into(),
    };
    bytes.extend_from_slice(format!("{AUTOSTART_MARKER}\n{line}\n").as_bytes());
    save(path, &bytes)?;
    Ok(true)
}

/// Removes each marker and the line after it.
pub fn remove_marked_lines(path: &Path) -> io::Result<()> {
    let Some(bytes) = read(path)?.filter(|b| has_marker(b)) else { return Ok(()) };
    let mut kept = Vec::with_capacity(bytes.len());
    let mut lines = bytes.split_inclusive(|b| *b == b'\n');
    while let Some(line) = lines.next() {
        if line.strip_suffix(b"\n").unwrap_or(line) == AUTOSTART_MARKER.as_bytes() {
            lines.next();
        } else {
            kept.extend_from_slice(line);
        }
    }
    save(path, &kept)
}
