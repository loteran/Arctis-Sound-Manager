//! Running commands and telling the time, both replaceable in tests.

use std::io::{Read, Write};
use std::process::{Child, Command, Stdio};
use std::sync::OnceLock;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

#[derive(Clone, Debug, Default)]
pub struct Cmd {
    pub argv: Vec<String>,
    pub stdin: Option<Vec<u8>>,
    pub timeout: Option<Duration>,
}

impl Cmd {
    pub fn new<S: AsRef<str>>(argv: &[S]) -> Self {
        Cmd { argv: argv.iter().map(|s| s.as_ref().to_string()).collect(), ..Default::default() }
    }
    pub fn timeout(mut self, seconds: f64) -> Self {
        self.timeout = Some(Duration::from_secs_f64(seconds));
        self
    }
    pub fn stdin(mut self, data: impl Into<Vec<u8>>) -> Self {
        self.stdin = Some(data.into());
        self
    }
}

/// A finished command. A non-zero code is not an error; a process killed by
/// signal N has code -N, like Python's returncode.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Output {
    pub code: i32,
    pub stdout: Vec<u8>,
    pub stderr: Vec<u8>,
}

impl Output {
    pub fn ok(&self) -> bool {
        self.code == 0
    }
    pub fn out(&self) -> String {
        String::from_utf8_lossy(&self.stdout).into_owned()
    }
    pub fn err(&self) -> String {
        String::from_utf8_lossy(&self.stderr).into_owned()
    }
}

/// Where Python's subprocess would raise.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum RunError {
    /// The program is not installed.
    NotFound(String),
    Timeout(String),
    Other(String),
}

impl std::fmt::Display for RunError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            RunError::NotFound(p) => write!(f, "{p}: not found"),
            RunError::Timeout(p) => write!(f, "{p}: timed out"),
            RunError::Other(m) => f.write_str(m),
        }
    }
}
impl std::error::Error for RunError {}

pub trait Runner: Send + Sync {
    fn run(&self, cmd: &Cmd) -> Result<Output, RunError>;
    /// `shutil.which(name) is not None`.
    fn look_path(&self, name: &str) -> bool {
        which(name).is_some()
    }
}

/// `shutil.which`.
pub fn which(name: &str) -> Option<std::path::PathBuf> {
    use std::os::unix::fs::PermissionsExt;
    let ok = |p: &std::path::Path| {
        p.metadata().is_ok_and(|m| m.is_file() && m.permissions().mode() & 0o111 != 0)
    };
    if name.contains('/') {
        let p = std::path::PathBuf::from(name);
        return ok(&p).then_some(p);
    }
    std::env::split_paths(&std::env::var_os("PATH")?).map(|d| d.join(name)).find(|p| ok(p))
}

/// Runs commands for real.
pub struct ExecRunner;

impl Runner for ExecRunner {
    fn run(&self, cmd: &Cmd) -> Result<Output, RunError> {
        let prog = cmd.argv.first().ok_or_else(|| RunError::Other("empty argv".into()))?;
        crate::activity::spawned(&cmd.argv);
        let mut child = unblock_signals_in(&mut Command::new(prog))
            .args(&cmd.argv[1..])
            .stdin(if cmd.stdin.is_some() { Stdio::piped() } else { Stdio::null() })
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
            .map_err(|e| match e.kind() {
                std::io::ErrorKind::NotFound => RunError::NotFound(prog.clone()),
                _ => RunError::Other(format!("{prog}: {e}")),
            })?;
        let deadline = cmd.timeout.map(|t| Instant::now() + t);
        std::thread::scope(|s| {
            if let (Some(mut w), Some(data)) = (child.stdin.take(), &cmd.stdin) {
                s.spawn(move || {
                    let _ = w.write_all(data);
                });
            }
            let mut out = child.stdout.take().unwrap();
            let mut err = child.stderr.take().unwrap();
            let (tx, rx) = std::sync::mpsc::channel();
            let tx2 = tx.clone();
            // Detached: a grandchild may hold a pipe open past the deadline.
            std::thread::spawn(move || {
                let mut b = Vec::new();
                let _ = out.read_to_end(&mut b);
                let _ = tx.send((0, b));
            });
            std::thread::spawn(move || {
                let mut b = Vec::new();
                let _ = err.read_to_end(&mut b);
                let _ = tx2.send((1, b));
            });
            let mut bufs = [Vec::new(), Vec::new()];
            for _ in 0..2 {
                let got = match deadline {
                    None => rx.recv().ok(),
                    Some(d) => rx.recv_timeout(d.saturating_duration_since(Instant::now())).ok(),
                };
                let Some((i, b)) = got else {
                    kill(&mut child);
                    return Err(RunError::Timeout(prog.clone()));
                };
                bufs[i] = b;
            }
            // Pipes closed: the process is gone or about to be.
            let status = loop {
                match child.try_wait().map_err(|e| RunError::Other(e.to_string()))? {
                    Some(st) => break st,
                    None if deadline.is_some_and(|d| Instant::now() >= d) => {
                        kill(&mut child);
                        return Err(RunError::Timeout(prog.clone()));
                    }
                    None => std::thread::sleep(Duration::from_millis(1)),
                }
            };
            let [stdout, stderr] = bufs;
            use std::os::unix::process::ExitStatusExt;
            let code = status.code().unwrap_or_else(|| -status.signal().unwrap_or(1));
            Ok(Output { code, stdout, stderr })
        })
    }
}

