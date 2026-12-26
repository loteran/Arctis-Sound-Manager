//! The Clips page's half of the capture: its lifetime, the shortcut,
//! following the game, and the state the page shows.

use crate::capture::{Capture, CaptureError, GameName};
use crate::feedback::clip_saved;
use crate::paths::name;
use crate::pipeline::FPS_CHOICES;
use crate::screencast::forget;
use crate::shortcut::ClipShortcut;
use crate::sources::{AudioTrack, sonar_sinks_present};
use crate::{general_get, general_set, set_enabled};
use asm_base::{Dict, Value, dict};
use asm_pw::Tools;
use std::io;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc::{RecvTimeoutError, Sender, channel};
use std::sync::{Arc, Mutex, MutexGuard};
use std::time::{Duration, Instant};

const TICK: Duration = Duration::from_secs(1);
const GAME_POLL: Duration = Duration::from_secs(5);
/// How long a game must be gone before it counts as over.
const GAME_GONE_GRACE_S: f64 = 45.0;
const VIDEO_STALL_S: f64 = 10.0;
/// Shown as chosen while none is.
const PAGE_DEFAULT_FPS: u32 = 60;
const BITRATE_KBPS: u32 = 20000;

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub enum StatusKind {
    #[default]
    Idle,
    /// The live read-out.
    Live,
    /// A text to translate, `key`, about `arg`.
    Key,
    /// An error's text, in `arg`.
    Error,
    /// The clip `name` was saved, at `fps`.
    Saved,
}

/// The page's status line.
#[derive(Clone, Debug, Default, PartialEq)]
pub struct Status {
    pub kind: StatusKind,
    pub key: String,
    pub arg: String,
    pub name: String,
    pub fps: f64,
    /// Marked with a warning sign.
    pub warn: bool,
}

const KINDS: [(StatusKind, &str); 5] = [
    (StatusKind::Idle, "idle"), (StatusKind::Live, "live"), (StatusKind::Key, "key"),
    (StatusKind::Error, "error"), (StatusKind::Saved, "saved"),
];

impl Status {
    fn key(key: &str) -> Self {
        Status { kind: StatusKind::Key, key: key.into(), ..Default::default() }
    }

    /// One the page made up itself.
    pub fn from_value(v: &Value) -> Self {
        let text = |k: &str| v.get(k).as_str().unwrap_or_default().to_string();
        let kind = KINDS.iter().find(|(_, n)| *n == text("kind")).map(|(k, _)| *k);
        Status {
            kind: kind.unwrap_or_default(),
            key: text("key"),
            arg: text("arg"),
            name: text("name"),
            fps: v.get("fps").as_f64().unwrap_or(0.0),
            warn: v.get("warn").truthy(),
        }
    }

    pub fn to_dict(&self) -> Dict {
        let kind = KINDS.iter().find(|(k, _)| *k == self.kind).map_or("idle", |(_, n)| n);
        let mut d = dict! {"kind" => kind};
        for (k, v) in [("key", &self.key), ("arg", &self.arg), ("name", &self.name)] {
            if !v.is_empty() {
                d.insert(k.into(), v.into());
            }
        }
        if self.fps != 0.0 {
            d.insert("fps".into(), self.fps.into());
        }
        if self.warn {
            d.insert("warn".into(), true.into());
        }
        d
    }
}

/// The read-out while capturing.
#[derive(Clone, Debug, PartialEq)]
pub struct Live {
    pub ready: f64,
    pub fps: f64,
    /// "GPU" or "CPU".
    pub path: &'static str,
    pub buffered_fps: f64,
    pub game: String,
    pub tracks: Vec<String>,
}

/// Everything the page draws from the recorder.
#[derive(Clone, Debug, PartialEq)]
pub struct State {
    pub capturing: bool,
    pub starting: bool,
    pub status: Status,
    pub live: Option<Live>,
    pub capture_fps: u32,
    pub seconds: u32,
    /// The shortcut's key, whether it is bound, and whether there is one.
    pub shortcut: String,
    pub shortcut_available: bool,
    pub shortcut_exists: bool,
    /// Changes whenever the library may have.
    pub library_version: i64,
}

impl State {
    pub fn to_dict(&self) -> Dict {
        let mut d = dict! {
            "capturing" => self.capturing, "starting" => self.starting, "status" => self.status.to_dict(),
        };
        if let Some(l) = &self.live {
            let live = dict! {
                "ready" => l.ready, "fps" => l.fps, "where" => l.path, "buffered_fps" => l.buffered_fps,
                "game" => &l.game, "tracks" => l.tracks.clone(),
            };
            d.insert("live".into(), live.into());
        }
        d.extend(dict! {
            "capture_fps" => self.capture_fps, "seconds" => self.seconds, "shortcut" => &self.shortcut,
            "shortcut_available" => self.shortcut_available, "shortcut_exists" => self.shortcut_exists,
            "library_version" => self.library_version,
        });
        d
    }
}

