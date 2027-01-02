//! The media router (asm-router): keeps applications on the sinks the user
//! chose, learns the moves made in other mixers, puts new applications on
//! the Arctis channels, points recorders at a channel's monitor, and brings
//! the headset's card back to a profile that plays.

mod power;
mod redirect;
mod rules;
mod service;
mod tick;

pub use power::*;
pub use redirect::redirect_target;
pub use rules::*;
pub use service::*;

use asm_base::{Dict, Value};
use asm_pw::Tools;
use std::collections::{HashMap, HashSet};
use std::io;
use std::path::{Path, PathBuf};

/// How long the daemon's answer about the headset's power holds.
const POWER_TTL_S: f64 = 3.0;
/// So many moves of an application within the window are not the user's.
const FLAP_WINDOW_S: f64 = 30.0;
const FLAP_THRESHOLD: usize = 3;
/// How long a stream stays where it was moved to before that is learned.
const STABILITY_DELAY_S: f64 = 2.0;

pub fn pid_file(home: &Path) -> PathBuf {
    home.join(".config/arctis_manager").join("video_router.pid")
}

/// A move of a stream that has not been seen to arrive.
struct Sent {
    from: Option<i64>,
    to: i64,
    tries: u32,
}

/// One stream. An application can have several, and moving one is no move of
/// the others. Ids are used again, so the serial and the application count.
#[derive(Clone, Debug, PartialEq, Eq, Hash)]
struct StreamKey {
    native: bool,
    id: i64,
    app: String,
    serial: String,
}

type AskPower = Box<dyn Fn() -> Result<HeadsetPower, String>>;

/// What the router remembers between passes. Applications go by
/// [`asm_pw::app_override_key`].
pub struct Router {
    pub tools: Tools,
    /// How often a stream is sent somewhere before one that stays counts as
    /// moved back by the user; 0 believes every move worked.
    pub move_tries: u32,
    /// Whether a card on an output-only profile gets its microphone back.
    pub restore_mic: bool,
    ask_power: AskPower,
    /// `/proc`.
    proc_root: PathBuf,
    reconfig_marker: PathBuf,

    /// The sink index a PulseAudio stream was left on.
    pulse_placed: HashMap<StreamKey, Option<i64>>,
    /// By sink-input index.
    sent: HashMap<i64, Sent>,
    /// The sink-inputs that have been seen on a sink. One pass may find a new
    /// stream not linked yet, so having been there is not enough.
    settled: HashSet<i64>,
    /// The channel it was last seen on.
    last_channel: HashMap<String, String>,
    /// The sink a native stream was left on.
    native_placed: HashMap<StreamKey, Option<String>>,
    /// Native stream -> the sink it was sent to.
    native_targeted: HashMap<StreamKey, String>,
    move_times: HashMap<String, Vec<f64>>,
    /// Where it was moved to and since when, until that is learned.
    pending: HashMap<StreamKey, (String, f64)>,
    /// Where it was taken from the output EQ for passthrough.
    passthrough_moved: HashMap<StreamKey, String>,
    last_native_check: Option<f64>,
    power: Option<(f64, HeadsetPower)>,
    /// The controller whose levels were put back.
    gamepad: Option<i64>,
    last_mic_check: Option<f64>,
    /// The cards and profiles tried: once each. Whoever puts the card back on
    /// an output-only profile afterwards means it.
    mic_profiles: HashSet<(String, String)>,
}

impl Router {
    /// `ask_power` fails with what to say about it in the debug log.
    pub fn new(
        tools: Tools, ask_power: impl Fn() -> Result<HeadsetPower, String> + 'static, proc_root: PathBuf,
        reconfig_marker: PathBuf,
    ) -> Router {
        Router {
            tools,
            move_tries: 3,
            restore_mic: true,
            ask_power: Box::new(ask_power),
            proc_root,
            reconfig_marker,
            pulse_placed: HashMap::new(),
            sent: HashMap::new(),
            settled: HashSet::new(),
            last_channel: HashMap::new(),
            native_placed: HashMap::new(),
            native_targeted: HashMap::new(),
            move_times: HashMap::new(),
            pending: HashMap::new(),
            passthrough_moved: HashMap::new(),
            last_native_check: None,
            power: None,
            gamepad: None,
            last_mic_check: None,
            mic_profiles: HashSet::new(),
        }
    }