fn kill(child: &mut Child) {
    let _ = child.kill();
    let _ = child.wait();
}

/// `time.monotonic` / `time.sleep` / `time.time`, in seconds.
pub trait Clock: Send + Sync {
    fn monotonic(&self) -> f64;
    fn sleep(&self, seconds: f64);
    fn wall(&self) -> f64;
}

pub struct RealClock;

impl Clock for RealClock {
    fn monotonic(&self) -> f64 {
        static START: OnceLock<Instant> = OnceLock::new();
        // Far from 0, so "last time = 0" always reads as long ago.
        START.get_or_init(Instant::now).elapsed().as_secs_f64() + 1e6
    }
    fn sleep(&self, seconds: f64) {
        if seconds > 0.0 {
            std::thread::sleep(Duration::from_secs_f64(seconds));
        }
    }
    fn wall(&self) -> f64 {
        SystemTime::now().duration_since(UNIX_EPOCH).unwrap_or_default().as_secs_f64()
    }
}

/// Signals taken out of normal delivery, to be waited for by one thread.
pub struct Signals(libc::sigset_t);

/// Blocks `signals` in this thread and every thread it starts afterwards.
pub fn block_signals(signals: &[i32]) -> Signals {
    // SAFETY: plain libc calls on a set we own.
    unsafe {
        let mut set: libc::sigset_t = std::mem::zeroed();
        libc::sigemptyset(&mut set);
        for s in signals {
            libc::sigaddset(&mut set, *s);
        }
        libc::pthread_sigmask(libc::SIG_BLOCK, &set, std::ptr::null_mut());
        Signals(set)
    }
}

impl Signals {
    /// Waits for one of the signals and returns it.
    pub fn wait(&self) -> i32 {
        loop {
            let mut sig = 0;
            // SAFETY: the set was initialised by block_signals.
            if unsafe { libc::sigwait(&self.0, &mut sig) } == 0 {
                return sig;
            }
        }
    }
}

/// A child must not inherit a blocked SIGTERM: it could not be stopped.
pub fn unblock_signals_in(cmd: &mut Command) -> &mut Command {
    use std::os::unix::process::CommandExt;
    // SAFETY: only async-signal-safe calls between fork and exec.
    unsafe {
        cmd.pre_exec(|| {
            let mut set: libc::sigset_t = std::mem::zeroed();
            libc::sigemptyset(&mut set);
            libc::pthread_sigmask(libc::SIG_SETMASK, &set, std::ptr::null_mut());
            Ok(())
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn runs() {
        let r = ExecRunner.run(&Cmd::new(&["sh", "-c", "cat; echo e >&2; exit 3"]).stdin("hi")).unwrap();
        assert_eq!((r.code, r.out().as_str(), r.err().as_str()), (3, "hi", "e\n"));
        assert!(matches!(ExecRunner.run(&Cmd::new(&["asm-no-such"])), Err(RunError::NotFound(_))));
        let t = Instant::now();
        // The background sleep keeps the pipes open.
        let r = ExecRunner.run(&Cmd::new(&["sh", "-c", "sleep 5 & sleep 5"]).timeout(0.2));
        assert!(matches!(r, Err(RunError::Timeout(_))));
        assert!(t.elapsed().as_secs_f64() < 2.0);
        let r = ExecRunner.run(&Cmd::new(&["sh", "-c", "kill -9 $$"])).unwrap();
        assert_eq!(r.code, -9);
    }
}
