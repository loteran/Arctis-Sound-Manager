//! Keeps a headset attached: sets it up when it is plugged in, polls its
//! status, gives it its settings back when it comes on again, and starts over
//! when it leaves the bus, hangs, or the computer sleeps.

#[cfg(target_os = "macos")]
pub mod macos;
mod power;
mod status;
mod system;

pub use system::{Headphones, Interface, Sound};

use asm_base::activity::{self, Kind};
use asm_base::{Clock, RealClock, Value};
use asm_core::task::{guarded, spawn};
use asm_core::timed_out;
use asm_device::{AttachError, Engine};
use asm_general::Settings;
use asm_hidraw::{HidError, Holder};
use std::io;
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Condvar, Mutex, MutexGuard, OnceLock, PoisonError};
use std::time::{Duration, Instant};

const RADIO_PROBES: u32 = 10;
/// A failing status poll is logged once, then about every minute.
const LOG_EVERY: u32 = 30;
/// So many status requests in a row without an answer: the headset hangs.
const WEDGED_POLLS: u32 = 5;
/// The graph changes in bursts.
const GRAPH_GAP: Duration = Duration::from_millis(250);

/// The PipeWire half of the daemon.
pub trait Audio: Send + Sync {
    /// Sets the channels up for a headset just attached, before it takes any
    /// command. False when its sound card is not there yet.
    fn configure(&self, e: &Arc<Engine>) -> bool;
    /// The headset has its settings.
    fn finish(&self, e: &Arc<Engine>);
    /// Gives the display back; comes before the headset is released.
    fn stop_screen(&self);
    /// The headset went away.
    fn teardown(&self);
    /// No headset was found.
    fn no_device(&self);
    /// Whether [`Audio::no_device`] has something to look for in the graph.
    fn awaits_output(&self) -> bool;
    fn on_status_key(&self, e: &Engine, key: &str, value: &Value);
    /// Puts the default output right after the computer slept.
    fn reconcile_routing(&self);
}

/// The headsets on the USB bus.
pub trait Headsets: Send + Sync {
    fn attach(&self, preferred: &str) -> Result<Arc<Engine>, AttachError>;
    /// Other programs that have the headset open.
    fn holders(&self, usb_path: &str) -> Vec<Holder>;
    fn reset(&self, usb_path: &str) -> io::Result<()>;
}

/// How long things take.
#[derive(Clone, Copy)]
pub struct Pace {
    pub poll: Duration,
    pub attach_retry: Duration,
    pub configure_retry: Duration,
    /// From the headset coming on until its settings are sent again.
    pub replay_settle: Duration,
    /// Settings sent this recently are not sent again.
    pub replay_min_interval: Duration,
    pub reset_min_interval: Duration,
    pub reset_settle: Duration,
    pub resume_probe: Duration,
    pub resume_configure: Duration,
    /// After a wake: until the routing is looked at, and again.
    pub wake_checks: [Duration; 2],
}

impl Default for Pace {
    fn default() -> Self {
        let s = Duration::from_secs;
        Pace {
            poll: s(2),
            attach_retry: s(2),
            configure_retry: s(5),
            replay_settle: Duration::from_millis(1500),
            replay_min_interval: s(5),
            reset_min_interval: s(60),
            reset_settle: s(2),
            resume_probe: s(3),
            resume_configure: s(12),
            wake_checks: [s(3), s(5)],
        }
    }
}

#[derive(Default)]
struct State {
    stop: bool,
    engine: Option<Arc<Engine>>,
    /// The headset is set up.
    ready: bool,
    was_online: bool,
    replaying: bool,
    /// Why reading the headset ended.
    gone: Option<Result<(), HidError>>,
    graph_changed: bool,
    graph_next: Option<Instant>,
    /// What was last published.
    status: String,
    /// The attach error last logged.
    attach_error: String,

    sleeping: bool,
    /// The headset leaves for a moment only: its channels stay.
    keep_audio: bool,
    /// How many headsets were set up.
    setups: u64,
    /// Reset since the last sleep.
    reset_after_resume: bool,
    /// One reset per hang (#299): when it did not help, another would only
    /// throw the headset off the bus again.
    wedged_reset_spent: bool,
    last_reset: Option<Instant>,
}