/// What the recorder drives: a [`Capture`], or a stand-in in tests.
pub trait Capturer: Send + Sync {
    /// Also starts a running one anew.
    fn start(&self) -> Result<(), CaptureError>;
    fn stop(&self);
    fn save_clip(&self, seconds: f64) -> Option<PathBuf>;
    fn last_clip_fps(&self) -> Option<f64>;
    fn ready_s(&self) -> f64;
    fn fps(&self) -> f64;
    fn buffered_fps(&self) -> f64;
    fn video_path_label(&self) -> &'static str;
    fn audio_tracks(&self) -> Vec<AudioTrack>;
    fn audio_sources_changed(&self) -> bool;
    fn recording_without_sonar(&self) -> bool;
    fn video_stalled_s(&self) -> f64;
    fn stream_lost(&self) -> bool;
    fn failure(&self) -> Option<String>;
    fn max_fps(&self) -> u32;
    fn set_max_fps(&self, fps: u32);
    fn is_window(&self) -> bool;
    fn set_window(&self, window: bool);
}

macro_rules! forward {
    ($($f:ident($($a:ident: $t:ty),*) $(-> $r:ty)?;)*) => {
        $(fn $f(&self $(, $a: $t)*) $(-> $r)? { Capture::$f(self $(, $a)*) })*
    };
}

impl Capturer for Capture {
    fn save_clip(&self, seconds: f64) -> Option<PathBuf> {
        Capture::save_clip(self, seconds, None)
    }
    forward! {
        start() -> Result<(), CaptureError>;
        stop();
        last_clip_fps() -> Option<f64>;
        ready_s() -> f64;
        fps() -> f64;
        buffered_fps() -> f64;
        video_path_label() -> &'static str;
        audio_tracks() -> Vec<AudioTrack>;
        audio_sources_changed() -> bool;
        recording_without_sonar() -> bool;
        video_stalled_s() -> f64;
        stream_lost() -> bool;
        failure() -> Option<String>;
        max_fps() -> u32;
        set_max_fps(fps: u32);
        is_window() -> bool;
        set_window(window: bool);
    }
}

/// The recorder's surroundings.
pub trait Backend: Send + Sync {
    fn new_capture(
        &self, history_s: f64, fps: Option<u32>, window: bool, game: Option<String>,
    ) -> Result<Arc<dyn Capturer>, CaptureError>;
    /// The game running now, if one surely is.
    fn game(&self) -> Option<String>;
    fn sonar_present(&self) -> bool;
    fn setting(&self, name: &str) -> Value;
    fn set_setting(&self, name: &str, value: Value) -> io::Result<()>;
    fn announce(&self, clip: &Path);
    fn monotonic(&self) -> f64;
}

/// The real ones.
struct Desktop {
    tools: Arc<Tools>,
    game_name: GameName,
}

impl Backend for Desktop {
    fn new_capture(
        &self, history_s: f64, fps: Option<u32>, window: bool, game: Option<String>,
    ) -> Result<Arc<dyn Capturer>, CaptureError> {
        let (tools, name) = (self.tools.clone(), self.game_name.clone());
        Ok(Arc::new(Capture::new(tools, name, history_s, fps, BITRATE_KBPS, window, game)?))
    }
    fn game(&self) -> Option<String> {
        (self.game_name)(true)
    }
    fn sonar_present(&self) -> bool {
        sonar_sinks_present(&self.tools)
    }
    fn setting(&self, name: &str) -> Value {
        general_get(name)
    }
    fn set_setting(&self, name: &str, value: Value) -> io::Result<()> {
        general_set(name, value)
    }
    fn announce(&self, clip: &Path) {
        clip_saved(&*self.tools.runner, clip);
    }
    fn monotonic(&self) -> f64 {
        self.tools.clock.monotonic()
    }
}

/// Whether the capture starts with a game by itself.
pub fn autostart_enabled() -> bool {
    general_get("clips_autostart").truthy()
}

/// Whether only windows are offered for capture.
pub fn capture_window_enabled() -> bool {
    general_get("clips_capture_window").truthy()
}

/// Stopped by hand while `game` was running: following the game leaves the
/// capture off until that game is over.
struct UserStopped {
    game: String,
    gone_since: Option<f64>,
}

