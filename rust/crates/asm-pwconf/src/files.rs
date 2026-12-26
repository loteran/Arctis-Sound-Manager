//! Reading and writing the files.

use asm_base::{Dict, Value};
use std::fs::File;
use std::io::{self, Write};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU32, Ordering};

/// A text file with its line ends made `\n`. Bytes that are not UTF-8 are
/// replaced, so that a damaged file is still looked at (and repaired).
pub fn read_text(path: &Path) -> io::Result<String> {
    let text = String::from_utf8_lossy(&std::fs::read(path)?).into_owned();
    Ok(if text.contains('\r') { text.replace("\r\n", "\n").replace('\r', "\n") } else { text })
}

pub fn read_json(path: &Path) -> Option<Value> {
    Value::loads(&read_text(path).ok()?).ok()
}

pub fn read_dict(path: &Path) -> Option<Dict> {
    match read_json(path)? {
        Value::Dict(d) => Some(d),
        _ => None,
    }
}

/// Runs `fill` on a new file next to `path`, then puts it in its place.
/// The daemon and the GUI may write the same file at once: each has its own.
pub fn replace_file(path: &Path, fill: impl FnOnce(&Path) -> io::Result<()>) -> io::Result<()> {
    static COUNT: AtomicU32 = AtomicU32::new(0);
    if let Some(dir) = path.parent() {
        std::fs::create_dir_all(dir)?;
    }
    let mut tmp = path.as_os_str().to_owned();
    tmp.push(format!(".{}-{}.tmp", std::process::id(), COUNT.fetch_add(1, Ordering::Relaxed)));
    let tmp = PathBuf::from(tmp);
    fill(&tmp).and_then(|()| std::fs::rename(&tmp, path)).inspect_err(|_| {
        let _ = std::fs::remove_file(&tmp);
    })
}

/// Writes a configuration file atomically; /dev/null is accepted.
pub fn write_conf(path: &Path, text: &str) -> io::Result<()> {
    if path == Path::new("/dev/null") {
        return Ok(());
    }
    replace_file(path, |tmp| {
        let mut f = File::create(tmp)?;
        f.write_all(text.as_bytes())?;
        // Not every filesystem can; the rename is still atomic.
        let _ = f.sync_all();
        Ok(())
    })
}

pub fn write_json(path: &Path, value: Dict) -> io::Result<()> {
    write_conf(path, &Value::Dict(value).dumps_indent2())
}
