//! pw-loopbacks that outlived the daemon which started them: a second sink
//! of the same name would split the applications between the two.

use crate::Host;
use asm_base::Clock;
use std::io;
use std::path::Path;

/// From SIGTERM to SIGKILL.
pub(crate) const TERMINATE_TIMEOUT_S: f64 = 2.0;
const POLL_S: f64 = 0.05;

fn argv_of(host: &dyn Host, pid: i32) -> Vec<String> {
    let raw = host.cmdline(pid).unwrap_or_default();
    let raw = raw.strip_suffix(b"\0").unwrap_or(&raw);
    if raw.is_empty() {
        return Vec::new();
    }
    raw.split(|b| *b == 0).map(|a| String::from_utf8_lossy(a).into_owned()).collect()
}

/// The sink a pw-loopback command line makes.
pub fn capture_node_name(argv: &[String]) -> Option<&str> {
    argv.iter()
        .filter_map(|a| a.strip_prefix("--capture-props="))
        .find_map(|props| props.split(' ').find_map(|t| t.strip_prefix("node.name=")))
}

/// Whether the process really runs `exe`, whatever it calls itself.
fn runs(host: &dyn Host, pid: i32, exe: &str) -> bool {
    let real = |p: &Path| p.canonicalize().unwrap_or_else(|_| p.to_path_buf());
    host.exe(pid).is_ok_and(|e| real(&e) == real(Path::new(exe)))
}

/// The user's own pw-loopbacks making the sink `capture_name`, except the
/// ones in `exclude`.
pub fn find_orphans(host: &dyn Host, exe: &str, capture_name: &str, exclude: &[i32]) -> Vec<i32> {
    let pids = host.pids().unwrap_or_else(|e| {
        log::warn!("could not list /proc to scan for orphan loopbacks: {e}");
        Vec::new()
    });
    let ours = |pid: &i32| {
        let argv = argv_of(host, *pid);
        let Some(argv0) = argv.first() else { return false };
        if argv0.rsplit('/').next() != Some("pw-loopback") {
            return false;
        }
        if !runs(host, *pid, exe) {
            log::warn!("pid {pid} calls itself {argv0} but does not run {exe} — leaving it alone");
            return false;
        }
        if host.owner(*pid).ok() != Some(host.uid()) {
            log::warn!("pw-loopback pid {pid} is not owned by our uid — leaving it alone");
            return false;
        }
        capture_node_name(&argv) == Some(capture_name)
    };
    pids.into_iter().filter(|p| !exclude.contains(p)).filter(ours).collect()
}

/// Ends an orphan: SIGTERM, and SIGKILL if it stays and still is the same
/// process. Fails only when it cannot be told whether it is gone.
pub fn terminate_orphan(
    host: &dyn Host, clock: &dyn Clock, exe: &str, pid: i32, capture_name: &str,
) -> io::Result<()> {
    if let Err(e) = host.signal(pid, libc::SIGTERM) {
        if e.raw_os_error() != Some(libc::ESRCH) {
            log::warn!("could not signal orphan loopback pid={pid} ({capture_name}): {e}");
        }
        return Ok(());
    }
    let deadline = clock.monotonic() + TERMINATE_TIMEOUT_S;
    loop {
        if let Err(e) = host.signal(pid, 0) {
            return match e.raw_os_error() {
                Some(libc::ESRCH | libc::EPERM | libc::EACCES) => Ok(()),
                _ => Err(e),
            };
        }
        if clock.monotonic() >= deadline {
            break;
        }
        clock.sleep(POLL_S);
    }
    if capture_node_name(&argv_of(host, pid)) != Some(capture_name) || !runs(host, pid, exe) {
        log::debug!("orphan loopback pid={pid} no longer identifiable — not sending SIGKILL");
        return Ok(());
    }
    log::warn!("orphan loopback pid={pid} ({capture_name}) did not exit after SIGTERM — sending SIGKILL");
    let _ = host.signal(pid, libc::SIGKILL);
    Ok(())
}