enum Event {
    Stop,
    Gone(Result<(), HidError>),
    Graph,
    Time,
}

type OnStatus = Box<dyn Fn(&str) + Send + Sync>;

pub struct Daemon {
    audio: Arc<dyn Audio>,
    headsets: Arc<dyn Headsets>,
    general: Arc<Settings>,
    pace: Pace,
    /// Remembers the resets for a bug report.
    reset_log: PathBuf,
    on_status: OnceLock<OnStatus>,
    state: Mutex<State>,
    changed: Condvar,
    stop: Arc<AtomicBool>,
}

impl Daemon {
    pub fn new(
        audio: Arc<dyn Audio>, headsets: Arc<dyn Headsets>, general: Arc<Settings>, pace: Pace,
        config_dir: PathBuf,
    ) -> Arc<Daemon> {
        Arc::new(Daemon {
            audio,
            headsets,
            general,
            pace,
            reset_log: config_dir.join("usb_resume_reset_state.json"),
            on_status: OnceLock::new(),
            state: Mutex::default(),
            changed: Condvar::new(),
            stop: Arc::default(),
        })
    }

    fn state(&self) -> MutexGuard<'_, State> {
        self.state.lock().unwrap_or_else(PoisonError::into_inner)
    }

    /// Gets every change of [`Daemon::status_json`].
    pub fn on_status(&self, f: impl Fn(&str) + Send + Sync + 'static) {
        let _ = self.on_status.set(Box::new(f));
    }

    /// The attached headset.
    pub fn engine(&self) -> Option<Arc<Engine>> {
        self.state().engine.clone()
    }

    /// Ends [`Daemon::run`].
    pub fn stop(&self) {
        self.stop.store(true, Ordering::Relaxed);
        self.state().stop = true;
        self.changed.notify_all();
    }

    /// The PipeWire graph changed.
    pub fn graph_changed(&self) {
        self.state().graph_changed = true;
        self.changed.notify_all();
    }

    /// Lets the headset go, to attach the preferred one.
    pub fn reattach(&self) {
        if let Some(e) = self.engine() {
            self.audio.stop_screen();
            e.close();
        }
    }

    /// Waits for something to happen, at most until `until`; `graph` is
    /// whether a change of the graph counts.
    fn wait(&self, until: Instant, graph: bool) -> Event {
        let mut st = self.state();
        loop {
            if st.stop {
                return Event::Stop;
            }
            if let Some(why) = st.gone.take() {
                return Event::Gone(why);
            }
            let now = Instant::now();
            let mut next = until;
            if graph && st.graph_changed {
                let at = st.graph_next.unwrap_or(now);
                if at <= now {
                    st.graph_changed = false;
                    st.graph_next = Some(now + GRAPH_GAP);
                    return Event::Graph;
                }
                next = next.min(at);
            }
            if until <= now {
                return Event::Time;
            }
            let woken = self.changed.wait_timeout(st, next.saturating_duration_since(now));
            st = woken.unwrap_or_else(PoisonError::into_inner).0;
        }
    }

    /// Waits until the computer is awake; false when the daemon stops.
    fn awake(&self) -> bool {
        let st = self.state();
        let st = self.changed.wait_while(st, |s| s.sleeping && !s.stop).unwrap_or_else(PoisonError::into_inner);
        !st.stop
    }

    /// Attaches a headset, looks after it, and starts over when it goes,
    /// until [`Daemon::stop`].
    pub fn run(self: &Arc<Self>) {
        while self.awake() {
            let attached = self.headsets.attach(&self.general.get_str("preferred_device"));
            self.note_attach(attached.as_ref().err());
            match attached {
                Ok(e) => {
                    activity::note(Kind::Event, "device-connected");
                    self.serve(&e);
                }
                Err(_) => {
                    self.audio.no_device();
                    self.publish();
                    self.wait(Instant::now() + self.pace.attach_retry, self.audio.awaits_output());
                }
            }
        }
    }

    /// Logs why a headset that is there cannot be opened, once per reason.
    fn note_attach(&self, error: Option<&AttachError>) {
        let why = match error {
            Some(AttachError::Failed(why)) => why.clone(),
            _ => String::new(),
        };
        let news = std::mem::replace(&mut self.state().attach_error, why.clone()) != why;
        if news && !why.is_empty() {
            let hint = if cfg!(target_os = "linux") && why.contains("os error 13") {
                " — the udev rules do not give access to it. Run: sudo asm-cli udev write-rules --force --reload"
            } else {
                ""
            };
            log::warn!("Could not open the headset, retrying: {why}{hint}");
        }
    }

    fn read(self: &Arc<Self>, e: &Arc<Engine>) {
        let (this, e) = (self.clone(), e.clone());
        spawn("headset", move || {
            let ended = guarded("reading the headset", || e.read_loop(&this.stop));
            let mut st = this.state();
            if !st.engine.as_ref().is_some_and(|now| Arc::ptr_eq(now, &e)) {
                return;
            }
            // After a failure of ours the headset is attached again; the
            // sound goes on meanwhile.
            st.keep_audio |= ended.is_none();
            st.gone = Some(ended.unwrap_or(Err(HidError::Gone)));
            this.changed.notify_all();
        });
    }

    fn listen(self: &Arc<Self>, e: &Arc<Engine>) {
        let this = Arc::downgrade(self);
        e.on_status_change(move |_| {
            if let Some(d) = this.upgrade() {
                d.status_changed();
            }
        });
        let (audio, engine) = (self.audio.clone(), Arc::downgrade(e));
        e.on_status_key(move |key, value| {
            if let Some(e) = engine.upgrade() {
                audio.on_status_key(&e, key, value);
            }
        });
    }

    fn serve(self: &Arc<Self>, e: &Arc<Engine>) {
        {
            let mut st = self.state();
            if st.sleeping {
                drop(st);
                return e.close();
            }
            st.engine = Some(e.clone());
            (st.ready, st.was_online, st.replaying, st.gone) = (false, false, false, None);
            // Meant for the headset before this one.
            st.keep_audio = false;
        }
        self.listen(e);
        // Before anything is sent: the answers come through it.
        self.read(e);

        let mut configured = self.audio.configure(e);
        let mut configure_next = Instant::now() + self.pace.configure_retry;
        let boot = Duration::from_millis(u64::try_from(e.profile.init_sleep_ms).unwrap_or(0));
        if !boot.is_zero() {
            log::info!("Waiting {:.1}s for the transmitter to finish booting", boot.as_secs_f64());
            if !self.pause(boot) {
                return self.detach(true);
            }
        }
        let wedged = e.init();
        self.audio.finish(e);
        {
            let mut st = self.state();
            st.ready = true;
            st.setups += 1;
            self.changed.notify_all();
        }
        let mut polls = Polls::default();
        if wedged {
            self.recover_wedged(e, "init_device transport failures");
        }
        let asked = e.request_status();
        if !matches!(asked, Err(HidError::Gone)) {
            polls.note(&asked);
            if asked.is_ok() && !wedged {
                self.state().wedged_reset_spent = false;
            }
        }

        let interval = Duration::try_from_secs_f64(e.profile.status_poll_interval).unwrap_or_default();
        let mut last_request: Option<Instant> = None;
        let mut next_poll = Instant::now() + self.pace.poll;
        loop {
            match self.wait(next_poll, !configured) {
                Event::Stop => return self.detach(true),
                Event::Gone(why) => {
                    match why {
                        Err(HidError::Io(e)) => log::warn!("reading the headset failed: {e}"),
                        _ => log::info!("device gone, reattaching"),
                    }
                    return self.detach(false);
                }
                // The sound card can show up long after the HID device.
                Event::Graph => configure_next = Instant::now(),
                Event::Time => {
                    next_poll = Instant::now() + self.pace.poll;
                    let due = last_request.is_none_or(|t| t.elapsed() >= interval);
                    if !interval.is_zero() && due && !e.poll_paused() {
                        last_request = Some(Instant::now());
                        let asked = e.poll_status();
                        if matches!(asked, Err(HidError::Gone)) {
                            return self.detach(false);
                        }
                        if polls.note(&asked) {
                            self.recover_wedged(e, "status requests time out");
                        }
                    }
                    e.reconcile_eq();
                }
            }
            if !configured && Instant::now() >= configure_next {
                configured = self.audio.configure(e);
                if configured {
                    self.audio.finish(e);
                }
                configure_next = Instant::now() + self.pace.configure_retry;
            }
        }
    }

    /// False when the daemon stops meanwhile.
    fn pause(&self, how_long: Duration) -> bool {
        let st = self.state();
        let waited = self.changed.wait_timeout_while(st, how_long, |s| !s.stop);
        !waited.unwrap_or_else(PoisonError::into_inner).0.stop
    }

    /// Lets go of the headset. When the daemon stops (`shutdown`) it is still
    /// there, and gets its last commands.
    fn detach(&self, shutdown: bool) {
        let (engine, keep_audio) = {
            let mut st = self.state();
            st.ready = false;
            (st.engine.take(), std::mem::take(&mut st.keep_audio))
        };
        if let Some(e) = engine {
            activity::note(Kind::Event, "device-disconnected");
            if shutdown {
                self.audio.stop_screen();
                e.send_shutdown_commands();
            }
            e.close();
            if shutdown || !keep_audio {
                self.audio.teardown();
            }
        }
        self.publish();
    }

    /// Runs on every change of the status: a headset that came on again has
    /// forgotten its settings.
    fn status_changed(self: &Arc<Self>) {
        let Some(e) = self.engine() else { return };
        let online = e.online();
        let came_back = {
            let mut st = self.state();
            !std::mem::replace(&mut st.was_online, online) && online && st.ready
        };
        if came_back {
            self.schedule_replay(e);
        }
        self.publish();
    }

    fn schedule_replay(self: &Arc<Self>, e: Arc<Engine>) {
        // `last_push` is on the system clock as well.
        let since = RealClock.monotonic() - e.last_push();
        if since < self.pace.replay_min_interval.as_secs_f64() {
            return log::debug!("Headset back online — its settings were sent {since:.1}s ago, not again");
        }
        if std::mem::replace(&mut self.state().replaying, true) {
            return;
        }
        let this = self.clone();
        spawn("replay", move || {
            std::thread::sleep(this.pace.replay_settle);
            guarded("sending the settings again", || {
                wait_for_radio(&e);
                e.replay();
            });
            this.state().replaying = false;
        });
    }

    /// Publishes the status if it changed.
    fn publish(&self) {
        // Again until nothing changed: another thread may have published a
        // newer one in between.
        loop {
            let status = self.status_json();
            if std::mem::replace(&mut self.state().status, status.clone()) == status {
                return;
            }
            if let Some(f) = self.on_status.get() {
                f(&status);
            }
        }
    }
}

