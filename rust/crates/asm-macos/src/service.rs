//! The daemon as a process: one at a time, started by the app or by
//! launchd, in place of systemd.

use asm_base::{Dict, VERSION, Value, dict};
use std::fs::{DirBuilder, File, OpenOptions, TryLockError};
use std::io::{self, Read, Seek, Write};
use std::os::unix::fs::{DirBuilderExt, MetadataExt};
use std::os::unix::process::CommandExt;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::OnceLock;
use std::time::{Duration, Instant, UNIX_EPOCH};

/// The LaunchAgents that start ASM at login.
pub const DAEMON_LABEL: &str = "com.github.arctis-sound-manager.daemon";
pub const GUI_LABEL: &str = "com.github.arctis-sound-manager.gui";

/// How long the daemon gets to put the sound back and end.
const STOP: Duration = Duration::from_secs(10);
const KILL: Duration = Duration::from_secs(3);

fn uid() -> u32 {
    // SAFETY: only returns a number.
    unsafe { libc::getuid() }
}

/// `$XDG_RUNTIME_DIR`, else a folder of the user's in /tmp: $TMPDIR is too
/// long a path for a socket.
pub fn runtime_dir() -> PathBuf {
    let set = std::env::var_os("XDG_RUNTIME_DIR").filter(|d| !d.is_empty());
    set.map_or_else(|| PathBuf::from(format!("/tmp/arctis-{}", uid())), PathBuf::from)
}

/// Makes the folder for the user alone; an error when it is somebody else's,
/// as anybody can make one in /tmp.
pub(crate) fn private_dir(dir: &Path) -> io::Result<()> {
    DirBuilder::new().recursive(true).mode(0o700).create(dir)?;
    let meta = std::fs::symlink_metadata(dir)?;
    if !meta.is_dir() || meta.uid() != uid() {
        return Err(io::Error::other(format!("{} is not the user's own folder", dir.display())));
    }
    Ok(())
}

pub fn log_file() -> PathBuf {
    asm_base::assets::home().join("Library/Logs/asm-daemon.log")
}

/// An ASM program, next to this one: launchd starts programs with a bare
/// PATH, and the app is in none.
pub fn program(name: &str) -> PathBuf {
    let sibling = std::env::current_exe().ok().map(|e| e.with_file_name(name)).filter(|p| p.is_file());
    sibling.or_else(|| asm_base::run::which(name)).unwrap_or_else(|| name.into())
}

/// The lock the running daemon holds, with its pid in it.
struct Lock(PathBuf);

impl Lock {
    fn new() -> Lock {
        Lock(runtime_dir().join("arctis-manager.lock"))
    }

    fn open(&self) -> io::Result<File> {
        if let Some(dir) = self.0.parent() {
            private_dir(dir)?;
        }
        // Not truncated: it may say who holds it.
        OpenOptions::new().read(true).write(true).create(true).truncate(false).open(&self.0)
    }

    /// None when a daemon runs.
    fn take(&self) -> io::Result<Option<File>> {
        let mut file = self.open()?;
        let give_up = Instant::now() + Duration::from_millis(300);
        loop {
            match file.try_lock() {
                Ok(()) => break,
                // Somebody may only be looking whether it is held.
                Err(TryLockError::WouldBlock) if Instant::now() < give_up => {
                    std::thread::sleep(Duration::from_millis(20));
                }
                Err(TryLockError::WouldBlock) => return Ok(None),
                Err(TryLockError::Error(e)) => return Err(e),
            }
        }
        file.set_len(0)?;
        file.rewind()?;
        writeln!(file, "{}", std::process::id())?;
        Ok(Some(file))
    }

    fn held(&self) -> bool {
        self.open().is_ok_and(|f| matches!(f.try_lock(), Err(TryLockError::WouldBlock)))
    }

    /// The daemon's pid, while it runs.
    fn holder(&self) -> Option<i32> {
        if !self.held() {
            return None;
        }
        let mut text = String::new();
        File::open(&self.0).ok()?.read_to_string(&mut text).ok()?;
        text.trim().parse().ok().filter(|pid| *pid > 1)
    }

    fn wait(&self, held: bool, timeout: Duration) -> bool {
        let give_up = Instant::now() + timeout;
        while self.held() != held {
            if Instant::now() >= give_up {
                return false;
            }
            std::thread::sleep(Duration::from_millis(50));
        }
        true
    }

    /// Ends the daemon; false when it is still there.
    fn stop(&self) -> bool {
        for (signal, wait) in [(libc::SIGTERM, STOP), (libc::SIGKILL, KILL)] {
            let Some(pid) = self.holder() else { break };
            log::info!("Stopping asm-daemon (pid {pid})");
            // SAFETY: only sends a signal, to the process that holds the lock.
            unsafe { libc::kill(pid, signal) };
            if self.wait(false, wait) {
                return true;
            }
        }
        !self.held()
    }
}

/// Makes this process the daemon for as long as the file is kept. None when
/// another one runs.
pub fn become_daemon() -> io::Result<Option<File>> {
    Lock::new().take()
}