    /// Forgets where everything was put.
    fn clear_tracking(&mut self) {
        self.pulse_placed.clear();
        self.sent.clear();
        self.settled.clear();
        self.native_placed.clear();
        self.native_targeted.clear();
        self.move_times.clear();
        self.pending.clear();
    }

    /// Forgets the streams that are gone.
    fn forget_closed(&mut self, native: bool, live: &HashSet<StreamKey>) {
        let keep = |k: &StreamKey| k.native != native || live.contains(k);
        self.pulse_placed.retain(|k, _| keep(k));
        self.native_placed.retain(|k, _| keep(k));
        self.native_targeted.retain(|k, _| keep(k));
        self.pending.retain(|k, _| keep(k));
        self.passthrough_moved.retain(|k, _| keep(k));
    }

    fn headset_power(&mut self) -> HeadsetPower {
        let now = self.tools.clock.monotonic();
        if let Some((at, p)) = self.power
            && now - at < POWER_TTL_S
        {
            return p;
        }
        let p = (self.ask_power)().unwrap_or_else(|e| {
            log::debug!("Could not query headset power status: {e}");
            HeadsetPower::Unknown
        });
        self.power = Some((now, p));
        p
    }

    /// The user's pins as they are in the file, so that saving them keeps
    /// what is not understood here.
    fn load_overrides(&self) -> Dict {
        let text = std::fs::read_to_string(self.tools.overrides_path()).unwrap_or_default();
        match Value::loads(&text) {
            Ok(Value::Dict(d)) => d,
            _ => Dict::new(),
        }
    }

    fn save_overrides(&self, overrides: &Dict) -> io::Result<()> {
        let path = self.tools.overrides_path();
        let tmp = path.with_extension("tmp");
        std::fs::write(&tmp, Value::Dict(overrides.clone()).dumps_indent2())?;
        std::fs::rename(tmp, path)
    }

    fn pin(&self, overrides: &mut Dict, key: &str, sink: &str) -> io::Result<()> {
        overrides.insert(key.to_string(), sink.into());
        self.save_overrides(overrides)
    }

    fn is_flapping(&mut self, key: &str, now: f64) -> bool {
        let times = self.move_times.entry(key.to_string()).or_default();
        times.retain(|t| now - t < FLAP_WINDOW_S);
        times.push(now);
        times.len() >= FLAP_THRESHOLD
    }

    /// Somebody moved `app` to `sink`: learns it as a pin once it has stayed
    /// there. True when the matter is settled, learned or not.
    fn confirm_move(
        &mut self, stream: &StreamKey, app: &str, sink: &str, overrides: &mut Dict, now: f64,
    ) -> io::Result<bool> {
        let key = stream.app.as_str();
        if self.tools.reconfig_in_progress(&self.reconfig_marker) {
            log::debug!("Audio reconfiguration in progress: ignoring move of '{app}' -> {sink}");
            self.pending.remove(stream);
            return Ok(false);
        }
        if let Some((_, since)) = self.pending.get(stream).filter(|(to, _)| to == sink) {
            if now - since < STABILITY_DELAY_S {
                return Ok(false);
            }
            if is_physical_arctis(sink) {
                // It is the pin elsewhere that the user undid, so the stream
                // goes on a channel as any without a pin.
                log::info!("Manual move detected: '{app}' back to the headset (dropping override)");
                overrides.shift_remove(key);
                overrides.shift_remove(app);
                self.save_overrides(overrides)?;
            } else {
                log::info!("Manual move detected: '{app}' -> {sink} (saving override)");
                self.pin(overrides, key, sink)?;
            }
            self.pending.remove(stream);
            return Ok(true);
        }
        // WirePlumber puts streams back on the headset, but not from a device
        // elsewhere that they are pinned to: that was the user (#444).
        let pinned_elsewhere = pin_of(overrides, key, app)
            .is_some_and(|p| !p.is_empty() && !is_asm_channel(p) && !is_physical_arctis(p));
        if is_physical_arctis(sink) && !pinned_elsewhere {
            log::debug!("Ignoring WirePlumber move of '{app}' -> {sink}");
            self.pending.remove(stream);
            return Ok(true);
        }
        if self.is_flapping(key, now) {
            log::info!("Anti-flap: ignoring move of '{app}' -> {sink} (override kept)");
            self.pending.remove(stream);
            return Ok(true);
        }
        log::debug!("Manual move candidate: '{app}' -> {sink} (awaiting stability)");
        self.pending.insert(stream.clone(), (sink.to_string(), now));
        Ok(false)
    }
}