/// The headset answers a while after its radio came up.
fn wait_for_radio(e: &Engine) {
    let ms = u64::try_from(e.profile.radio_reconnect_probe_delay_ms).unwrap_or(0);
    if ms == 0 {
        return;
    }
    let delay = Duration::from_millis(ms);
    for i in 1..=RADIO_PROBES {
        std::thread::sleep(delay);
        if e.probe_status(delay.as_secs_f64()) {
            // Not every headset is polled for these.
            if let Err(e) = e.request_extra_status() {
                log::debug!("asking for the rest of the status failed: {e}");
            }
            return log::info!("The headset answered after {i} tries");
        }
    }
    log::warn!("The headset did not answer — sending its settings anyway");
}

/// How the status requests fared lately.
#[derive(Default)]
struct Polls {
    fails: u32,
    timeouts: u32,
}

impl Polls {
    /// True once enough of them went unanswered to call the headset hung.
    fn note(&mut self, asked: &Result<(), HidError>) -> bool {
        let Err(e) = asked else {
            if self.fails > 0 {
                log::info!("Status poll recovered after {} failed attempts", self.fails);
            }
            *self = Polls::default();
            return false;
        };
        let timeout = timed_out(e);
        self.fails = self.fails.saturating_add(1);
        self.timeouts = if timeout { self.timeouts.saturating_add(1) } else { 0 };
        if self.fails == 1 || self.fails.is_multiple_of(LOG_EVERY) {
            let hint = if timeout {
                " — the device is not answering status requests, so no battery or mode will be shown"
            } else {
                ""
            };
            log::warn!("Status poll USB error (x{}): {e}{hint}", self.fails);
        }
        self.timeouts == WEDGED_POLLS
    }
}

#[cfg(test)]
mod tests;
