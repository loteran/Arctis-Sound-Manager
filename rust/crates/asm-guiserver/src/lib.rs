//! The server behind the window's pages: it serves the front end on
//! 127.0.0.1, answers its API calls and pushes events to it.

mod app;
mod clips;
mod cycle;
mod daemon;
mod eq;
mod events;
mod headset;
mod home;
mod http;
mod jobs;
mod links;
#[cfg(target_os = "macos")]
mod macos;
mod outputs;
mod report;
mod settings;
mod shortcuts;
mod store;
mod sysdeps;
mod telemetry;
mod themes;

include!(concat!(env!("OUT_DIR"), "/web.rs"));

use asm_base::{Cmd, Output, RunError, Value, assets};
use asm_general::Settings;
use asm_pw::Tools;
use asm_svc::{Controller, Which};
use daemon::{Daemon, SessionBus};
use events::Hub;
use http::{BodyError, Exchange, Limits};
use std::collections::HashMap;
use std::io;
use std::net::TcpListener;
use std::path::{Component, Path, PathBuf};
use std::sync::atomic::AtomicUsize;
use std::sync::{Arc, Mutex, MutexGuard, OnceLock};
use std::thread::JoinHandle;

pub use asm_clips::GameName;

/// What a call returns to the page: its result, Null for none, or the text
/// of an error.
type Answer = Result<Value, String>;

/// An API call of the pages.
struct Call {
    name: &'static str,
    /// Refuse it when the request brings no arguments.
    needs_args: bool,
    run: fn(&Arc<Ctx>, &Value) -> Answer,
}

impl Call {
    const fn plain(name: &'static str, run: fn(&Arc<Ctx>, &Value) -> Answer) -> Call {
        Call { name, needs_args: false, run }
    }
    const fn with_args(name: &'static str, run: fn(&Arc<Ctx>, &Value) -> Answer) -> Call {
        Call { name, needs_args: true, run }
    }
}

const CALLS: &[&[Call]] = &[
    app::CALLS,
    themes::CALLS,
    settings::CALLS,
    jobs::CALLS,
    clips::CALLS,
    home::CALLS,
    home::profiles::CALLS,
    headset::CALLS,
    eq::CALLS,
    eq::presets::CALLS,
    eq::spatial::CALLS,
    eq::boost::CALLS,
    eq::apply::CALLS,
    eq::share::CALLS,
    report::CALLS,
    shortcuts::CALLS,
    sysdeps::CALLS,
    #[cfg(target_os = "macos")]
    macos::CALLS,
];

fn find_call(name: &str) -> Option<&'static Call> {
    CALLS.iter().copied().flatten().find(|c| c.name == name)
}

fn lock<T>(m: &Mutex<T>) -> MutexGuard<'_, T> {
    m.lock().unwrap_or_else(|e| e.into_inner())
}

/// `No such file or directory: '/path'`
fn os_error(e: &io::Error, path: &Path) -> String {
    let text = e.to_string();
    let text = text.split_once(" (os error").map_or(text.as_str(), |(t, _)| t);
    format!("{text}: '{}'", path.display())
}

/// Starts a program and leaves it alone, after writing the given text to it.
type Spawn = Box<dyn Fn(&[&str], &str) -> io::Result<()> + Send + Sync>;

/// What the calls share.
struct Ctx {
    /// On a Mac: no PipeWire, no systemd, and the daemon has the equalizer.
    mac: bool,
    home: PathBuf,
    /// `~/.config`, or `$XDG_CONFIG_HOME`.
    xdg_config: PathBuf,
    /// `~/.config/arctis_manager`.
    config: PathBuf,
    tools: Arc<Tools>,
    services: Arc<Controller>,
    which: Which,
    spawn: Spawn,
    game_name: GameName,
    daemon: Box<dyn Daemon>,
    /// What the daemon is being told meanwhile.
    background: Mutex<Vec<JoinHandle<()>>>,
    fetch: asm_updatecheck::Fetch,
    hub: Arc<Hub>,
    start_page: Mutex<Option<String>>,
    pending_import: Mutex<Option<String>>,
    jobs: jobs::Jobs,
    clips: clips::State,
    outputs: outputs::Outputs,
    home_page: home::State,
    icons: home::icons::Icons,
    eq: eq::apply::State,
    taken: report::Taken,
    shortcuts: shortcuts::State,
    sysdeps: sysdeps::State,
}

