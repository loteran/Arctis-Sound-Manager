//! Programs that run for long, whose output the pages read as it comes.

use crate::{Answer, Call, Ctx, lock};
use asm_base::run::unblock_signals_in;
use asm_base::{Dict, Value, dict};
use indexmap::IndexMap;
use std::io::{self, Read, Write};
use std::os::fd::OwnedFd;
use std::os::unix::process::{CommandExt, ExitStatusExt};
use std::process::{Command, Stdio};
use std::sync::{Arc, Condvar, Mutex};
use std::time::Duration;

/// Finished jobs kept for a page that has yet to read their end.
const KEEP: usize = 32;

/// `code` is what the pages show for a program that could not be started.
const NOT_STARTED: i32 = -1;

#[derive(Default)]
struct Progress {
    output: Vec<u8>,
    /// Its exit code, once over.
    code: Option<i32>,
    /// Why it could not be started.
    error: Option<String>,
}

/// One program, its two outputs merged.
pub(crate) struct Job {
    pub id: String,
    /// The leader of its process group; None when it never ran.
    pid: Option<i32>,
    progress: Mutex<Progress>,
    ended: Condvar,
}

impl Job {
    fn end(&self, code: i32, error: Option<String>) {
        let mut p = lock(&self.progress);
        (p.code, p.error) = (Some(code), error);
        self.ended.notify_all();
    }

    /// Its output and exit code, once it is over.
    pub fn wait(&self) -> (String, i32) {
        let p = self.ended.wait_while(lock(&self.progress), |p| p.code.is_none());
        let p = p.unwrap_or_else(|e| e.into_inner());
        (String::from_utf8_lossy(&p.output).into_owned(), p.code.unwrap_or(NOT_STARTED))
    }

    /// Whether it is over within that time.
    pub fn wait_for(&self, timeout: Duration) -> bool {
        let p = self.ended.wait_timeout_while(lock(&self.progress), timeout, |p| p.code.is_none());
        p.unwrap_or_else(|e| e.into_inner()).0.code.is_some()
    }

    /// Stops the program and what it started.
    pub fn kill(&self) {
        // Only while it runs: its number may be another's afterwards.
        let p = lock(&self.progress);
        if let (Some(pid), None) = (self.pid, p.code) {
            // SAFETY: a plain system call.
            unsafe { libc::kill(-pid, libc::SIGTERM) };
        }
    }

    /// The output from byte `offset` on, up to the last whole character.
    fn state(&self, offset: usize) -> Dict {
        let p = lock(&self.progress);
        let new = p.output.get(offset..).unwrap_or_default();
        let cut = match std::str::from_utf8(new) {
            Err(e) if e.error_len().is_none() && p.code.is_none() => e.valid_up_to(),
            _ => new.len(),
        };
        let mut state = dict! {
            "id" => &self.id,
            "output" => String::from_utf8_lossy(&new[..cut]).into_owned(),
            "offset" => p.output.len() - new.len() + cut,
            "done" => p.code.is_some(),
            "code" => p.code.unwrap_or(0),
        };
        if let Some(e) = &p.error {
            state.insert("error".into(), e.into());
        }
        state
    }
}

#[derive(Default)]
pub(crate) struct Jobs(Mutex<(u64, IndexMap<String, Arc<Job>>)>);

impl Jobs {
    fn add(&self, pid: Option<i32>) -> Arc<Job> {
        let mut jobs = lock(&self.0);
        jobs.0 += 1;
        let id = jobs.0.to_string();
        let job = Arc::new(Job { id: id.clone(), pid, progress: Mutex::default(), ended: Condvar::new() });
        jobs.1.insert(id, job.clone());
        let over: Vec<_> =
            jobs.1.iter().filter(|(_, j)| lock(&j.progress).code.is_some()).map(|(id, _)| id.clone()).collect();
        for id in over.iter().take(over.len().saturating_sub(KEEP)) {
            jobs.1.shift_remove(id);
        }
        job
    }

    fn get(&self, id: &str) -> Option<Arc<Job>> {
        lock(&self.0).1.get(id).cloned()
    }

    /// Starts a program. That it could not be is for the job to tell.
    pub fn start(&self, argv: &[String]) -> Arc<Job> {
        let (mut child, mut output) = match spawn_merged(argv) {
            Ok(c) => c,
            Err(e) => {
                let job = self.add(None);
                job.end(NOT_STARTED, Some(e.to_string()));
                return job;
            }
        };
        let job = self.add(Some(child.id() as i32));
        let me = job.clone();
        std::thread::spawn(move || {
            let mut buf = [0; 8192];
            loop {
                match output.read(&mut buf) {
                    Ok(0) => break,
                    Ok(n) => lock(&me.progress).output.extend_from_slice(&buf[..n]),
                    Err(e) if e.kind() == io::ErrorKind::Interrupted => {}
                    Err(_) => break,
                }
            }
            let status = child.wait();
            let code = status.map_or(-1, |s| s.code().unwrap_or_else(|| -s.signal().unwrap_or(1)));
            me.end(code, None);
        });
        job
    }
}

