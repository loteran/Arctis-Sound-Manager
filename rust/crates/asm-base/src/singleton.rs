//! One instance of a service at a time, through a pid file.

use crate::pyfmt;
use std::path::Path;

/// The first of `exe_names` that pid's command line contains. An unreadable
/// process is "not ours".
pub fn is_running<'a>(proc_root: &Path, pid: i64, exe_names: &[&'a str]) -> Option<&'a str> {
    let b = std::fs::read(proc_root.join(pid.to_string()).join("cmdline")).ok()?;
    exe_names.iter().copied().find(|n| b.windows(n.len()).any(|w| w == n.as_bytes()))
}

/// Claims `pid_file` for `pid`; Ok(false) means another instance holds it.
pub fn acquire(
    pid_file: &Path, exe_names: &[&str], proc_root: &Path, pid: i64,
) -> std::io::Result<bool> {
    let old = std::fs::read_to_string(pid_file).ok().and_then(|s| pyfmt::int(&s));
    if let Some(old) = old.filter(|o| *o != pid)
        && let Some(name) = is_running(proc_root, old, exe_names)
    {
        log::warn!("Another {name} instance (PID {old}) is already running — exiting.");
        return Ok(false);
    }
    if let Some(dir) = pid_file.parent() {
        std::fs::create_dir_all(dir)?;
    }
    std::fs::write(pid_file, pid.to_string())?;
    Ok(true)
}

pub fn release(pid_file: &Path) {
    let _ = std::fs::remove_file(pid_file);
}