struct Inner {
    capture: Option<Arc<dyn Capturer>>,
    error: Option<String>,
    starting: bool,
    /// The capture being started: the source picker can stay open for
    /// minutes.
    coming: Option<Arc<dyn Capturer>>,
    /// Told to stop meanwhile.
    abort_start: bool,
    status: Status,
    seconds: u32,
    capture_fps: u32,
    game: Option<String>,
    auto_started: bool,
    game_gone_since: Option<f64>,
    /// The game autostart is not tried again for.
    autostart_failed_for: Option<String>,
    user_stopped: Option<UserStopped>,
    shortcut: Option<Arc<ClipShortcut>>,
    library_version: i64,
    closing: bool,
    /// Dropped to end the timers.
    timers: Option<Sender<()>>,
}

impl Inner {
    fn is_current(&self, c: &Arc<dyn Capturer>) -> bool {
        self.capture.as_ref().is_some_and(|x| std::ptr::addr_eq(Arc::as_ptr(x), Arc::as_ptr(c)))
    }

    /// Back to what the recorder's state says.
    fn update_status(&mut self) {
        self.status = match (&self.error, &self.capture) {
            (Some(e), _) => {
                Status { kind: StatusKind::Error, arg: e.clone(), warn: true, ..Default::default() }
            }
            (None, None) => Status::default(),
            (None, Some(_)) => Status { kind: StatusKind::Live, ..Default::default() },
        };
    }
}

/// The page's capture controller. Its methods may wait for the user or for
/// commands; none does so holding a lock another needs.
pub struct Recorder {
    backend: Box<dyn Backend>,
    publish: Box<dyn Fn(State) + Send + Sync>,
    inner: Mutex<Inner>,
    /// One game poll, and one save, at a time; another meanwhile is dropped.
    polling: AtomicBool,
    saving: AtomicBool,
}

/// Holds a flag for as long as it lives.
struct Busy<'a>(&'a AtomicBool);

impl<'a> Busy<'a> {
    fn take(flag: &'a AtomicBool) -> Option<Self> {
        (!flag.swap(true, Ordering::Acquire)).then(|| Busy(flag))
    }
}

impl Drop for Busy<'_> {
    fn drop(&mut self) {
        self.0.store(false, Ordering::Release);
    }
}

impl Recorder {
    /// `publish` is given the state whenever it changes, on any thread.
    pub fn new(
        tools: Arc<Tools>, game_name: GameName, publish: impl Fn(State) + Send + Sync + 'static,
    ) -> Arc<Recorder> {
        Self::with_backend(Desktop { tools, game_name }, publish)
    }

    pub fn with_backend(
        backend: impl Backend + 'static, publish: impl Fn(State) + Send + Sync + 'static,
    ) -> Arc<Recorder> {
        let r = Recorder {
            backend: Box::new(backend),
            publish: Box::new(publish),
            inner: Mutex::new(Inner {
                capture: None,
                error: None,
                starting: false,
                coming: None,
                abort_start: false,
                status: Status::default(),
                seconds: 30,
                capture_fps: PAGE_DEFAULT_FPS,
                game: None,
                auto_started: false,
                game_gone_since: None,
                autostart_failed_for: None,
                user_stopped: None,
                shortcut: None,
                library_version: 0,
                closing: false,
                timers: None,
            }),
            polling: AtomicBool::new(false),
            saving: AtomicBool::new(false),
        };
        if let Some(fps) = r.chosen_fps() {
            r.lock().capture_fps = fps;
        }
        Arc::new(r)
    }

