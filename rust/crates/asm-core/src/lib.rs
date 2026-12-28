//! The audio side of the daemon: sets the channels up when a headset (or, in
//! generic mode, any output) is there, keeps them as the settings say, and
//! takes them down again. The daemon tells it what the headset does.

mod balance;
mod bluetooth;
mod channels;
mod ducking;
mod generic;
mod hush;
mod links;
mod queue;
mod screen;
mod sonar;
mod status;
mod streams;
pub mod task;
mod watch;

pub use balance::levels as output_levels;
pub use ducking::Ducking;
pub use hush::{Hush, state_file as hush_state_file};
pub use links::Links;
pub use sonar::{Sonar, SonarRuntime};
pub use status::{note_eq_wheel, switched_mic};

use asm_base::Dict;
use asm_device::Engine;
use asm_devstate::State as DeviceState;
use asm_general::Settings;
use asm_health::AudioHealth;
use asm_hidraw::HidError;
use asm_loopback::{Manager, Ops};
use asm_oled::WeatherService;
use asm_profile::Profile;
use asm_pw::{Placed, Tools};
use asm_session::{Caller, DesktopSession};
use asm_svc::Controller;
use asm_watchdog::Watchdog;
use bluetooth::Reconnector;
use queue::AudioQueue;
use std::collections::{BTreeMap, HashMap};
use std::path::PathBuf;
use std::sync::{Arc, Mutex, MutexGuard, OnceLock, PoisonError};

fn lock<T: ?Sized>(m: &Mutex<T>) -> MutexGuard<'_, T> {
    m.lock().unwrap_or_else(PoisonError::into_inner)
}

/// The kernel gave up waiting for the headset to take a command.
pub fn timed_out(e: &HidError) -> bool {
    matches!(e, HidError::Io(e) if e.raw_os_error() == Some(libc::ETIMEDOUT))
}

/// How long a correction of the settings is shown.
const FIXES_SHOWN_S: f64 = 300.0;

/// What the display asks of the desktop.
pub trait Desktop: Send + Sync {
    fn now_playing(&self) -> String;
    fn user_away(&self) -> bool;
}

impl<C: Caller> Desktop for DesktopSession<C> {
    fn now_playing(&self) -> String {
        DesktopSession::now_playing(self)
    }
    fn user_away(&self) -> bool {
        DesktopSession::user_away(self)
    }
}

/// Moving the default output when the headset comes and goes.
pub trait Redirect: Send + Sync {
    fn redirect_to_media_sink(&self);
    fn redirect_audio_on_disconnect(&self);
    fn remember_disconnect_node(&self);
    fn schedule_offline_redirect(&self);
    fn cancel_offline_redirect(&self);
    fn wake_from_idle_cut(&self);
}

impl Redirect for Arc<Watchdog> {
    fn redirect_to_media_sink(&self) {
        Watchdog::redirect_to_media_sink(self);
    }
    fn redirect_audio_on_disconnect(&self) {
        Watchdog::redirect_audio_on_disconnect(self);
    }
    fn remember_disconnect_node(&self) {
        Watchdog::remember_disconnect_node(self);
    }
    fn schedule_offline_redirect(&self) {
        Watchdog::schedule_offline_redirect(self);
    }
    fn cancel_offline_redirect(&self) {
        Watchdog::cancel_offline_redirect(self);
    }
    fn wake_from_idle_cut(&self) {
        Watchdog::wake_from_idle_cut(self);
    }
}

/// What a [`Core`] works with.
pub struct Parts {
    pub tools: Arc<Tools>,
    pub services: Arc<Controller>,
    pub general: Arc<Settings>,
    pub loopbacks: Arc<Manager>,
    pub hush: Arc<Hush>,
    pub sonar: Arc<dyn Sonar>,
    pub health: Arc<AudioHealth>,
    pub weather: Arc<WeatherService>,
    pub desktop: Arc<dyn Desktop>,
    pub device: &'static DeviceState,
    /// The plugged-in headsets of these profiles, `{id, name}`.
    pub connected: fn(&[Arc<Profile>]) -> Vec<Dict>,
    /// Where WirePlumber reads the user's rules.
    pub wireplumber_dir: PathBuf,
    /// `~/.config/arctis_manager`.
    pub config_dir: PathBuf,
    /// [`asm_pw::reconfig_marker_path`].
    pub reconfig_marker: PathBuf,
}

/// The channels carry a headset, or the output of generic mode.
#[derive(Default)]
struct State {
    profiles: Vec<Arc<Profile>>,
    profile: Option<Arc<Profile>>,
    /// The headset; None in generic mode.
    engine: Option<Arc<Engine>>,
    ready: bool,
    stopping: bool,
    /// Counts the times the channels were set up.
    session: u64,
    screen: Option<Arc<asm_oled::Manager>>,
    generic: generic::Scan,
    /// Node name -> what the user calls it, in generic mode.
    descriptions: HashMap<String, String>,

