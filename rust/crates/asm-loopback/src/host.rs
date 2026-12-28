//! What this crate needs of the operating system, replaceable in tests.

use std::io;
use std::os::unix::fs::MetadataExt;
use std::os::unix::process::ExitStatusExt;
use std::path::PathBuf;
use std::process::{Child, Command};
use std::time::{Duration, Instant};

pub trait Host: Send + Sync {
    fn env(&self, key: &str) -> Option<String>;
    fn uid(&self) -> u32;
    fn pid(&self) -> i32;
    fn exists(&self, path: &str) -> bool;
    fn pids(&self) -> io::Result<Vec<i32>>;
    /// `/proc/<pid>/cmdline`.
    fn cmdline(&self, pid: i32) -> io::Result<Vec<u8>>;
    /// The program a process runs.
    fn exe(&self, pid: i32) -> io::Result<PathBuf>;
    fn owner(&self, pid: i32) -> io::Result<u32>;
    fn signal(&self, pid: i32, signal: i32) -> io::Result<()>;
    /// Starts a program with `env` on top of ours.
    fn spawn(&self, argv: &[String], env: &[(&str, String)]) -> io::Result<Box<dyn Process>>;
}

/// A child. Asking whether it exited also reaps it.
pub trait Process: Send {
    fn pid(&self) -> i32;
    /// The exit code once it exited; -N when signal N killed it.
    fn exit_code(&mut self) -> Option<i32>;
    /// SIGTERM; nothing happens to one that exited.
    fn terminate(&mut self) -> io::Result<()>;
    fn kill(&mut self) -> io::Result<()>;
    /// Whether it exited within `seconds`.
    fn wait(&mut self, seconds: f64) -> bool;
}

pub struct RealHost {
    proc_root: PathBuf,
}

impl Default for RealHost {
    fn default() -> Self {
        RealHost::with_proc("/proc")
    }
}

impl RealHost {
    pub fn with_proc(root: impl Into<PathBuf>) -> Self {
        RealHost { proc_root: root.into() }
    }
    fn dir(&self, pid: i32) -> PathBuf {
        self.proc_root.join(pid.to_string())
    }
}

fn send(pid: i32, signal: i32) -> io::Result<()> {
    // SAFETY: a plain system call.
    if unsafe { libc::kill(pid, signal) } == 0 { Ok(()) } else { Err(io::Error::last_os_error()) }
}

impl Host for RealHost {
    fn env(&self, key: &str) -> Option<String> {
        std::env::var(key).ok()
    }
    fn uid(&self) -> u32 {
        // SAFETY: getuid cannot fail.
        unsafe { libc::getuid() }
    }
    fn pid(&self) -> i32 {
        std::process::id() as i32
    }
    fn exists(&self, path: &str) -> bool {
        std::path::Path::new(path).exists()
    }
    fn pids(&self) -> io::Result<Vec<i32>> {
        let entries = std::fs::read_dir(&self.proc_root)?.flatten();
        Ok(entries.filter_map(|e| e.file_name().to_str()?.parse().ok()).collect())
    }
    fn cmdline(&self, pid: i32) -> io::Result<Vec<u8>> {
        std::fs::read(self.dir(pid).join("cmdline"))
    }
    fn exe(&self, pid: i32) -> io::Result<PathBuf> {
        std::fs::read_link(self.dir(pid).join("exe"))
    }
    fn owner(&self, pid: i32) -> io::Result<u32> {
        Ok(self.dir(pid).metadata()?.uid())
    }
    fn signal(&self, pid: i32, signal: i32) -> io::Result<()> {
        send(pid, signal)
    }
    fn spawn(&self, argv: &[String], env: &[(&str, String)]) -> io::Result<Box<dyn Process>> {
        let [prog, args @ ..] = argv else { return Err(io::ErrorKind::InvalidInput.into()) };
        asm_base::activity::note(asm_base::activity::Kind::Asm, "loopback:start");
        asm_base::activity::spawned(argv);
        let mut cmd = Command::new(prog);
        cmd.args(args).envs(env.iter().map(|(k, v)| (k, v)));
        Ok(Box::new(asm_base::run::unblock_signals_in(&mut cmd).spawn()?))
    }
}

impl Process for Child {
    fn pid(&self) -> i32 {
        self.id() as i32
    }
    fn exit_code(&mut self) -> Option<i32> {
        let status = self.try_wait().ok()??;
        status.code().or(status.signal().map(|s| -s))
    }
    fn terminate(&mut self) -> io::Result<()> {
        // Not reaped yet, so the pid is still its own.
        if self.exit_code().is_some() { Ok(()) } else { send(self.pid(), libc::SIGTERM) }
    }
    fn kill(&mut self) -> io::Result<()> {
        Child::kill(self)
    }
    fn wait(&mut self, seconds: f64) -> bool {
        let deadline = Instant::now() + Duration::from_secs_f64(seconds);
        while self.exit_code().is_none() {
            if Instant::now() >= deadline {
                return false;
            }
            std::thread::sleep(Duration::from_millis(5));
        }
        true
    }
}