impl Ctx {
    fn new(tools: Arc<Tools>, services: Arc<Controller>, game_name: GameName) -> Ctx {
        let home = assets::home();
        let xdg = std::env::var_os("XDG_CONFIG_HOME").filter(|d| !d.is_empty());
        Ctx {
            mac: cfg!(target_os = "macos"),
            xdg_config: xdg.map_or_else(|| home.join(".config"), PathBuf::from),
            config: home.join(".config/arctis_manager"),
            home,
            tools,
            services,
            which: asm_svc::system_which(),
            spawn: Box::new(jobs::spawn_detached),
            game_name,
            daemon: Box::new(SessionBus::default()),
            background: Mutex::default(),
            fetch: Arc::new(asm_updatecheck::http_get),
            hub: Arc::default(),
            start_page: Mutex::default(),
            pending_import: Mutex::default(),
            jobs: jobs::Jobs::default(),
            clips: clips::State::default(),
            outputs: outputs::Outputs::default(),
            home_page: home::State::default(),
            icons: home::icons::Icons::default(),
            eq: eq::apply::State::default(),
            taken: report::Taken::default(),
            shortcuts: shortcuts::State::default(),
            sysdeps: sysdeps::State::default(),
        }
    }

    /// The general settings as they are now: the daemon writes them too.
    fn general(&self) -> Settings {
        Settings::load_from(self.config.join("settings/general_settings.yaml"), Some(asm_hrir::valid))
    }

    /// Runs a command, without a limit when `timeout` is None.
    fn run<S: AsRef<str>>(&self, argv: &[S], timeout: Option<f64>) -> Result<Output, RunError> {
        let cmd = Cmd::new(argv);
        self.tools.runner.run(&match timeout {
            Some(t) => cmd.timeout(t),
            None => cmd,
        })
    }

    /// A path the user may have written with `~/`.
    fn expand(&self, path: &str) -> PathBuf {
        path.strip_prefix("~/").map_or_else(|| path.into(), |rest| self.home.join(rest))
    }

    /// Has the desktop open a file or an address.
    fn open(&self, what: &str) -> io::Result<()> {
        (self.spawn)(&[if self.mac { "open" } else { "xdg-open" }, what], "")
    }

    fn call(self: &Arc<Self>, name: &str, args: Option<&Value>) -> Answer {
        let call = find_call(name).ok_or_else(|| format!("unknown call {name}"))?;
        if call.needs_args && args.is_none() {
            return Err("unexpected end of JSON input".into());
        }
        let run = || (call.run)(self, args.unwrap_or(&Value::Null));
        std::panic::catch_unwind(std::panic::AssertUnwindSafe(run)).unwrap_or_else(|_| {
            log::error!("gui server: {name} crashed");
            Err("internal error".into())
        })
    }
}

/// Where the front end is served.
#[derive(Clone, Debug)]
pub struct Served {
    /// What the window opens, with the session's token.
    pub url: String,
    /// The prefix (`http://127.0.0.1:<port>/`) of the addresses the window
    /// itself may show.
    pub origin: String,
}

/// The front end's server.
pub struct Server {
    ctx: Arc<Ctx>,
    limits: Limits,
    connections: Arc<AtomicUsize>,
}

impl Server {
    /// `tools` and `services` as the rest of the program uses them;
    /// `game_name` names clips.
    pub fn new(tools: Arc<Tools>, services: Arc<Controller>, game_name: GameName) -> Server {
        Self::over(Ctx::new(tools, services, game_name))
    }

    fn over(ctx: Ctx) -> Server {
        Server { ctx: Arc::new(ctx), limits: Limits::default(), connections: Arc::default() }
    }

