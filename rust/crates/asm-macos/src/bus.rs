//! A D-Bus session bus, which macOS does not have: the one launchd started
//! (`brew services start dbus`), else one of ASM's own.

use crate::service::{private_dir, runtime_dir};
use std::io;
use std::os::unix::net::UnixStream;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

const ADDRESS: &str = "DBUS_SESSION_BUS_ADDRESS";
/// Where launchd says which socket is the session bus's.
const LAUNCHD_SOCKET: &str = "DBUS_LAUNCHD_SESSION_BUS_SOCKET";
const START: Duration = Duration::from_secs(5);

const CONFIG: &str = r#"<!DOCTYPE busconfig PUBLIC "-//freedesktop//DTD D-Bus Bus Configuration 1.0//EN"
 "http://www.freedesktop.org/standards/dbus/1.0/busconfig.dtd">
<busconfig>
  <type>session</type>
  <keep_umask/>
  <listen>unix:path={socket}</listen>
  <auth>EXTERNAL</auth>
  <policy context="default">
    <allow send_destination="*" eavesdrop="true"/>
    <allow eavesdrop="true"/>
    <allow own="*"/>
  </policy>
</busconfig>
"#;

fn answers(socket: &Path) -> bool {
    UnixStream::connect(socket).is_ok()
}

fn launchd_socket() -> Option<PathBuf> {
    let known = std::env::var(LAUNCHD_SOCKET).ok().filter(|s| !s.is_empty());
    let asked = || {
        let out = Command::new("/bin/launchctl").args(["getenv", LAUNCHD_SOCKET]).output().ok()?;
        Some(String::from_utf8_lossy(&out.stdout).trim().to_string()).filter(|s| !s.is_empty())
    };
    known.or_else(asked).map(PathBuf::from)
}

/// The one in the app, else one installed on the Mac.
fn dbus_daemon() -> Option<PathBuf> {
    let bundled = std::env::current_exe().ok().and_then(|e| Some(e.canonicalize().ok()?.with_file_name("dbus-daemon")));
    let installed = ["/opt/homebrew/bin/dbus-daemon", "/usr/local/bin/dbus-daemon"].map(PathBuf::from);
    bundled.into_iter().chain(asm_base::run::which("dbus-daemon")).chain(installed).find(|p| p.is_file())
}

/// Starts ASM's own bus in `dir` unless it runs. The GUI and the daemon may
/// get here at the same time: one starts it, the other waits. It outlives
/// both.
fn own_bus(dir: &Path, program: &Path) -> io::Result<PathBuf> {
    private_dir(dir)?;
    let socket = dir.join("dbus-session");
    let lock = std::fs::File::create(dir.join("dbus-session.lock"))?;
    lock.lock()?;
    if answers(&socket) {
        return Ok(socket);
    }
    // Left by a bus that is gone.
    let _ = std::fs::remove_file(&socket);
    let config = dir.join("dbus-session.conf");
    let path = socket.to_string_lossy().replace('&', "&amp;").replace('<', "&lt;");
    std::fs::write(&config, CONFIG.replace("{socket}", &path))?;
    let mut command = Command::new(program);
    command.arg("--fork").arg(format!("--config-file={}", config.display()));
    command.stdin(Stdio::null()).stdout(Stdio::null()).stderr(Stdio::null());
    let status = asm_base::run::unblock_signals_in(&mut command).status()?;
    let give_up = Instant::now() + START;
    while status.success() && Instant::now() < give_up {
        if answers(&socket) {
            log::info!("Started a D-Bus session bus at {} ({})", socket.display(), program.display());
            return Ok(socket);
        }
        std::thread::sleep(Duration::from_millis(20));
    }
    Err(io::Error::other(format!("{} did not start ({status})", program.display())))
}

/// The address of a session bus, None to leave the environment's.
fn find(start: bool) -> Option<PathBuf> {
    // libdbus finds launchd's by itself; zbus does not.
    let set = std::env::var(ADDRESS).unwrap_or_default();
    if !set.is_empty() && !set.starts_with("launchd:") {
        return None;
    }
    if let Some(socket) = launchd_socket().filter(|s| answers(s)) {
        return Some(socket);
    }
    if !start {
        return Some(runtime_dir().join("dbus-session")).filter(|s| answers(s));
    }
    let Some(program) = dbus_daemon() else {
        log::error!("No D-Bus session bus, and no dbus-daemon to start one: brew install dbus");
        return None;
    };
    own_bus(&runtime_dir(), &program).inspect_err(|e| log::error!("No D-Bus session bus: {e}")).ok()
}

/// Has this process and its children use a session bus that works.
///
/// # Safety
/// No other thread may run yet: this changes the environment.
pub unsafe fn prepare() {
    // SAFETY: the caller's.
    unsafe { adopt(find(true)) };
}

/// The same with a bus that runs already: without one there is no daemon to
/// talk to either.
///
/// # Safety
/// As [`prepare`].
pub unsafe fn join() {
    // SAFETY: the caller's.
    unsafe { adopt(find(false)) };
}

unsafe fn adopt(socket: Option<PathBuf>) {
    if let Some(socket) = socket {
        // SAFETY: the caller's.
        unsafe { std::env::set_var(ADDRESS, format!("unix:path={}", socket.display())) };
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn one_bus_for_all() {
        let Some(program) = dbus_daemon() else { return eprintln!("no dbus-daemon here") };
        // A socket's path may only be about a hundred bytes long.
        let dir = tempfile::tempdir_in("/tmp").unwrap();
        let (a, b) = std::thread::scope(|s| {
            let start = || own_bus(dir.path(), &program).unwrap();
            let (a, b) = (s.spawn(start), s.spawn(start));
            (a.join().unwrap(), b.join().unwrap())
        });
        assert_eq!(a, b);
        assert!(answers(&a));
        let config = std::ffi::OsStr::new("dbus-daemon");
        for (pid, exe) in crate::processes::running() {
            if exe.file_name() == Some(config) && listens_in(pid, dir.path()) {
                // SAFETY: the bus this test started.
                unsafe { libc::kill(pid, libc::SIGTERM) };
                return;
            }
        }
        panic!("the bus is not running");
    }

    fn listens_in(pid: i32, dir: &Path) -> bool {
        let out = Command::new("/bin/ps").args(["-o", "command=", "-p", &pid.to_string()]).output().unwrap();
        String::from_utf8_lossy(&out.stdout).contains(dir.to_str().unwrap())
    }
}