fn spawn_merged(argv: &[String]) -> io::Result<(std::process::Child, io::PipeReader)> {
    let (program, args) = argv.split_first().ok_or_else(|| io::Error::other("empty command"))?;
    let (reader, writer) = io::pipe()?;
    let mut cmd = Command::new(program);
    cmd.args(args).stdin(Stdio::null()).stdout(OwnedFd::from(writer.try_clone()?));
    cmd.stderr(OwnedFd::from(writer)).process_group(0);
    Ok((unblock_signals_in(&mut cmd).spawn()?, reader))
}

/// Starts a program in a session of its own, writes `input` to it, and does
/// not wait for it.
pub(crate) fn spawn_detached(argv: &[&str], input: &str) -> io::Result<()> {
    let (program, args) = argv.split_first().ok_or_else(|| io::Error::other("empty command"))?;
    let mut cmd = Command::new(program);
    cmd.args(args).stdin(if input.is_empty() { Stdio::null() } else { Stdio::piped() });
    cmd.stdout(Stdio::null()).stderr(Stdio::null());
    // SAFETY: setsid is async-signal-safe and touches nothing of ours.
    unsafe {
        cmd.pre_exec(|| {
            libc::setsid();
            Ok(())
        });
    }
    let mut child = unblock_signals_in(&mut cmd).spawn()?;
    let input = input.to_string();
    std::thread::spawn(move || {
        if let Some(mut stdin) = child.stdin.take() {
            let _ = stdin.write_all(input.as_bytes());
        }
        child.wait()
    });
    Ok(())
}

fn job_id(a: &Value) -> &str {
    a.get("id").as_str().unwrap_or_default()
}

/// `{id, offset}` -> `{id, output, offset, done, code, error?}`
fn poll(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let id = job_id(a);
    let job = ctx.jobs.get(id).ok_or_else(|| format!("no job {}", Value::from(id).dumps_js()))?;
    let offset = a.get("offset").as_f64().unwrap_or(0.0);
    Ok(job.state(if offset < 0.0 { usize::MAX } else { offset as usize }).into())
}

fn kill(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    if let Some(job) = ctx.jobs.get(job_id(a)) {
        job.kill();
    }
    Ok(true.into())
}

pub(crate) const CALLS: &[Call] =
    &[Call::with_args("settings.job.poll", poll), Call::with_args("settings.job.kill", kill)];

#[cfg(test)]
mod tests {
    use super::*;
    use crate::testing;
    use std::time::Instant;

    fn sh(script: &str) -> Vec<String> {
        ["sh", "-c", script].map(String::from).into()
    }

    fn until(what: &str, mut f: impl FnMut() -> bool) {
        let end = Instant::now() + Duration::from_secs(10);
        while !f() {
            assert!(Instant::now() < end, "{what}");
            std::thread::sleep(Duration::from_millis(5));
        }
    }

    #[test]
    fn output_as_it_comes() {
        let t = testing::ctx();
        let go = t.dir.path().join("go");
        // One character in two pieces.
        let script = format!(
            "printf 'a\\303'; while [ ! -e {0} ]; do sleep .01; done; printf '\\251' >&2; exit 3", go.display()
        );
        let job = t.ctx.jobs.start(&sh(&script));
        let poll = |offset: i64| t.call("settings.job.poll", dict! {"id" => &job.id, "offset" => offset}).unwrap();
        until("a", || poll(0).get("output").as_str() == Some("a"));
        std::thread::sleep(Duration::from_millis(50));
        assert_eq!((poll(0).get("offset"), poll(0).get("done")), (&1.into(), &false.into()));
        std::fs::write(go, "").unwrap();
        until("the end", || poll(0).get("done").truthy());
        let want = dict! {"id" => &job.id, "output" => "é", "offset" => 3, "done" => true, "code" => 3};
        assert_eq!(poll(1), want.into());
        assert_eq!(poll(99).get("output").as_str(), Some(""));
        assert_eq!(poll(-1).get("offset"), &3.into());
    }

    #[test]
    fn failures_and_kill() {
        let t = testing::ctx();
        let job = t.ctx.jobs.start(&["/no/such/program".to_string()]);
        let state = job.state(0);
        assert_eq!((&state["done"], &state["code"]), (&true.into(), &(-1).into()));
        assert!(state["error"].as_str().unwrap().contains("No such file"));
        assert!(t.call("settings.job.poll", dict! {"id" => "77"}).unwrap_err().contains("no job"));
        // The whole group goes.
        let job = t.ctx.jobs.start(&sh("sleep 60 & sleep 60"));
        t.call("settings.job.kill", dict! {"id" => &job.id}).unwrap();
        until("killed", || lock(&job.progress).code == Some(-15));
    }

    #[test]
    fn old_jobs_are_forgotten() {
        let jobs = Jobs::default();
        let running = jobs.start(&sh("sleep 60"));
        for _ in 0..KEEP + 10 {
            jobs.start(&[]);
        }
        assert!(jobs.get("2").is_none());
        assert!(jobs.get(&running.id).is_some());
        assert!(lock(&jobs.0).1.len() <= KEEP + 2);
        running.kill();
    }
}