    /// Listens on 127.0.0.1 and follows the daemon for the pages.
    pub fn start(&self) -> io::Result<Served> {
        let served = self.listen()?;
        let ctx = self.ctx.clone();
        std::thread::Builder::new().name("gui-daemon".into()).spawn(move || daemon::watch(ctx))?;
        if !self.ctx.mac {
            let ctx = self.ctx.clone();
            std::thread::Builder::new().name("gui-clips".into()).spawn(move || clips::sync(&ctx))?;
        }
        Ok(served)
    }

    fn listen(&self) -> io::Result<Served> {
        let listener = TcpListener::bind("127.0.0.1:0")?;
        let host = listener.local_addr()?.to_string();
        let site = Site { ctx: self.ctx.clone(), token: token()?, host: host.clone() };
        let served =
            Served { url: format!("http://{host}/?t={}", site.token), origin: format!("http://{host}/") };
        let (limits, open) = (self.limits, self.connections.clone());
        let handler = Arc::new(move |ex: &mut Exchange| site.answer(ex));
        std::thread::Builder::new()
            .name("gui-server".into())
            .spawn(move || http::run(listener, limits, open, handler))?;
        Ok(served)
    }

    /// The page a window opens with, instead of Home.
    pub fn set_start_page(&self, page: &str) {
        *lock(&self.ctx.start_page) = Some(page.into());
    }

    /// Runs one of the pages' API calls, to its end.
    pub fn call(&self, name: &str, args: Value) -> Result<Value, String> {
        self.ctx.call(name, Some(&args))
    }

    /// Applies a profile with its equalizers, for a program without the
    /// pages. `auto`: as a change of the output does it, which leaves the
    /// channels' devices, the station's display and the visible cards alone.
    pub fn apply_profile(&self, name: &str, auto: bool) -> Result<(), String> {
        let applied = self.ctx.apply_profile_fully(name, auto);
        self.finish();
        applied
    }

    /// Switches a channel to the next device of its list; the device's name.
    pub fn cycle(&self, channel: &str) -> Result<String, String> {
        self.ctx.cycle_configured(channel)
    }

    /// Sends the anonymous statistics once a day, if the user agreed to that.
    pub fn start_statistics(&self) {
        self.ctx.start_statistics();
    }

    /// Takes the shortcuts that switch devices. `notify` shows a text to the
    /// user.
    pub fn start_shortcuts(&self, notify: impl Fn(&str) + Send + Sync + 'static) {
        self.ctx.start_shortcuts(Box::new(notify));
    }

    /// Gives the shortcuts back; Hyprland would keep them.
    pub fn stop_shortcuts(&self) {
        self.ctx.stop_shortcuts();
    }

    /// Opens the dialog of these shortcuts, in the page there is or the next.
    pub fn edit_shortcuts(&self) {
        self.ctx.ask_for_shortcuts();
    }

    /// Waits for what calls left running in the background; for a program
    /// that ends after them.
    pub fn finish(&self) {
        self.ctx.finish();
    }

    /// Sends an event to the open pages.
    pub fn publish(&self, event: &str, data: Value) {
        self.ctx.hub.publish(event, data);
    }

    /// Keeps an `arctis-asm://` link for a page that has yet to load.
    pub fn set_pending_import(&self, url: &str) {
        *lock(&self.ctx.pending_import) = Some(url.into());
    }

    /// The chosen theme, every key set.
    pub fn theme_colors(&self) -> HashMap<String, String> {
        themes::colors_of(&self.ctx, &self.ctx.general().get_str("theme")).into_iter().collect()
    }
}

/// 128 random bits in hex.
fn token() -> io::Result<String> {
    let mut bytes = [0; 16];
    io::Read::read_exact(&mut std::fs::File::open("/dev/urandom")?, &mut bytes)?;
    Ok(bytes.iter().map(|b| format!("{b:02x}")).collect())
}

/// Equal, in a time that does not tell how much of it is.
fn same(a: &str, b: &str) -> bool {
    a.len() == b.len() && a.bytes().zip(b.bytes()).fold(0, |d, (a, b)| d | (a ^ b)) == 0
}

