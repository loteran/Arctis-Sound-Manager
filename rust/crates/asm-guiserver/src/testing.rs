//! A context away from the real system, for the tests.

use crate::daemon::{Daemon, FakeDaemon};
use crate::{Answer, Ctx, lock};
use asm_base::{Clock, Cmd, Output, RealClock, RunError, Runner, Value};
use asm_pw::Tools;
use asm_svc::{Controller, Init, Which};
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex, MutexGuard, OnceLock};
use tempfile::TempDir;

type Reply = Box<dyn Fn(&Cmd) -> Result<Output, RunError> + Send + Sync>;

/// Answers commands from a table; what is not in it is not installed.
#[derive(Default)]
pub(crate) struct FakeRunner {
    replies: Mutex<Vec<(String, Reply)>>,
    ran: Mutex<Vec<String>>,
}

impl FakeRunner {
    /// Answers the commands that begin with `start` (without directories).
    /// The last one given counts.
    pub fn on(&self, start: &str, code: i32, stdout: &str) {
        let out = Output { code, stdout: stdout.into(), stderr: vec![] };
        self.answer(start, move |_| Ok(out.clone()));
    }

    pub fn answer(
        &self, start: &str, f: impl Fn(&Cmd) -> Result<Output, RunError> + Send + Sync + 'static,
    ) {
        lock(&self.replies).insert(0, (start.into(), Box::new(f)));
    }

    /// What ran since the last time.
    pub fn commands(&self) -> Vec<String> {
        std::mem::take(&mut *lock(&self.ran))
    }
}

impl Runner for FakeRunner {
    fn run(&self, cmd: &Cmd) -> Result<Output, RunError> {
        let line = cmd.argv.join(" ");
        lock(&self.ran).push(line.clone());
        let line = line.strip_prefix("/bin/").unwrap_or(&line);
        let replies = lock(&self.replies);
        match replies.iter().find(|(start, _)| line.starts_with(start)) {
            Some((_, f)) => f(cmd),
            None => Err(RunError::NotFound(cmd.argv[0].clone())),
        }
    }
    fn look_path(&self, name: &str) -> bool {
        lock(&self.replies).iter().any(|(start, _)| start.split(' ').next() == Some(name))
    }
}

/// Real time, in which every sleep is over at once.
#[derive(Default)]
struct NoSleep(Mutex<f64>);

impl Clock for NoSleep {
    fn monotonic(&self) -> f64 {
        RealClock.monotonic() + *lock(&self.0)
    }
    fn sleep(&self, seconds: f64) {
        *lock(&self.0) += seconds.max(0.0);
    }
    fn wall(&self) -> f64 {
        RealClock.wall() + *lock(&self.0)
    }
}

struct Shared(Arc<FakeDaemon>);

impl Daemon for Shared {
    fn call(&self, iface: &str, method: &str, timeout: f64, args: &[Value]) -> Answer {
        self.0.call(iface, method, timeout, args)
    }
}

pub(crate) struct Test {
    pub dir: TempDir,
    pub ctx: Arc<Ctx>,
    pub runner: Arc<FakeRunner>,
    pub daemon: Arc<FakeDaemon>,
    installed: Arc<Mutex<Vec<String>>>,
    spawned: Arc<Mutex<Vec<String>>>,
}

impl Test {
    pub fn call(&self, name: &str, args: impl Into<Value>) -> Answer {
        self.ctx.call(name, Some(&args.into()))
    }

    /// The programs `which` finds, all in /bin.
    pub fn installed(&self, programs: &[&str]) {
        *lock(&self.installed) = programs.iter().map(|p| p.to_string()).collect();
    }

    /// What was started and left alone, with what was written to it.
    pub fn spawned(&self) -> Vec<String> {
        std::mem::take(&mut *lock(&self.spawned))
    }

    /// The text of a file under `~/.config/arctis_manager`.
    pub fn config(&self, name: &str) -> String {
        std::fs::read_to_string(self.ctx.config.join(name)).unwrap_or_default()
    }

    pub fn write_config(&self, name: &str, text: &str) {
        let path = self.ctx.config.join(name);
        std::fs::create_dir_all(path.parent().unwrap()).unwrap();
        std::fs::write(path, text).unwrap();
    }
}