pub fn daemon_running() -> bool {
    Lock::new().held()
}

fn target() -> String {
    format!("gui/{}/{DAEMON_LABEL}", uid())
}

fn launchctl(args: &[&str]) -> bool {
    let mut command = Command::new("/bin/launchctl");
    command.args(args).stdin(Stdio::null()).stdout(Stdio::null()).stderr(Stdio::null());
    command.status().is_ok_and(|s| s.success())
}

/// Starts the daemon unless it runs. It goes on when the app ends.
pub fn start_daemon() -> io::Result<()> {
    if daemon_running() {
        return Ok(());
    }
    // Its own, if it is loaded, for launchd to keep watching it.
    let target = target();
    if launchctl(&["print", &target]) && launchctl(&["kickstart", &target]) {
        return Ok(());
    }
    let path = log_file();
    if let Some(dir) = path.parent() {
        std::fs::create_dir_all(dir)?;
    }
    let log = OpenOptions::new().append(true).create(true).open(&path)?;
    let mut command = Command::new(program("asm-daemon"));
    command.stdin(Stdio::null()).stdout(log.try_clone()?).stderr(log).process_group(0);
    let mut child = asm_base::run::unblock_signals_in(&mut command).spawn()?;
    log::info!("Started asm-daemon (log: {})", path.display());
    // Reaped when it ends before this process does.
    std::thread::spawn(move || child.wait());
    Ok(())
}

pub fn stop_daemon() -> bool {
    Lock::new().stop()
}

/// Starts the daemon anew; true once the new one runs.
pub fn restart_daemon() -> bool {
    let lock = Lock::new();
    if !lock.stop() {
        log::warn!("asm-daemon did not stop");
        return false;
    }
    if let Err(e) = start_daemon() {
        log::warn!("could not start asm-daemon: {e}");
        return false;
    }
    lock.wait(true, STOP)
}

// ── an updated app next to a daemon from before ─────────────────────────────

/// Which daemon program is on disk, and since when.
fn on_disk() -> (String, f64) {
    let path = program("asm-daemon");
    let path = path.canonicalize().unwrap_or(path);
    let changed = path.metadata().and_then(|m| m.modified()).ok();
    let changed = changed.and_then(|t| t.duration_since(UNIX_EPOCH).ok());
    (path.to_string_lossy().into_owned(), changed.map_or(0.0, |d| d.as_secs_f64()))
}

/// What this daemon runs, for the GUI to compare with the disk. The first
/// call has to come at the start.
pub fn runtime_info() -> Dict {
    static STARTED: OnceLock<(String, f64)> = OnceLock::new();
    let (program, stamp) = STARTED.get_or_init(on_disk).clone();
    dict! {"version" => VERSION, "program" => program, "stamp" => stamp, "pid" => i64::from(std::process::id())}
}

/// Whether the daemon that answered GetSettings with `settings` is older than
/// what is installed: nothing restarts it after an update.
pub fn daemon_is_stale(settings: &Value) -> bool {
    stale(settings, &on_disk())
}

fn stale(settings: &Value, (program, stamp): &(String, f64)) -> bool {
    if settings.get("general").as_dict().is_none() {
        return false;
    }
    let runtime = settings.get("runtime");
    if runtime.get("version").as_str() != Some(VERSION) {
        return true;
    }
    let started = match runtime.get("stamp") {
        Value::Float(f) => *f,
        Value::Int(i) => *i as f64,
        _ => return true,
    };
    // A daemon from elsewhere (a checkout) is no older one.
    runtime.get("program").as_str() == Some(program) && *stamp > started
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn one_daemon_at_a_time() {
        let dir = tempfile::tempdir().unwrap();
        let lock = Lock(dir.path().join("run/lock"));
        assert_eq!((lock.held(), lock.holder()), (false, None));
        let held = lock.take().unwrap().unwrap();
        assert!(lock.take().unwrap().is_none());
        assert_eq!(lock.holder(), Some(std::process::id() as i32));
        assert!(!lock.wait(false, Duration::from_millis(60)));
        drop(held);
        assert!(lock.wait(false, Duration::from_millis(500)) && lock.holder().is_none());
        assert!(lock.stop(), "nothing to stop");
    }

    #[test]
    fn an_older_daemon_is_known() {
        let disk = ("/a/asm-daemon".to_string(), 100.0);
        let answer = |version: &str, program: &str, stamp: f64| {
            let runtime = dict! {"version" => version, "program" => program, "stamp" => stamp};
            Value::from(dict! {"general" => Dict::new(), "runtime" => runtime})
        };
        assert!(!stale(&answer(VERSION, &disk.0, 100.0), &disk));
        assert!(stale(&answer(VERSION, &disk.0, 99.0), &disk));
        assert!(!stale(&answer(VERSION, "/b/asm-daemon", 99.0), &disk));
        assert!(stale(&answer("0.1", &disk.0, 100.0), &disk));
        assert!(stale(&dict! {"general" => Dict::new()}.into(), &disk), "from before it said");
        assert!(!stale(&Value::Null, &disk), "no answer");
    }
}