    sink_ids_migrated: bool,
    /// The headset the settings were checked with.
    checked_for: Option<String>,
    /// What was put right in the settings, until the user has seen it.
    fixes: Vec<String>,
    /// When the user first got to see them.
    fixes_seen: Option<f64>,
    /// What the settings name that is not there.
    missing: Vec<String>,
    missing_checked: f64,
    logged_no_device: bool,
    logged_no_sink: bool,
    logged_no_generic: bool,

    /// Channel -> ticks left to restore its volume in.
    volumes: BTreeMap<String, u32>,
    /// Which application played on which channel when they were taken down.
    streams: Placed,
    /// The (media, chat) mix last applied.
    mix: Option<(i64, i64)>,
}

pub struct Core {
    pub parts: Parts,
    pub ops: Ops<Links>,
    queue: AudioQueue,
    bluetooth: Arc<Reconnector>,
    redirect: OnceLock<Box<dyn Redirect>>,
    state: Mutex<State>,
    /// Held while the channels are set up: once at a time.
    building: Mutex<()>,
    /// Queues changes of streamer mode: [`Ops`] skips one made while another
    /// is under way, which would lose the later switch.
    streamer: Mutex<()>,
    /// The balance on the outputs; held while it changes.
    balance: Mutex<Option<[f64; 2]>>,
}

impl Core {
    /// [`Core::set_redirect`] has to follow.
    pub fn new(parts: Parts, profiles: Vec<Arc<Profile>>) -> Arc<Core> {
        let links = Links {
            tools: parts.tools.clone(),
            services: parts.services.clone(),
            general: parts.general.clone(),
            sonar: parts.sonar.clone(),
        };
        Arc::new(Core {
            ops: Ops::new(links, parts.tools.clock.clone()),
            queue: AudioQueue::default(),
            bluetooth: Reconnector::new(parts.tools.runner.clone()),
            redirect: OnceLock::new(),
            state: Mutex::new(State { profiles, ..State::default() }),
            building: Mutex::default(),
            streamer: Mutex::default(),
            balance: Mutex::default(),
            parts,
        })
    }

    /// The watchdog needs the core first.
    pub fn set_redirect(&self, redirect: impl Redirect + 'static) {
        let _ = self.redirect.set(Box::new(redirect));
    }

    fn redirect(&self, f: impl FnOnce(&dyn Redirect)) {
        if let Some(r) = self.redirect.get() {
            f(r.as_ref());
        }
    }

    pub fn profiles(&self) -> Vec<Arc<Profile>> {
        lock(&self.state).profiles.clone()
    }

    pub fn set_profiles(&self, profiles: Vec<Arc<Profile>>) {
        lock(&self.state).profiles = profiles;
    }

    /// The plugged-in headsets, `{id, name}`.
    pub fn connected(&self) -> Vec<Dict> {
        (self.parts.connected)(&self.profiles())
    }

    fn stopping(&self) -> bool {
        lock(&self.state).stopping
    }

    /// Undoes what a daemon that died left behind, before anything plays.
    pub fn start(&self) {
        self.parts.hush.recover();
        self.parts.tools.apply_force_quantum(self.parts.general.get_int("pipewire_quantum"));
    }

    /// Takes the channels down for good. The headset is still attached: its
    /// display is handed back afterwards.
    pub fn stop(&self) {
        log::info!("Stopping the audio engine...");
        lock(&self.state).stopping = true;
        self.parts.tools.shut_down();
        let device = self.device_state();
        self.parts.hush.for_shutdown(device.outputs().into_iter().collect());
        self.redirect(|r| r.redirect_audio_on_disconnect());
        self.parts.loopbacks.stop_all();
        if self.parts.general.get_int("pipewire_quantum") != 0 {
            self.parts.tools.apply_force_quantum(0);
        }
    }

    /// The headset is gone, or another one takes its place.
    pub fn teardown(&self) {
        self.stop_screen();
        if !self.stopping() {
            let streams = self.parts.tools.snapshot_channel_streams();
            if !streams.is_empty() {
                lock(&self.state).streams = streams;
            }
            self.redirect(|r| r.redirect_audio_on_disconnect());
        }
        self.parts.loopbacks.stop_all();
        self.parts.device.clear();
        let mut st = lock(&self.state);
        (st.profile, st.engine, st.ready) = (None, None, false);
    }

    /// The user sees [`Core::health_json`]: what was put right in the
    /// settings is shown for a while from here on.
    pub fn health_seen(&self) {
        let now = self.parts.tools.clock.monotonic();
        let mut st = lock(&self.state);
        if !st.fixes.is_empty() && now - *st.fixes_seen.get_or_insert(now) >= FIXES_SHOWN_S {
            (st.fixes, st.fixes_seen) = (Vec::new(), None);
        }
    }

    /// The report behind D-Bus GetHealth.
    pub fn health_json(&self, engine: Option<&Engine>) -> String {
        let findings = {
            let st = lock(&self.state);
            [&st.fixes[..], &st.missing].concat()
        };
        self.parts.health.json(&asm_health::Snapshot {
            headset_online: engine.map(Engine::online),
            settings_findings: &findings,
        })
    }
}

#[cfg(test)]
mod tests;