    fn lock(&self) -> MutexGuard<'_, Inner> {
        self.inner.lock().unwrap_or_else(|e| e.into_inner())
    }

    /// Starts the status and game timers, and binds the shortcut.
    pub fn run(self: &Arc<Self>) {
        let (tx, stop) = channel();
        let shortcut = Arc::new(ClipShortcut::default());
        {
            let mut st = self.lock();
            if st.closing || st.timers.is_some() {
                return;
            }
            st.timers = Some(tx);
            st.shortcut = Some(shortcut.clone());
        }
        let me = Arc::downgrade(self);
        std::thread::spawn(move || {
            let (pressed, changed) = (me.clone(), me.clone());
            // Off the thread of the portal's signals: a save must not hold
            // those up.
            let on_press = move || {
                if let Some(r) = pressed.upgrade() {
                    std::thread::spawn(move || r.on_shortcut());
                }
            };
            let on_change = move || {
                if let Some(r) = changed.upgrade() {
                    r.publish();
                }
            };
            shortcut.bind(on_press, on_change);
            if let Some(r) = me.upgrade() {
                r.publish();
            }
        });
        let me = Arc::downgrade(self);
        std::thread::spawn(move || {
            let mut polled: Option<Instant> = None;
            loop {
                let Some(r) = me.upgrade() else { return };
                if polled.is_none_or(|t| t.elapsed() >= GAME_POLL) {
                    polled = Some(Instant::now());
                    r.poll_game();
                }
                r.tick();
                drop(r);
                if stop.recv_timeout(TICK) != Err(RecvTimeoutError::Timeout) {
                    return;
                }
            }
        });
    }

    /// Releases the capture and the shortcut, for good.
    pub fn shutdown(&self) {
        let shortcut = {
            let mut st = self.lock();
            if std::mem::replace(&mut st.closing, true) {
                return;
            }
            st.timers = None;
            st.shortcut.take()
        };
        self.stop_capture();
        if let Some(s) = shortcut {
            s.close();
        }
    }

    fn publish(&self) {
        (self.publish)(self.state());
    }

    pub fn state(&self) -> State {
        let (mut state, capture, game, shortcut) = {
            let st = self.lock();
            let state = State {
                capturing: st.capture.is_some(),
                starting: st.starting,
                status: st.status.clone(),
                live: None,
                capture_fps: st.capture_fps,
                seconds: st.seconds,
                shortcut: String::new(),
                shortcut_available: false,
                shortcut_exists: st.shortcut.is_some(),
                library_version: st.library_version,
            };
            (state, st.capture.clone(), st.game.clone(), st.shortcut.clone())
        };
        if let Some(s) = shortcut {
            state.shortcut = s.current_trigger();
            state.shortcut_available = s.available();
        }
        if state.status.kind == StatusKind::Live {
            match capture {
                None => state.status = Status::default(),
                Some(c) => {
                    state.live = Some(Live {
                        ready: c.ready_s(),
                        fps: c.fps(),
                        path: c.video_path_label(),
                        buffered_fps: c.buffered_fps(),
                        game: game.unwrap_or_default(),
                        tracks: c.audio_tracks().into_iter().map(|t| t.name).collect(),
                    });
                }
            }
        }
        state
    }

    /// While capturing, the status line is the live read-out once a second.
    fn tick(&self) {
        let Some(c) = self.lock().capture.clone() else { return };
        if let Some(why) = c.failure() {
            self.fail(&c, why);
            return;
        }
        self.lock().update_status();
        self.publish();
    }

    /// `c` cannot go on: stops it and shows why. Following the game does not
    /// bring it back either, or the source picker could keep coming.
    fn fail(&self, c: &Arc<dyn Capturer>, why: String) {
        {
            let mut st = self.lock();
            if !st.is_current(c) {
                return;
            }
            st.error = Some(why);
            st.autostart_failed_for = st.game.clone();
        }
        self.stop_capture();
    }

    pub fn set_status(&self, s: Status) {
        self.lock().status = s;
        self.publish();
    }

    /// The length of a clip, 5 to 300 seconds.
    pub fn set_seconds(&self, n: i64) {
        self.lock().seconds = n.clamp(5, 300) as u32;
    }

    /// The Start / Stop button.
    pub fn toggle(&self) {
        let on = {
            let mut st = self.lock();
            st.autostart_failed_for = None;
            st.auto_started = false;
            let game = st.game.clone().filter(|_| st.capture.is_some());
            st.user_stopped = game.map(|game| UserStopped { game, gone_since: None });
            st.capture.is_some()
        };
        if on {
            log::info!("clips: capture stopped by hand");
            self.stop_capture();
        } else {
            log::info!("clips: capture started by hand");
            let _ = self.start_capture();
        }
    }

    /// The rate ceiling picked by hand.
    fn chosen_fps(&self) -> Option<u32> {
        let fps = self.backend.setting("clips_fps").as_i64()?;
        FPS_CHOICES.into_iter().find(|c| *c as i64 == fps)
    }

    /// Starts a capture; false when it did not come up, None when another
    /// start or capture was there first.
    fn start_capture(&self) -> Option<bool> {
        let (history, game) = {
            let mut st = self.lock();
            if st.starting || st.closing || st.capture.is_some() {
                return None;
            }
            st.starting = true;
            st.abort_start = false;
            st.status = Status::key("clips_starting");
            (f64::from(st.seconds * 2).max(90.0), st.game.clone())
        };
        self.publish();

        let fps = self.chosen_fps();
        let window = self.backend.setting("clips_capture_window").truthy();
        let started = self.backend.new_capture(history, fps, window, game).and_then(|c| {
            {
                let mut st = self.lock();
                if st.abort_start {
                    return Err(CaptureError::Superseded);
                }
                st.coming = Some(c.clone());
            }
            c.start().map(|_| c)
        });

        let up = {
            let mut st = self.lock();
            st.starting = false;
            st.coming = None;
            let aborted = st.closing || st.abort_start;
            st.error = None;
            let mut unwanted = None;
            match started {
                Ok(c) if aborted => {
                    log::info!("clips: stopped while the capture was starting — releasing it");
                    unwanted = Some(c);
                }
                Ok(c) => {
                    if fps.is_none() && FPS_CHOICES.contains(&c.max_fps()) {
                        st.capture_fps = c.max_fps();
                    }
                    st.capture = Some(c);
                }
                Err(_) if aborted => {}
                Err(e) => {
                    log::warn!("could not start clip capture: {e}");
                    st.error = Some(e.to_string());
                }
            }
            st.update_status();
            let up = st.capture.is_some();
            drop(st);
            if let Some(c) = unwanted {
                c.stop();
            }
            up
        };
        self.publish();
        Some(up)
    }

    fn stop_capture(&self) {
        let (capture, coming) = {
            let mut st = self.lock();
            st.abort_start = st.starting;
            let capture = st.capture.take();
            st.update_status();
            (capture, st.coming.clone())
        };
        for c in capture.into_iter().chain(coming) {
            c.stop();
        }
        self.publish();
    }

    /// Starts `c` anew; `what` says what for if that fails.
    fn restart(&self, c: &Arc<dyn Capturer>, what: &str) {
        match c.start() {
            Ok(()) => {
                let current = {
                    let mut st = self.lock();
                    let current = st.is_current(c);
                    if current {
                        st.error = None;
                        st.update_status();
                    }
                    current
                };
                if current {
                    self.publish();
                } else {
                    c.stop(); // stopped meanwhile: this brought it back
                }
            }
            // Whoever stopped or restarted it sees to the rest.
            Err(CaptureError::Superseded) => {}
            Err(e) => {
                log::warn!("{what}: {e}");
                self.fail(c, e.to_string());
            }
        }
    }

    fn capture(&self) -> Option<Arc<dyn Capturer>> {
        self.lock().capture.clone()
    }

    fn persist(&self, name: &str, value: Value) {
        if let Err(e) = self.backend.set_setting(name, value) {
            log::warn!("could not persist {name}: {e}");
        }
    }

    /// Forgets the source picked, and asks again if capturing.
    pub fn change_source(&self) {
        log::info!("clips: asking for the capture source again");
        forget();
        match self.capture() {
            Some(c) => self.restart(&c, "could not re-open the capture source"),
            None => self.set_status(Status::key("clips_source_forgotten")),
        }
    }

    /// Switches between offering screens and windows, or windows alone.
    pub fn source_kind_changed(&self, window: bool) {
        self.persist("clips_capture_window", window.into());
        if let Some(c) = self.capture() {
            c.set_window(window);
        }
        self.change_source();
    }

    /// Remembers the rate ceiling and rebuilds a running capture on it.
    pub fn fps_changed(&self, fps: u32) {
        let fps = if fps == 0 { PAGE_DEFAULT_FPS } else { fps };
        self.persist("clips_fps", fps.into());
        self.lock().capture_fps = fps;
        match self.capture() {
            Some(c) => {
                c.set_max_fps(fps);
                self.restart(&c, &format!("could not rebuild the capture at {fps} fps"));
            }
            None => self.publish(),
        }
    }

    pub fn autostart_toggled(&self, on: bool) {
        self.persist("clips_autostart", on.into());
        {
            let mut st = self.lock();
            st.game_gone_since = None;
            st.user_stopped = None;
        }
        if on {
            self.poll_game();
        }
    }

    /// The page's switch going off: stops, and switches Clips off.
    pub fn power_off(&self) {
        self.stop_capture();
        set_enabled(false);
    }

    /// Writes the last seconds.
    pub fn save(&self) {
        let Some(_saving) = Busy::take(&self.saving) else { return };
        let (capture, seconds) = {
            let st = self.lock();
            (st.capture.clone(), st.seconds)
        };
        let Some(c) = capture else { return };
        let Some(path) = c.save_clip(seconds.into()) else {
            self.set_status(Status::key("clips_not_ready"));
            return;
        };
        {
            let mut st = self.lock();
            st.library_version += 1;
            let fps = c.last_clip_fps().unwrap_or(0.0);
            st.status =
                Status { kind: StatusKind::Saved, name: name(&path), fps, ..Default::default() };
        }
        self.publish();
        self.backend.announce(&path);
    }

    /// The library is due for a refresh.
    pub fn note_library_changed(&self) {
        self.lock().library_version += 1;
        self.publish();
    }

    fn on_shortcut(&self) {
        if self.capture().is_some() {
            self.save();
        } else {
            log::warn!("clip shortcut pressed, but the capture is off");
            self.set_status(Status::key("clips_shortcut_idle"));
        }
    }

    /// Opens the desktop's shortcut editor.
    pub fn configure_shortcut(&self) {
        let shortcut = self.lock().shortcut.clone();
        if shortcut.is_some_and(|s| !s.configure()) {
            self.set_status(Status::key("clips_shortcut_no_editor"));
        }
    }

    // ── following the game ──────────────────────────────────────────────────

    /// Rebuilds a running capture whose sources are not what they were.
    fn mend(&self, game: bool) {
        let Some(c) = self.capture() else { return };
        if c.recording_without_sonar() && self.backend.sonar_present() {
            log::info!("Sonar channels are up — rebuilding the capture with them");
            self.restart(&c, "could not rebuild the capture on the Sonar channels");
        } else if c.audio_sources_changed() {
            log::info!("audio sources were recreated — rebuilding the capture on them");
            self.restart(&c, "could not rebuild the capture on the new sources");
        }

        let Some(c) = self.capture() else { return };
        let stalled = c.video_stalled_s();
        if !c.stream_lost() && stalled < VIDEO_STALL_S {
            return;
        }
        if !game && (self.lock().auto_started || c.is_window()) {
            log::info!("screencast ended with no game running — stopping the capture");
            self.stop_capture();
            return;
        }
        log::warn!("no video for {stalled:.0}s — rebuilding the capture");
        self.restart(&c, "could not rebuild the stalled capture");
    }

    /// Starts the capture when a game shows up, and stops one it started
    /// itself once the game has been gone for a while.
    pub fn poll_game(&self) {
        let Some(_polling) = Busy::take(&self.polling) else { return };
        {
            let st = self.lock();
            if st.closing || st.starting {
                return;
            }
        }
        let game = self.backend.game();
        self.lock().game = game.clone();
        self.mend(game.is_some());
        if !self.backend.setting("clips_autostart").truthy() {
            return;
        }

        let now = self.backend.monotonic();
        let mut st = self.lock();
        if let Some(stopped) = &mut st.user_stopped {
            match &game {
                Some(g) if *g == stopped.game => {
                    stopped.gone_since = None;
                    return;
                }
                Some(_) => st.user_stopped = None,
                None => {
                    if now - *stopped.gone_since.get_or_insert(now) >= GAME_GONE_GRACE_S {
                        st.user_stopped = None;
                    }
                }
            }
        }
        let Some(game) = game else {
            if st.capture.is_none() || !st.auto_started {
                return;
            }
            if now - *st.game_gone_since.get_or_insert(now) >= GAME_GONE_GRACE_S {
                log::info!("clips: no game for {GAME_GONE_GRACE_S:.0}s — stopping the capture");
                st.game_gone_since = None;
                st.auto_started = false;
                drop(st);
                self.stop_capture();
            }
            return;
        };
        st.game_gone_since = None;
        if st.capture.is_some() || st.autostart_failed_for.as_ref() == Some(&game) {
            return;
        }
        drop(st);
        log::info!("clips: '{game}' is playing — starting the capture");
        let Some(up) = self.start_capture() else { return };
        let mut st = self.lock();
        if up {
            st.auto_started = true;
            st.autostart_failed_for = None;
        } else {
            let why = st.error.clone().unwrap_or_else(|| "stopped".into());
            log::warn!(
                "clips: could not autostart the capture for '{game}' ({why}) — not retrying until the game changes or you start it yourself"
            );
            st.autostart_failed_for = Some(game);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::mpsc::Receiver;

    /// A capture whose start waits for `gate` (the source picker).
    #[derive(Default)]
    struct Fake {
        gate: Mutex<Option<Receiver<()>>>,
        starts: Mutex<u32>,
        stopped: AtomicBool,
        on_start: Mutex<Option<Box<dyn FnOnce() + Send>>>,
        refuse: Mutex<Option<CaptureError>>,
        failure: Mutex<Option<String>>,
        lost: AtomicBool,
        window: AtomicBool,
        saves: Mutex<u32>,
    }

    impl Capturer for Fake {
        fn start(&self) -> Result<(), CaptureError> {
            if let Some(g) = self.gate.lock().unwrap().take() {
                let _ = g.recv();
            }
            *self.starts.lock().unwrap() += 1;
            if let Some(f) = self.on_start.lock().unwrap().take() {
                f();
            }
            self.stopped.store(false, Ordering::Relaxed);
            self.lost.store(false, Ordering::Relaxed);
            self.refuse.lock().unwrap().take().map_or(Ok(()), Err)
        }
        fn stop(&self) {
            self.stopped.store(true, Ordering::Relaxed);
        }
        fn save_clip(&self, _: f64) -> Option<PathBuf> {
            *self.saves.lock().unwrap() += 1;
            std::thread::sleep(Duration::from_millis(100));
            Some("/v/a.mkv".into())
        }
        fn last_clip_fps(&self) -> Option<f64> {
            Some(59.9)
        }
        fn ready_s(&self) -> f64 {
            1.0
        }
        fn fps(&self) -> f64 {
            60.0
        }
        fn buffered_fps(&self) -> f64 {
            60.0
        }
        fn video_path_label(&self) -> &'static str {
            "GPU"
        }
        fn audio_tracks(&self) -> Vec<AudioTrack> {
            vec![AudioTrack { name: "Game".into(), source: "x".into() }]
        }
        fn audio_sources_changed(&self) -> bool {
            false
        }
        fn recording_without_sonar(&self) -> bool {
            false
        }
        fn video_stalled_s(&self) -> f64 {
            0.0
        }
        fn stream_lost(&self) -> bool {
            self.lost.load(Ordering::Relaxed)
        }
        fn failure(&self) -> Option<String> {
            self.failure.lock().unwrap().clone()
        }
        fn max_fps(&self) -> u32 {
            30
        }
        fn set_max_fps(&self, _: u32) {}
        fn is_window(&self) -> bool {
            self.window.load(Ordering::Relaxed)
        }
        fn set_window(&self, _: bool) {}
    }

    #[derive(Default)]
    struct World {
        capture: Arc<Fake>,
        autostart: bool,
        game: Mutex<Option<String>>,
        now: Mutex<f64>,
        announced: Mutex<Vec<PathBuf>>,
        histories: Mutex<Vec<f64>>,
    }

    impl Backend for Arc<World> {
        fn new_capture(
            &self, history_s: f64, _: Option<u32>, _: bool, _: Option<String>,
        ) -> Result<Arc<dyn Capturer>, CaptureError> {
            self.histories.lock().unwrap().push(history_s);
            Ok(self.capture.clone())
        }
        fn game(&self) -> Option<String> {
            self.game.lock().unwrap().clone()
        }
        fn sonar_present(&self) -> bool {
            true
        }
        fn setting(&self, name: &str) -> Value {
            if name == "clips_autostart" { self.autostart.into() } else { Value::Null }
        }
        fn set_setting(&self, _: &str, _: Value) -> io::Result<()> {
            Ok(())
        }
        fn announce(&self, clip: &Path) {
            self.announced.lock().unwrap().push(clip.into());
        }
        fn monotonic(&self) -> f64 {
            *self.now.lock().unwrap()
        }
    }

    fn recorder(autostart: bool) -> (Arc<Recorder>, Arc<World>) {
        let w = Arc::new(World { autostart, ..Default::default() });
        (Recorder::with_backend(w.clone(), |_| {}), w)
    }

    /// Polls with `game` running, `after` seconds later: capturing then?
    fn poll(r: &Recorder, w: &World, game: &str, after: f64) -> bool {
        *w.game.lock().unwrap() = Some(game.to_string()).filter(|g| !g.is_empty());
        *w.now.lock().unwrap() += after;
        r.poll_game();
        r.state().capturing
    }

    #[test]
    fn switched_off_while_the_picker_is_open() {
        for off in [Recorder::shutdown, Recorder::stop_capture] {
            let (r, w) = recorder(false);
            let (open, gate) = channel();
            *w.capture.gate.lock().unwrap() = Some(gate);
            let starting = std::thread::spawn({
                let r = r.clone();
                move || r.toggle()
            });
            while r.lock().coming.is_none() {
                std::thread::sleep(Duration::from_millis(1));
            }
            assert!(r.state().starting);
            off(&r);
            // The one waiting is told, so that it can close the picker.
            assert!(w.capture.stopped.load(Ordering::Relaxed));
            open.send(()).unwrap();
            starting.join().unwrap();
            assert!(w.capture.stopped.load(Ordering::Relaxed) && !r.state().capturing);
            assert_eq!(r.state().status.kind, StatusKind::Idle);
        }
    }

    #[test]
    fn stopped_during_a_restart() {
        let (r, w) = recorder(false);
        r.toggle();
        let stop = r.clone();
        *w.capture.on_start.lock().unwrap() = Some(Box::new(move || stop.stop_capture()));
        r.change_source_of_running();
        assert!(w.capture.stopped.load(Ordering::Relaxed), "the restart brought it back");
    }

    impl Recorder {
        /// [`Recorder::change_source`] without the user's token file.
        fn change_source_of_running(&self) {
            if let Some(c) = self.capture() {
                self.restart(&c, "");
            }
        }
    }

    #[test]
    fn a_manual_stop_holds_until_the_game_is_over() {
        let (r, w) = recorder(true);
        assert!(poll(&r, &w, "A", 5.0), "the game did not start the capture");
        r.toggle();
        for g in ["A", "", "A"] {
            assert!(!poll(&r, &w, g, 5.0), "a manual stop was undone while the game still ran");
        }
        assert!(poll(&r, &w, "B", 5.0), "another game must start it again");
        r.toggle();
        poll(&r, &w, "", 5.0);
        poll(&r, &w, "", GAME_GONE_GRACE_S + 1.0);
        assert!(poll(&r, &w, "B", 5.0), "the same game, started anew, must start it again");
    }

    #[test]
    fn stops_a_while_after_the_game() {
        let (r, w) = recorder(true);
        assert!(poll(&r, &w, "A", 5.0));
        assert!(poll(&r, &w, "", 5.0) && poll(&r, &w, "", 40.0));
        assert!(poll(&r, &w, "A", 1.0) && poll(&r, &w, "", 1.0), "the wait starts over");
        assert!(poll(&r, &w, "", 44.0) && !poll(&r, &w, "", 2.0));
        // Started by hand, it stays on without a game.
        r.toggle();
        assert!(poll(&r, &w, "", 100.0) && poll(&r, &w, "", 100.0));
    }

    #[test]
    fn a_dead_capture_is_shown_and_not_tried_again() {
        let (r, w) = recorder(true);
        assert!(poll(&r, &w, "A", 5.0));
        *w.capture.failure.lock().unwrap() = Some("no such node".into());
        r.tick();
        let s = r.state();
        assert!(!s.capturing && w.capture.stopped.load(Ordering::Relaxed));
        assert_eq!((s.status.kind, &*s.status.arg, s.status.warn), (StatusKind::Error, "no such node", true));
        assert!(!poll(&r, &w, "A", 5.0));
        assert_eq!(*w.capture.starts.lock().unwrap(), 1);
        *w.capture.failure.lock().unwrap() = None;
        assert!(poll(&r, &w, "B", 5.0), "another game gets its own try");
    }

    #[test]
    fn a_refused_picker_is_not_opened_again() {
        let (r, w) = recorder(true);
        let refuse = || Some(CaptureError::Unavailable("Start: portal returned 1 (cancelled)".into()));
        *w.capture.refuse.lock().unwrap() = refuse();
        assert!(!poll(&r, &w, "A", 5.0));
        assert!(!poll(&r, &w, "A", 5.0));
        assert_eq!(*w.capture.starts.lock().unwrap(), 1);
        assert_eq!(r.state().status.arg, "Start: portal returned 1 (cancelled)");
        // The same once running: the restart is refused, then nothing.
        assert!(poll(&r, &w, "B", 5.0));
        *w.capture.refuse.lock().unwrap() = refuse();
        w.capture.lost.store(true, Ordering::Relaxed);
        assert!(!poll(&r, &w, "B", 5.0));
        assert!(!poll(&r, &w, "B", 5.0));
        assert_eq!(*w.capture.starts.lock().unwrap(), 3);
    }

    #[test]
    fn a_window_closed_with_the_game_is_not_asked_for_again() {
        let (r, w) = recorder(false);
        r.toggle();
        w.capture.window.store(true, Ordering::Relaxed);
        w.capture.lost.store(true, Ordering::Relaxed);
        assert!(!poll(&r, &w, "", 5.0));
        assert_eq!(*w.capture.starts.lock().unwrap(), 1);
    }

    #[test]
    fn saves_once_at_a_time() {
        let (r, w) = recorder(false);
        r.on_shortcut();
        assert_eq!(r.state().status.key, "clips_shortcut_idle");
        r.set_seconds(60);
        r.toggle();
        std::thread::scope(|s| {
            for _ in 0..3 {
                s.spawn(|| r.on_shortcut());
            }
        });
        assert_eq!(*w.capture.saves.lock().unwrap(), 1);
        assert_eq!(*w.histories.lock().unwrap(), [120.0]);
        assert_eq!(*w.announced.lock().unwrap(), [Path::new("/v/a.mkv")]);
        let s = r.state();
        assert_eq!((s.library_version, s.capture_fps), (1, 30));
        let status = dict! {"kind" => "saved", "name" => "a.mkv", "fps" => 59.9};
        assert_eq!(s.status.to_dict(), status);
        assert_eq!(Status::from_value(&status.into()), s.status);
    }

    #[test]
    fn state_as_the_page_reads_it() {
        let (r, _) = recorder(false);
        let idle = r#"{"capturing": false, "starting": false, "status": {"kind": "idle"}, "capture_fps": 60, "seconds": 30, "shortcut": "", "shortcut_available": false, "shortcut_exists": false, "library_version": 0}"#;
        assert_eq!(Value::Dict(r.state().to_dict()).dumps(), idle);
        r.toggle();
        let live = Value::Dict(r.state().to_dict()).get("live").dumps();
        assert_eq!(
            live,
            r#"{"ready": 1.0, "fps": 60.0, "where": "GPU", "buffered_fps": 60.0, "game": "", "tracks": ["Game"]}"#
        );
    }
}