/// The path below `/img/` of a file there.
fn plain_path(path: &str) -> Option<&Path> {
    let path = Path::new(path);
    let plain = path.components().all(|c| matches!(c, Component::Normal(_)));
    (plain && !path.as_os_str().is_empty()).then_some(path)
}

/// What answers the requests.
struct Site {
    ctx: Arc<Ctx>,
    token: String,
    /// `127.0.0.1:<port>`
    host: String,
}

impl Site {
    /// The token comes once in the address and stays as a cookie, so that
    /// nothing else on this machine drives the server. The other two checks
    /// keep a web page from reaching it through the user's browser.
    fn allows(&self, ex: &mut Exchange) -> bool {
        let req = &ex.req;
        let origin = format!("http://{}", self.host);
        if req.header("host") != Some(&self.host) || req.header("origin").is_some_and(|o| o != origin) {
            return false;
        }
        if req.query("t").is_some_and(|t| same(&t, &self.token)) {
            let cookie = format!("asm={}; Path=/; HttpOnly; SameSite=Strict", self.token);
            ex.extra.push(("Set-Cookie", cookie));
            return true;
        }
        req.cookies("asm").any(|c| same(c, &self.token))
    }

    fn answer(&self, ex: &mut Exchange) -> io::Result<()> {
        if !self.allows(ex) {
            return ex.text(403, "forbidden");
        }
        let path = ex.req.path.clone();
        if let Some(name) = path.strip_prefix("/api/") {
            return self.api(ex, name);
        }
        match path.as_str() {
            "/events" => return self.ctx.hub.serve(ex),
            "/clips/file" => return clips::serve_file(&self.ctx, ex),
            "/clips/thumb" => return clips::serve_thumb(&self.ctx, ex),
            "/index.html" => return ex.send(301, &[("Location", "./")], b""),
            _ => {}
        }
        if let Some(name) = path.strip_prefix("/img/") {
            static IMAGES: OnceLock<PathBuf> = OnceLock::new();
            let dir = IMAGES.get_or_init(|| assets::dir("ASM_GUI_IMAGES", "gui/images"));
            return match plain_path(name) {
                Some(p) => ex.file(&dir.join(p), http::mime(name), &[]),
                None => ex.not_found(),
            };
        }
        let name = if path == "/" { "index.html" } else { &path[1..] };
        match FILES.binary_search_by(|(n, _)| (*n).cmp(name)) {
            Ok(i) => ex.bytes(name, FILES[i].1),
            Err(_) => ex.not_found(),
        }
    }

    fn api(&self, ex: &mut Exchange, name: &str) -> io::Result<()> {
        let reply = |ex: &mut Exchange, status, answer: Answer| {
            let text = match answer {
                Ok(Value::Null) => "{\"ok\":true}\n".to_string(),
                Ok(v) => format!("{{\"ok\":true,\"result\":{}}}\n", v.dumps_js()),
                Err(e) => format!("{{\"ok\":false,\"error\":{}}}\n", Value::from(e).dumps_js()),
            };
            ex.send(status, &[("Content-Type", "application/json")], text.as_bytes())
        };
        if find_call(name).is_none() {
            return reply(ex, 404, Err(format!("unknown call {name}")));
        }
        let mut args = None;
        if ex.req.method == "POST" {
            let body = match ex.body() {
                Ok(b) => b,
                Err(BodyError::TooLarge) => {
                    return reply(ex, 200, Err("bad arguments: request body too large".into()));
                }
                Err(BodyError::Broken(e)) => return Err(e),
            };
            let text = String::from_utf8_lossy(&body);
            if !text.trim().is_empty() {
                match Value::loads_prefix(&text) {
                    Ok((v, _)) => args = Some(v),
                    Err(e) => return reply(ex, 200, Err(format!("bad arguments: {e}"))),
                }
            }
        }
        let answer = self.ctx.call(name, args.as_ref());
        reply(ex, 200, answer)
    }
}

#[cfg(test)]
mod testing;
#[cfg(test)]
mod tests;