/// The HOME of this process, not the user's: some crates look there.
fn process_home() -> &'static Path {
    static HOME: OnceLock<PathBuf> = OnceLock::new();
    HOME.get_or_init(|| {
        let home = tempfile::tempdir().unwrap().keep();
        // SAFETY: every test comes here before it does anything else.
        unsafe {
            std::env::set_var("HOME", &home);
            for k in ["XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME", "XDG_RUNTIME_DIR"] {
                std::env::remove_var(k);
            }
            std::env::set_var("ASM_NO_CLIP_RECORDER", "1");
            // Without one, zbus would go for the user's.
            std::env::set_var("DBUS_SESSION_BUS_ADDRESS", "unix:path=/nonexistent");
        }
        home
    })
}

fn build(home: &Path) -> Test {
    let runner = Arc::new(FakeRunner::default());
    let clock = Arc::new(NoSleep::default());
    let installed = Arc::new(Mutex::new(Vec::<String>::new()));
    let which: Which = {
        let installed = installed.clone();
        Arc::new(move |n| lock(&installed).iter().any(|p| p == n).then(|| format!("/bin/{n}")))
    };
    let config = home.join(".config/arctis_manager");
    std::fs::create_dir_all(&config).unwrap();
    let dir = tempfile::tempdir().unwrap();
    let tools = Arc::new(Tools::with(runner.clone(), clock.clone(), &config));
    let services = Controller::with(runner.clone(), clock, which.clone())
        .with_init(Init::Systemd)
        .with_runtime_dir(dir.path());
    let daemon = Arc::new(FakeDaemon::default());
    let spawned = Arc::new(Mutex::new(Vec::new()));
    let mut ctx = Ctx::new(tools, Arc::new(services), Arc::new(|_| None));
    // What the tests expect is Linux; those of the Mac's say so.
    ctx.mac = false;
    ctx.home = home.into();
    ctx.xdg_config = home.join(".config");
    ctx.config = config;
    ctx.which = which;
    ctx.daemon = Box::new(Shared(daemon.clone()));
    ctx.spawn = {
        let spawned = spawned.clone();
        Box::new(move |argv, input| {
            lock(&spawned).push(format!("{}{input}", argv.join(" ")));
            Ok(())
        })
    };
    Test { dir, ctx: Arc::new(ctx), runner, daemon, installed, spawned }
}

/// The same on a Mac.
pub(crate) fn mac() -> Test {
    let mut test = ctx();
    Arc::get_mut(&mut test.ctx).expect("not shared yet").mac = true;
    test
}

/// With a HOME of its own.
pub(crate) fn ctx() -> Test {
    process_home();
    let home = tempfile::tempdir().unwrap();
    let test = build(&home.path().join("home"));
    Test { dir: home, ..test }
}

/// In the process's HOME, for what cannot be told another; one at a time.
pub(crate) fn at_home() -> (Test, MutexGuard<'static, ()>) {
    static ONE: Mutex<()> = Mutex::new(());
    let guard = lock(&ONE);
    let home = process_home();
    let _ = std::fs::remove_dir_all(home);
    (build(home), guard)
}

/// The Go tests' recording of what the Python version did.
pub(crate) fn parity(page: &str) -> Value {
    let dir = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../../go/internal/gui/server/testdata");
    let text = std::fs::read_to_string(dir.join(page).join("parity.json")).unwrap();
    Value::loads(&text).unwrap()
}

/// With every dict in the order of its keys, and whole floats as integers:
/// what JavaScript cannot tell apart is equal.
pub(crate) fn sorted(v: &Value) -> Value {
    match v {
        Value::Dict(d) => {
            let mut d: asm_base::Dict = d.iter().map(|(k, v)| (k.clone(), sorted(v))).collect();
            d.sort_keys();
            d.into()
        }
        Value::List(l) => Value::List(l.iter().map(sorted).collect()),
        Value::Float(f) if *f == f.trunc() && f.abs() < 1e15 => Value::Int(*f as i64),
        v => v.clone(),
    }
}
