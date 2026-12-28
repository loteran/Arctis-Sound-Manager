//! The dialog about missing dependencies. An installation runs on its own;
//! the page asks how far it is.

use crate::jobs::Job;
use crate::{Answer, Call, Ctx, lock};
use asm_base::{VERSION, Value, dict};
use asm_sysdeps::{CheckResult, Dialog, Installer, Msg, System, skip_marker_path, write_skip_marker};
use indexmap::IndexMap;
use std::panic::{AssertUnwindSafe, catch_unwind};
use std::path::PathBuf;
use std::sync::{Arc, Mutex};
use std::time::Duration;

/// For a command that runs as the user.
const USER_TIMEOUT: Duration = Duration::from_secs(120);
/// Installations the page can still ask for.
const KEEP: usize = 8;

#[derive(Default)]
pub(crate) struct State(Mutex<Inner>);

#[derive(Default)]
struct Inner {
    /// What the open dialog shows.
    checked: Option<Checked>,
    started: u64,
    sessions: IndexMap<String, Arc<Session>>,
}

#[derive(Clone)]
struct Checked {
    host: Option<String>,
    results: Vec<CheckResult>,
}

#[derive(Default)]
struct Progress {
    status: Option<Vec<Msg>>,
    status_seq: i64,
    busy: bool,
    jobs: Vec<String>,
    done: bool,
    refresh: bool,
}

/// One installation.
struct Session {
    id: String,
    ctx: Arc<Ctx>,
    progress: Mutex<Progress>,
}

impl Session {
    fn start(&self, argv: &[String]) -> Arc<Job> {
        let job = self.ctx.jobs.start(argv);
        lock(&self.progress).jobs.push(job.id.clone());
        job
    }

    fn state(&self) -> Value {
        let p = lock(&self.progress);
        let status = p.status.as_ref().map(|s| s.iter().map(Msg::to_value).collect::<Vec<_>>());
        dict! {
            "id" => &self.id, "status" => status, "status_seq" => p.status_seq, "busy" => p.busy,
            "jobs" => p.jobs.clone(), "done" => p.done, "refresh" => p.refresh,
        }
        .into()
    }
}

impl Dialog for Session {
    fn status(&self, parts: Vec<Msg>) {
        let mut p = lock(&self.progress);
        p.status = Some(parts);
        p.status_seq += 1;
    }

    fn busy(&self, busy: bool) {
        lock(&self.progress).busy = busy;
    }

    fn elevate(&self, argv: &[String]) -> (String, i32) {
        self.start(argv).wait()
    }

    fn user(&self, commands: &[Vec<String>]) {
        for argv in commands {
            let job = self.start(argv);
            if !job.wait_for(USER_TIMEOUT) {
                log::warn!("{} takes too long, stopping it", argv.join(" "));
                job.kill();
                // One that ignores that is left behind.
                job.wait_for(Duration::from_secs(5));
            }
        }
    }

    fn refresh(&self) {
        lock(&self.progress).refresh = true;
    }
}

impl Ctx {
    fn skip_marker(&self) -> PathBuf {
        skip_marker_path(&self.home)
    }

    /// Runs an installation in the background; its id.
    fn install(self: &Arc<Self>, run: impl FnOnce(&Session) + Send + 'static) -> String {
        let session = {
            let mut state = lock(&self.sysdeps.0);
            state.started += 1;
            let id = state.started.to_string();
            let session = Arc::new(Session { id: id.clone(), ctx: self.clone(), progress: Mutex::default() });
            state.sessions.insert(id, session.clone());
            let over = |s: &Session| lock(&s.progress).done;
            while state.sessions.len() > KEEP {
                let Some(old) = state.sessions.values().position(|s| over(s)) else { break };
                state.sessions.shift_remove_index(old);
            }
            session
        };
        let id = session.id.clone();
        std::thread::spawn(move || {
            if catch_unwind(AssertUnwindSafe(|| run(&session))).is_err() {
                log::error!("an installation crashed");
            }
            lock(&session.progress).done = true;
        });
        id
    }
}

fn should_show(ctx: &Arc<Ctx>, _: &Value) -> Answer {
    // The app brings all it needs.
    if ctx.mac {
        return Ok(false.into());
    }
    Ok(System::new().should_show_dialog(&ctx.skip_marker(), VERSION).into())
}

/// `{open}` -> the dialog. `open` is for its first time: the host is looked
/// at again then.
fn check(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let system = System::new();
    let known = lock(&ctx.sysdeps.0).checked.as_ref().map(|c| c.host.clone());
    let host = known.filter(|_| !a.get("open").truthy()).unwrap_or_else(|| system.host_distro());
    let (view, results) = system.refresh(host.as_deref());
    lock(&ctx.sysdeps.0).checked = Some(Checked { host, results });
    Ok(view.to_value())
}

/// `{name}` or `{all: true}` -> `{id}`
fn install(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let checked = lock(&ctx.sysdeps.0).checked.clone();
    let checked = checked.unwrap_or_else(|| {
        let system = System::new();
        Checked { host: system.host_distro(), results: system.run_all_checks() }
    });
    let all = a.get("all").truthy();
    let name = a.get("name").as_str().unwrap_or_default();
    let one = checked.results.iter().find(|r| r.check.name == name).map(|r| r.check);
    if !all && one.is_none() {
        return Err(format!("sysdeps.install: no check {}", Value::from(name).dumps_js()));
    }
    let id = ctx.install(move |dialog| {
        let installer = Installer { system: &System::new(), host_distro: checked.host.as_deref(), dialog };
        match one.filter(|_| !all) {
            Some(check) => installer.install_one(check),
            None => installer.install_all(&checked.results),
        }
    });
    Ok(dict! {"id" => id}.into())
}

/// `{id}` -> `{id, status, status_seq, busy, jobs, done, refresh}`
fn poll(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let id = a.get("id").as_str().unwrap_or_default();
    let session = lock(&ctx.sysdeps.0).sessions.get(id).cloned();
    let session = session.ok_or_else(|| format!("no sysdeps install {}", Value::from(id).dumps_js()))?;
    Ok(session.state())
}

/// Not again with this version.
fn skip(ctx: &Arc<Ctx>, _: &Value) -> Answer {
    let written = write_skip_marker(&ctx.skip_marker(), VERSION);
    if let Err(e) = &written {
        log::warn!("could not write {}: {e}", ctx.skip_marker().display());
    }
    Ok(written.is_ok().into())
}

pub(crate) const CALLS: &[Call] = &[
    Call::plain("sysdeps.should_show", should_show),
    Call::plain("sysdeps.check", check),
    Call::with_args("sysdeps.install", install),
    Call::with_args("sysdeps.install.poll", poll),
    Call::plain("sysdeps.skip", skip),
];

#[cfg(test)]
mod tests {
    use super::*;
    use crate::testing;
    use std::time::Instant;

    fn sh(script: &str) -> Vec<String> {
        ["sh", "-c", script].map(String::from).into()
    }

    #[test]
    fn sessions() {
        let t = testing::ctx();
        let poll = |id: &str| t.call("sysdeps.install.poll", dict! {"id" => id});
        let finish = |id: &str| {
            let end = Instant::now() + Duration::from_secs(10);
            while !poll(id).unwrap().get("done").truthy() {
                assert!(Instant::now() < end);
                std::thread::sleep(Duration::from_millis(5));
            }
            poll(id).unwrap()
        };
        let quiet = t.ctx.install(|_| {});
        let want = dict! {
            "id" => &quiet, "status" => Value::Null, "status_seq" => 0, "busy" => false,
            "jobs" => Value::List(vec![]), "done" => true, "refresh" => false,
        };
        assert_eq!(finish(&quiet), want.into());

        let id = t.ctx.install(|d| {
            d.busy(true);
            let (output, code) = d.elevate(&sh("echo out; echo err >&2; exit 4"));
            d.status(vec![Msg::Text(format!("{code} {output}"))]);
            d.user(&[sh("true")]);
            d.busy(false);
            d.refresh();
        });
        let end = finish(&id);
        assert_eq!(end.get("status"), &vec![dict! {"text" => "4 out\nerr\n"}].into());
        assert_eq!(end.get("jobs"), &vec!["1", "2"].into());
        assert_eq!((end.get("refresh"), end.get("busy")), (&true.into(), &false.into()));

        let crashed = t.ctx.install(|_| panic!("on purpose"));
        finish(&crashed);
        for _ in 0..KEEP {
            finish(&t.ctx.install(|_| {}));
        }
        assert!(poll(&quiet).is_err());
    }

    #[test]
    fn unknown_names() {
        let t = testing::ctx();
        lock(&t.ctx.sysdeps.0).checked = Some(Checked { host: None, results: vec![] });
        assert!(t.call("sysdeps.install", dict! {"name" => "x; rm"}).unwrap_err().contains("no check"));
        assert_eq!(t.call("sysdeps.skip", Value::Null), Ok(true.into()));
        assert_eq!(t.config(".skip_deps_check"), VERSION);
    }
}
