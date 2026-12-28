//! The Sonar EQ on the Mac's sound and microphone, run by the daemon.
//!
//! An app cannot filter what other apps play without a driver, so this goes
//! through BlackHole, a free loopback driver, both ways:
//!
//! - **Output.** The system output moves to BlackHole 2ch. What the Mac
//!   plays is read there, goes through the Game channel's EQ, Smart Volume
//!   and Spatial Audio, and plays on the headset. On when the user turned it
//!   on and the equaliser is in Sonar mode; in the other mode the headset's
//!   own EQ does it.
//! - **Microphone.** The headset's microphone goes through the Micro
//!   channel's chain to BlackHole 16ch, which becomes the system input. A
//!   second device, as what is written to a BlackHole comes out of it.
//! - **7.1 sources.** The two swap: the Mac plays to BlackHole 16ch, whose
//!   first channels are the speakers set for it in Audio MIDI Setup.
//!
//! Whenever a route cannot run the system device it took goes back to where
//! it was: a Mac left on BlackHole with nobody behind it is silent.

use crate::coreaudio::{AudioDevice, AudioSystem, Ends, Listening, Process, Running, Side};
use crate::dsp::{
    BLOCK, Block, Impulses, Levels, MicChain, OutputChain, Renderer, SILENCE, SPEAKERS, Spatializer, downmix,
    hesuvi_impulses, load_wav,
};
use crate::routing::{LOOPBACK_2CH, LOOPBACK_16CH, is_loopback, pick};
use asm_base::{Dict, Value, dict};
use asm_pwconf::{DEFAULT_HRIR_ID, Env, write_conf};
use std::io;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Condvar, Mutex, MutexGuard, PoisonError};
use std::time::Duration;

const CHANNEL: &str = "game";
const TICK: Duration = Duration::from_secs(2);

/// `soft_eq.json`: what the user chose.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Config {
    pub enabled: bool,
    /// Names or UIDs; empty is the headset's.
    pub output_device: String,
    pub mic_enabled: bool,
    pub mic_input_device: String,
    /// The Mac plays 7.1.
    pub surround: bool,
}

impl Config {
    fn file(dir: &Path) -> PathBuf {
        dir.join("soft_eq.json")
    }

    fn read(dir: &Path) -> Value {
        let text = std::fs::read_to_string(Self::file(dir)).ok();
        text.and_then(|t| Value::loads(&t).ok()).unwrap_or_default()
    }

    /// From ASM's configuration folder.
    pub fn load(dir: &Path) -> Config {
        let v = Self::read(dir);
        let text = |key: &str| v.get(key).as_str().unwrap_or_default().to_string();
        Config {
            enabled: v.get("enabled").truthy(),
            output_device: text("output_device"),
            mic_enabled: v.get("mic_enabled").truthy(),
            mic_input_device: text("mic_input_device"),
            surround: v.get("surround").truthy(),
        }
    }

    pub fn save(&self, dir: &Path) -> io::Result<()> {
        write_conf(&Self::file(dir), &Value::from(self.to_dict()).dumps())
    }

    pub fn to_dict(&self) -> Dict {
        dict! {
            "enabled" => self.enabled,
            "output_device" => &self.output_device,
            "mic_enabled" => self.mic_enabled,
            "mic_input_device" => &self.mic_input_device,
            "surround" => self.surround,
        }
    }

    /// The loopback of a side: 7.1 needs the one with many channels.
    fn loopback(&self, side: Side) -> &'static str {
        if self.surround == (side == Side::Output) { LOOPBACK_16CH } else { LOOPBACK_2CH }
    }
}

/// Each loopback channel's share in each speaker.
type Mix = Vec<[f32; SPEAKERS]>;

/// How a loopback's channels feed the source's speakers, from their CoreAudio
/// labels, and what the layout is called ("7.1"). Without a left and a right
/// (one never set up) it is stereo on the first two channels, called "".
fn speaker_map(labels: &[u32]) -> (Mix, String) {
    // FL FR FC LFE RL RR SL SR.
    const REARS: [u32; 3] = [9, 33, 34];
    const SUBS: [u32; 2] = [4, 37];
    let labels = &labels[..labels.len().min(16)];
    // Left and Right Surround are the sides when there are rears as well.
    let surround = if labels.iter().any(|l| REARS.contains(l)) { 6 } else { 4 };
    let speakers = |label: u32| -> &[(usize, f32)] {
        match label {
            // Left and right of centre fold into the front pair.
            1 | 7 => &[(0, 1.0)],
            2 | 8 => &[(1, 1.0)],
            3 => &[(2, 1.0)],
            4 | 37 => &[(3, 1.0)],
            5 if surround == 6 => &[(6, 1.0)],
            5 | 33 => &[(4, 1.0)],
            6 if surround == 6 => &[(7, 1.0)],
            6 | 34 => &[(5, 1.0)],
            9 => &[(4, 0.7071), (5, 0.7071)],
            10 => &[(6, 1.0)],
            11 => &[(7, 1.0)],
            _ => &[],
        }
    };
    let row = |feeds: &[(usize, f32)]| {
        let mut row = [0.0; SPEAKERS];
        for (speaker, share) in feeds {
            row[*speaker] = *share;
        }
        row
    };
    if !labels.contains(&1) || !labels.contains(&2) {
        return (vec![row(&[(0, 1.0)]), row(&[(1, 1.0)])], String::new());
    }
    let used = labels.iter().rposition(|l| !speakers(*l).is_empty()).map_or(0, |i| i + 1);
    let subs = labels.iter().filter(|l| SUBS.contains(l)).count();
    let mains = labels.iter().filter(|l| !speakers(**l).is_empty()).count() - subs;
    (labels[..used].iter().map(|l| row(speakers(*l))).collect(), format!("{mains}.{subs}"))
}

/// What the engine asks of the daemon.
pub trait Surroundings: Send + Sync {
    /// The HRIR the user picked.
    fn hrir_id(&self) -> String;
    /// "none" for a headset without Spatial Audio.
    fn spatial_engine(&self) -> String;
    /// The output and microphone of generic mode, where there is no headset
    /// to find.
    fn generic(&self, side: Side) -> String;
    /// The other microphone, while the automatic switch is on it.
    fn mic_override(&self) -> String;
    /// The left and right output levels.
    fn balance(&self) -> [f64; 2];
}

/// Hands chains to the audio thread and takes the old ones back, so that it
/// neither waits nor frees anything.
struct Handover<T> {
    slot: Mutex<Slot<T>>,
}

struct Slot<T> {
    next: Option<Box<T>>,
    old: Option<Box<T>>,
}

impl<T> Default for Handover<T> {
    fn default() -> Self {
        Handover { slot: Mutex::new(Slot { next: None, old: None }) }
    }
}

impl<T> Handover<T> {
    fn offer(&self, chain: T) {
        let new = Slot { next: Some(Box::new(chain)), old: None };
        let old = std::mem::replace(&mut *self.slot.lock().unwrap_or_else(PoisonError::into_inner), new);
        drop(old);
    }

    /// The audio thread's side: puts a waiting chain in `current`.
    fn take(&self, current: &mut Option<Box<T>>, carry: impl FnOnce(&mut T, &mut T)) {
        let Ok(mut slot) = self.slot.try_lock() else { return };
        let Some(mut next) = slot.next.take() else { return };
        if let Some(old) = current {
            carry(&mut next, old);
        }
        slot.old = current.replace(next);
    }
}

/// What the engine and the output's audio thread share.
#[derive(Default)]
struct OutputPort {
    chain: Handover<OutputChain>,
    /// The left and right levels, as the bits of two f32.
    balance: AtomicU64,
}

impl OutputPort {
    fn set_balance(&self, [left, right]: [f64; 2]) {
        let bits = |v: f64| u64::from((v as f32).to_bits());
        self.balance.store(bits(left) << 32 | bits(right), Ordering::Relaxed);
    }

    /// `mix` None: the source is stereo and goes in as it comes.
    fn process(self: Arc<Self>, mix: Option<Mix>) -> Process {
        let mut chain = None;
        let mut speakers = [SILENCE; SPEAKERS];
        Box::new(move |source, target| {
            self.chain.take(&mut chain, OutputChain::carry);
            let [left, right, ..] = target else { return };
            let mut ears = [SILENCE; 2];
            if let Some(chain) = &mut chain {
                match &mix {
                    None => chain.process(source, &mut ears),
                    Some(mix) => {
                        place(source, mix, &mut speakers);
                        chain.process(&mut speakers, &mut ears);
                    }
                }
            }
            let levels = self.balance.load(Ordering::Relaxed);
            let levels = [(levels >> 32) as u32, levels as u32].map(f32::from_bits);
            for ((ear, level), out) in ears.iter().zip(levels).zip([left, right]) {
                for (o, s) in out.iter_mut().zip(ear) {
                    *o = s * level;
                }
            }
        })
    }
}

fn place(source: &[Block], mix: &Mix, speakers: &mut [Block; SPEAKERS]) {
    *speakers = [SILENCE; SPEAKERS];
    for (channel, shares) in source.iter().zip(mix) {
        for (speaker, share) in speakers.iter_mut().zip(shares).filter(|(_, share)| **share != 0.0) {
            for (o, s) in speaker.iter_mut().zip(channel) {
                *o += s * share;
            }
        }
    }
}

/// Mono in; the voice on both channels apps may read.
fn mic_process(port: Arc<Handover<MicChain>>) -> Process {
    let mut chain = None;
    Box::new(move |source, target| {
        port.take(&mut chain, |new, old| new.carry(old));
        let ([voice, ..], Some(chain)) = (source, &mut chain) else { return target.fill([0.0; BLOCK]) };
        chain.process(voice);
        target.fill(*voice);
    })
}

/// What the GUI shows of a route.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Status {
    pub enabled: bool,
    pub running: bool,
    pub input: String,
    pub output: String,
    pub error: String,
    /// The loopback it uses.
    pub loopback: String,
    /// The speakers of 7.1 sources: "7.1", or "unset"; "" for stereo.
    pub layout: String,
}

impl Status {
    fn to_dict(&self) -> Dict {
        dict! {
            "running" => self.running,
            "enabled" => self.enabled,
            "input" => &self.input,
            "output" => &self.output,
            "error" => &self.error,
            "loopback" => &self.loopback,
            "layout" => &self.layout,
        }
    }
}

/// What a stream was opened for: another one means another stream.
#[derive(Clone, PartialEq)]
struct Plan {
    ends: Ends,
    mix: Option<Mix>,
}

/// One stream between a loopback and a real device, and the system default it
/// takes while it runs.
struct Route {
    /// The system default it takes.
    side: Side,
    stream: Option<(Plan, Box<dyn Running>)>,
    /// The stream only runs to have macOS ask for the microphone.
    asking: bool,
    status: Status,
}

impl Route {
    fn new(side: Side) -> Route {
        Route { side, stream: None, asking: false, status: Status::default() }
    }

    fn name(&self) -> &'static str {
        match self.side {
            Side::Output => "Soft EQ",
            Side::Input => "Soft EQ microphone",
        }
    }

    fn close(&mut self) {
        self.asking = false;
        if self.stream.take().is_some() {
            log::info!("{} stopped", self.name());
        }
    }
}

struct State {
    output: Route,
    mic: Route,
    /// The HRIR last loaded, for how many speakers.
    hrir: Option<(String, usize, Arc<Impulses>)>,
    stopping: bool,
}

pub struct SoftEq {
    ca: Arc<dyn AudioSystem>,
    env: Env,
    /// `~/.config/arctis_manager`
    dir: PathBuf,
    around: Box<dyn Surroundings>,
    output: Arc<OutputPort>,
    mic: Arc<Handover<MicChain>>,
    state: Mutex<State>,
    changed: Condvar,
}

impl SoftEq {
    pub fn new(ca: Arc<dyn AudioSystem>, env: Env, around: impl Surroundings + 'static) -> SoftEq {
        SoftEq {
            ca,
            dir: env.home.join(".config/arctis_manager"),
            env,
            around: Box::new(around),
            output: Arc::default(),
            mic: Arc::default(),
            state: Mutex::new(State {
                output: Route::new(Side::Output),
                mic: Route::new(Side::Input),
                hrir: None,
                stopping: false,
            }),
            changed: Condvar::new(),
        }
    }

    fn state(&self) -> MutexGuard<'_, State> {
        self.state.lock().unwrap_or_else(PoisonError::into_inner)
    }

    fn mode(&self) -> String {
        let mode = std::fs::read_to_string(self.dir.join(".eq_mode")).unwrap_or_default();
        let mode = mode.trim();
        if mode.is_empty() { "custom" } else { mode }.to_string()
    }

    /// The output's status, with the microphone's under "mic".
    pub fn status(&self) -> Dict {
        let (output, mic) = {
            let st = self.state();
            (st.output.status.clone(), st.mic.status.clone())
        };
        let mut out = output.to_dict();
        out.insert("mode".into(), self.mode().into());
        out.insert("mic".into(), mic.to_dict().into());
        out
    }

    /// The loopback in front of the headset while the output route runs.
    pub fn output_loopback(&self) -> Option<String> {
        let st = self.state();
        st.output.status.running.then(|| st.output.status.loopback.clone())
    }

    pub fn config(&self) -> Config {
        Config::load(&self.dir)
    }

    // ── what the daemon calls ───────────────────────────────────────────────

    /// Takes over changed settings.
    pub fn reload(&self) {
        let mut st = self.state();
        self.offer_output(&mut st, self.config().surround);
        self.offer_mic();
        self.tick_locked(&mut st);
    }

    /// Looks whether the routes are as they should be; cheap when they are.
    pub fn tick(&self) {
        self.tick_locked(&mut self.state());
    }

    /// Ticks until [`SoftEq::stop`]; `after` runs after each.
    pub fn run(&self, after: impl Fn()) {
        loop {
            self.tick();
            after();
            let st = self.state();
            let waited = self.changed.wait_timeout_while(st, TICK, |s| !s.stopping);
            if waited.unwrap_or_else(PoisonError::into_inner).0.stopping {
                return;
            }
        }
    }

    /// Gives the system devices back, for good.
    pub fn stop(&self) {
        let mut st = self.state();
        st.stopping = true;
        self.changed.notify_all();
        let State { output, mic, .. } = &mut *st;
        for route in [output, mic] {
            self.stop_route(route, String::new());
        }
    }

    // ── the decision ────────────────────────────────────────────────────────

    fn tick_locked(&self, st: &mut State) {
        if st.stopping {
            return;
        }
        self.output.set_balance(self.around.balance());
        let config = self.config();
        for side in [Side::Output, Side::Input] {
            match self.ca.devices(side) {
                Ok(devices) => self.tick_route(st, side, &config, &devices),
                Err(e) => {
                    let route = if side == Side::Output { &mut st.output } else { &mut st.mic };
                    self.stop_route(route, e.to_string());
                }
            }
        }
    }

    fn tick_route(&self, st: &mut State, side: Side, config: &Config, devices: &[AudioDevice]) {
        let wanted = match side {
            Side::Output => config.enabled && self.mode() == "sonar",
            Side::Input => config.mic_enabled,
        };
        let loopback = config.loopback(side);
        let route = if side == Side::Output { &mut st.output } else { &mut st.mic };
        route.status.enabled = wanted;
        route.status.loopback = loopback.into();
        if !wanted {
            return self.stop_route(route, String::new());
        }
        let plan = match self.plan(side, config, loopback, devices) {
            Ok(plan) => plan,
            Err(why) => return self.stop_route(route, why),
        };
        let (loopback, real, plan, layout) = plan;
        let may_listen = self.ca.may_listen();
        if may_listen == Listening::Denied {
            let why = "macOS does not let Arctis Sound Manager hear the sound: allow it in System Settings › \
                       Privacy & Security › Microphone";
            return self.stop_route(route, why.into());
        }
        let reopen = route.stream.as_ref().is_some_and(|(p, s)| *p != plan || !s.active());
        if reopen || route.asking && may_listen == Listening::Allowed {
            route.close();
        }
        if route.stream.is_none() {
            let process = match side {
                Side::Output => {
                    self.offer_output(st, plan.mix.is_some());
                    self.output.clone().process(plan.mix.clone())
                }
                Side::Input => {
                    self.offer_mic();
                    mic_process(self.mic.clone())
                }
            };
            let route = if side == Side::Output { &mut st.output } else { &mut st.mic };
            match self.ca.open(&plan.ends, process) {
                Ok(stream) => route.stream = Some((plan, stream)),
                Err(e) => {
                    log::warn!("could not open {} -> {}: {e}", loopback.name, real.name);
                    return self.stop_route(route, e.to_string());
                }
            }
            route.asking = may_listen == Listening::Undecided;
            log::info!("{} running between {} and {}", route.name(), loopback.name, real.name);
            // Only when the stream starts: a user who then picks another
            // device is not fought every time.
            if !route.asking {
                self.take_default(side, &loopback, devices);
            }
        }
        let route = if side == Side::Output { &mut st.output } else { &mut st.mic };
        let (input, output) = if side == Side::Output { (loopback, real) } else { (real, loopback) };
        route.status = Status {
            running: !route.asking,
            input: input.name,
            output: output.name,
            error: if route.asking { "Waiting for macOS' permission to use the microphone".into() } else { String::new() },
            layout,
            ..std::mem::take(&mut route.status)
        };
    }

    /// The loopback, the real device, the stream between them and the name
    /// of the speaker layout; or why there is none.
    fn plan(
        &self, side: Side, config: &Config, loopback: &str, devices: &[AudioDevice],
    ) -> Result<(AudioDevice, AudioDevice, Plan, String), String> {
        let loopback = devices.iter().find(|d| d.name == loopback).cloned().ok_or_else(|| {
            let package = loopback.to_lowercase().replace(' ', "-");
            format!("{loopback} is not installed: brew install {package}")
        })?;
        let or = |a: String, b: String| if a.is_empty() { b } else { a };
        let (wanted, missing, what) = match side {
            Side::Output => {
                (or(config.output_device.clone(), self.around.generic(side)), "Headset output not found", "Output")
            }
            Side::Input => {
                // The other microphone stands in for the headset's.
                let chosen = or(self.around.mic_override(), config.mic_input_device.clone());
                (or(chosen, self.around.generic(side)), "Headset microphone not found", "Microphone")
            }
        };
        let missing = || if wanted.is_empty() { missing.into() } else { format!("{what} not found: {wanted}") };
        let real = pick(devices, side, &wanted).cloned().ok_or_else(missing)?;
        let (mix, layout) = if side == Side::Output && config.surround {
            let labels = self.ca.channel_layout(loopback.id).unwrap_or_else(|e| {
                log::warn!("could not read the speakers of {}: {e}", loopback.name);
                Vec::new()
            });
            let (mix, name) = speaker_map(&labels);
            (Some(mix), or(name, "unset".into()))
        } else {
            (None, String::new())
        };
        let ends = match side {
            Side::Output => Ends {
                source: loopback.uid.clone(),
                source_channels: mix.as_ref().map_or(2, Vec::len),
                target: real.uid.clone(),
                target_channels: 2,
                clock: Side::Output,
            },
            Side::Input => Ends {
                source: real.uid.clone(),
                source_channels: 1,
                target: loopback.uid.clone(),
                target_channels: 2,
                clock: Side::Input,
            },
        };
        Ok((loopback, real, Plan { ends, mix }, layout))
    }

    // ── the system default ──────────────────────────────────────────────────

    /// Where the system device was before a route took it: on disk, so that
    /// the next daemon can still put it back.
    fn restore_file(&self, side: Side) -> PathBuf {
        self.dir.join(match side {
            Side::Output => "soft_eq_restore.json",
            Side::Input => "soft_eq_mic_restore.json",
        })
    }

    fn take_default(&self, side: Side, loopback: &AudioDevice, devices: &[AudioDevice]) {
        let taken = (|| {
            let current = self.ca.default_device(side)?;
            if current == loopback.id {
                return Ok(());
            }
            let previous = devices.iter().find(|d| d.id == current);
            // Coming from the other loopback, the device to give back is
            // still the one saved before.
            if let Some(p) = previous.filter(|p| !is_loopback(p)) {
                let saved = Value::from(dict! {"uid" => &p.uid, "name" => &p.name});
                write_conf(&self.restore_file(side), &saved.dumps())?;
            }
            self.ca.set_default_device(side, loopback.id)?;
            log::info!(
                "System {}: {} -> {}", side.as_str(), previous.map_or("?", |p| p.name.as_str()), loopback.name
            );
            io::Result::Ok(())
        })();
        if let Err(e) = taken {
            log::warn!("could not take the system {}: {e}", side.as_str());
        }
    }

    fn stop_route(&self, route: &mut Route, error: String) {
        let ran = route.stream.is_some();
        route.close();
        let old = std::mem::take(&mut route.status);
        route.status = Status { enabled: old.enabled, loopback: old.loopback, error, ..Status::default() };
        if ran || self.restore_file(route.side).exists() {
            self.restore_default(route.side);
        }
    }

    /// Puts the system device back where it was, else on anything real, if it
    /// is still on a loopback: the user may have chosen another since.
    fn restore_default(&self, side: Side) {
        let file = self.restore_file(side);
        let restored = (|| {
            let devices = self.ca.devices(side)?;
            let current = self.ca.default_device(side)?;
            if devices.iter().any(|d| d.id == current && is_loopback(d)) {
                let saved = std::fs::read_to_string(&file).ok().and_then(|t| Value::loads(&t).ok()).unwrap_or_default();
                let real = || devices.iter().filter(|d| !is_loopback(d));
                let before = real().find(|d| Some(d.uid.as_str()) == saved.get("uid").as_str());
                let Some(target) = before.or_else(|| real().next()) else { return Ok(()) };
                self.ca.set_default_device(side, target.id)?;
                log::info!("System {} restored: {}", side.as_str(), target.name);
            }
            match std::fs::remove_file(&file) {
                Err(e) if e.kind() != io::ErrorKind::NotFound => Err(e),
                _ => Ok(()),
            }
        })();
        if let Err(e) = restored {
            log::warn!("could not restore the system {}: {e}", side.as_str());
        }
    }

    // ── the chains ──────────────────────────────────────────────────────────

    fn offer_mic(&self) {
        self.mic.offer(MicChain::new(self.env.load_micro_state().as_ref()));
    }

    fn offer_output(&self, st: &mut State, surround: bool) {
        let state = self.env.load_eq_state(CHANNEL);
        let speakers = if surround { SPEAKERS } else { 2 };
        let renderer = self.renderer(st, speakers, state.as_ref().map_or(0.0, |s| s.boost_db));
        self.output.chain.offer(OutputChain::new(state.as_ref(), renderer));
    }

    fn renderer(&self, st: &mut State, speakers: usize, boost_db: f64) -> Renderer {
        let env = &self.env;
        let plain = downmix(speakers, &[0.0; SPEAKERS]);
        if !env.spatial_enabled(CHANNEL) || self.around.spatial_engine() == "none" {
            return Renderer::plain(plain);
        }
        let speakers_db = env.load_channel_gains(CHANNEL);
        if env.spatial_mode(CHANNEL) == "speakers" {
            return Renderer::plain(downmix(speakers, &speakers_db));
        }
        let auto = env.spatial_auto(CHANNEL);
        // A stereo source is never surround.
        let impulses = if auto && speakers == 2 { None } else { self.impulses(st, speakers) };
        let Some(impulses) = impulses else { return Renderer::plain(plain) };
        let (immersion, distance) = env.load_spatial_pct(CHANNEL);
        let levels = Levels { immersion: immersion as f64, distance: distance as f64, speakers_db, boost_db };
        Renderer::spatial(plain, Spatializer::new(impulses, &levels), auto)
    }

    /// The chosen HRIR's, kept while it stays the same: its convolver then
    /// goes on across reloads.
    fn impulses(&self, st: &mut State, speakers: usize) -> Option<Arc<Impulses>> {
        let id = Some(self.around.hrir_id()).filter(|id| asm_hrir::valid(id)).unwrap_or_else(|| DEFAULT_HRIR_ID.into());
        if let Some((loaded, n, impulses)) = &st.hrir
            && (loaded, *n) == (&id, speakers)
        {
            return Some(impulses.clone());
        }
        let path = asm_hrir::path(&id);
        let loaded = load_wav(&path).map_err(|e| e.to_string()).and_then(|w| hesuvi_impulses(&w, speakers));
        match loaded {
            Ok(i) => {
                let i = Arc::new(i);
                st.hrir = Some((id, speakers, i.clone()));
                Some(i)
            }
            Err(e) => {
                log::warn!("Spatial Audio off, HRIR {} unusable: {e}", path.display());
                None
            }
        }
    }
}

impl Drop for SoftEq {
    fn drop(&mut self) {
        self.stop();
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::fake::Mac;

    struct Around;
    impl Surroundings for Around {
        fn hrir_id(&self) -> String {
            String::new()
        }
        fn spatial_engine(&self) -> String {
            "hesuvi".into()
        }
        fn generic(&self, _: Side) -> String {
            String::new()
        }
        fn mic_override(&self) -> String {
            String::new()
        }
        fn balance(&self) -> [f64; 2] {
            [1.0, 0.5]
        }
    }

    struct Rig {
        mac: Mac,
        eq: SoftEq,
        home: tempfile::TempDir,
    }

    impl Rig {
        fn new(devices: &[&str], config: Config) -> Rig {
            let home = tempfile::tempdir().unwrap();
            let mac = Mac::new(devices);
            let eq = SoftEq::new(Arc::new(mac.clone()), Env::new(home.path()), Around);
            let rig = Rig { mac, eq, home };
            rig.write(".eq_mode", "sonar\n");
            config.save(&rig.eq.dir).unwrap();
            // Plain stereo, for the levels to be plain.
            rig.write("sonar_spatial_audio.json", r#"{"enabled": false}"#);
            rig
        }
        fn write(&self, file: &str, text: &str) {
            let dir = self.home.path().join(".config/arctis_manager");
            std::fs::create_dir_all(&dir).unwrap();
            std::fs::write(dir.join(file), text).unwrap();
        }
        fn status(&self, key: &str) -> Value {
            self.eq.status()[key].clone()
        }
        /// What comes out of the only stream for a constant `v` in.
        fn plays(&self, v: f32) -> Vec<f32> {
            let mut st = self.mac.0.lock().unwrap();
            let [(_, ends, process)] = &mut st.streams[..] else { panic!("not one stream") };
            let mut out = vec![SILENCE; ends.target_channels];
            process(&mut vec![[v; BLOCK]; ends.source_channels], &mut out);
            out.iter().map(|c| c[BLOCK - 1]).collect()
        }
    }

    const ON: Config = Config {
        enabled: true,
        output_device: String::new(),
        mic_enabled: false,
        mic_input_device: String::new(),
        surround: false,
    };
    const MAC: [&str; 4] = ["MacBook Speakers", "Arctis 7", LOOPBACK_2CH, LOOPBACK_16CH];

    #[test]
    fn the_output_goes_through_and_comes_back() {
        let rig = Rig::new(&MAC, ON);
        rig.eq.reload();
        assert_eq!(rig.mac.default_name(Side::Output), LOOPBACK_2CH);
        assert_eq!(rig.eq.output_loopback().unwrap(), LOOPBACK_2CH);
        assert_eq!((rig.status("input"), rig.status("output")), (LOOPBACK_2CH.into(), "Arctis 7".into()));
        assert_eq!(rig.plays(0.5), [0.5, 0.25], "with the balance");
        rig.eq.tick();
        assert_eq!(rig.mac.0.lock().unwrap().opened, 1);
        // The user picks another output: not fought.
        rig.mac.set_default_device(Side::Output, 1).unwrap();
        rig.eq.tick();
        assert_eq!(rig.mac.default_name(Side::Output), "MacBook Speakers");
        rig.mac.set_default_device(Side::Output, 3).unwrap();
        // The other EQ mode.
        rig.write(".eq_mode", "custom");
        rig.eq.tick();
        assert_eq!(rig.mac.default_name(Side::Output), "MacBook Speakers");
        assert!(!rig.eq.dir.join("soft_eq_restore.json").exists());
        assert_eq!((rig.status("running"), rig.status("mode")), (false.into(), "custom".into()));
    }

    #[test]
    fn a_curve_applies_while_it_plays() {
        let rig = Rig::new(&MAC, ON);
        rig.eq.reload();
        rig.plays(0.5);
        rig.write("sonar_eq_state_game.json", r#"{"bands": [], "boost_db": 6.0206}"#);
        rig.eq.reload();
        assert!((rig.plays(0.25)[0] - 0.5).abs() < 1e-3);
        assert_eq!(rig.mac.0.lock().unwrap().opened, 1, "the stream goes on");
    }

    #[test]
    fn nothing_is_left_on_a_loopback() {
        let rig = Rig::new(&MAC, ON);
        rig.eq.reload();
        rig.mac.unplug("Arctis 7");
        rig.eq.tick();
        assert_eq!(rig.mac.default_name(Side::Output), "MacBook Speakers");
        assert_eq!(rig.status("error"), "Headset output not found".into());
        rig.mac.plug("Arctis 7");
        rig.mac.0.lock().unwrap().refuse = true;
        rig.eq.tick();
        assert_eq!((rig.mac.default_name(Side::Output), rig.status("error")), ("MacBook Speakers".into(), "refused".into()));
        rig.mac.0.lock().unwrap().refuse = false;
        rig.eq.tick();
        assert_eq!(rig.mac.default_name(Side::Output), LOOPBACK_2CH);
        // A stream that stands still is opened again.
        rig.mac.0.lock().unwrap().stalled = true;
        rig.eq.tick();
        assert_eq!(rig.mac.0.lock().unwrap().opened, 3);
        rig.eq.stop();
        assert_eq!(rig.mac.default_name(Side::Output), "MacBook Speakers");
        assert!(rig.mac.0.lock().unwrap().streams.is_empty());
        rig.eq.reload();
        assert!(rig.mac.0.lock().unwrap().streams.is_empty(), "stopped for good");
    }

    /// A daemon that died left the Mac on the loopback.
    #[test]
    fn the_next_daemon_puts_the_output_back() {
        let rig = Rig::new(&MAC, Config::default());
        rig.mac.set_default_device(Side::Output, 3).unwrap();
        rig.write("soft_eq_restore.json", r#"{"uid": "uid:Arctis 7"}"#);
        rig.eq.tick();
        assert_eq!(rig.mac.default_name(Side::Output), "Arctis 7");
        // Not a loopback the user chose with the soft EQ off.
        rig.mac.set_default_device(Side::Output, 3).unwrap();
        rig.eq.tick();
        assert_eq!(rig.mac.default_name(Side::Output), LOOPBACK_2CH);
    }

    #[test]
    fn says_what_is_missing() {
        let rig = Rig::new(&["MacBook Speakers", "Arctis 7"], Config { output_device: "TV".into(), ..ON });
        rig.eq.tick();
        assert_eq!(rig.status("error"), "BlackHole 2ch is not installed: brew install blackhole-2ch".into());
        rig.mac.plug(LOOPBACK_2CH);
        rig.eq.tick();
        assert_eq!(rig.status("error"), "Output not found: TV".into());
        rig.mac.plug("TV");
        rig.mac.0.lock().unwrap().listening = Some(Listening::Denied);
        rig.eq.tick();
        assert!(rig.status("error").as_str().unwrap().contains("Microphone"));
        assert_eq!(rig.mac.default_name(Side::Output), "MacBook Speakers");
        // macOS asks: the sound stays where it is until it is answered.
        rig.mac.0.lock().unwrap().listening = Some(Listening::Undecided);
        rig.eq.tick();
        rig.eq.tick();
        assert_eq!((rig.mac.default_name(Side::Output), rig.mac.0.lock().unwrap().opened), ("MacBook Speakers".into(), 1));
        assert_eq!(rig.status("running"), false.into());
        rig.mac.0.lock().unwrap().listening = Some(Listening::Allowed);
        rig.eq.tick();
        assert_eq!((rig.mac.default_name(Side::Output), rig.mac.0.lock().unwrap().opened), (LOOPBACK_2CH.into(), 2));
        assert_eq!(rig.status("running"), true.into());
    }

    #[test]
    fn the_microphone_takes_the_other_loopback() {
        let rig = Rig::new(&MAC, Config { enabled: false, mic_enabled: true, ..ON });
        rig.eq.reload();
        assert_eq!(rig.mac.default_name(Side::Input), LOOPBACK_16CH);
        assert_eq!(rig.mac.default_name(Side::Output), "MacBook Speakers");
        assert_eq!(rig.plays(0.5), [0.5, 0.5]);
        let mic = rig.status("mic");
        assert_eq!((mic.get("input"), mic.get("output")), (&"Arctis 7".into(), &LOOPBACK_16CH.into()));
    }

    #[test]
    fn surround_sources_swap_the_loopbacks() {
        let rig = Rig::new(&MAC, Config { surround: true, mic_enabled: true, ..ON });
        rig.mac.0.lock().unwrap().layout = vec![1, 2, 3, 4, 5, 6, 33, 34];
        rig.eq.reload();
        let of = |side| rig.mac.default_name(side);
        assert_eq!((of(Side::Output), of(Side::Input)), (LOOPBACK_16CH.into(), LOOPBACK_2CH.into()));
        assert_eq!(rig.status("layout"), "7.1".into());
        Config { surround: true, mic_enabled: false, ..ON }.save(&rig.eq.dir).unwrap();
        rig.eq.tick();
        // The front, the centre and two surrounds.
        assert!((rig.plays(0.1)[0] - 0.1 * (1.0 + 3.0 * 0.7071)).abs() < 1e-4);
        // Back to stereo, the output is still restored to where it was.
        ON.save(&rig.eq.dir).unwrap();
        rig.eq.reload();
        assert_eq!(of(Side::Output), LOOPBACK_2CH);
        rig.eq.stop();
        assert_eq!(of(Side::Output), "MacBook Speakers");
    }

    #[test]
    fn speaker_layouts() {
        let feeds = |labels: &[u32]| {
            let (mix, name) = speaker_map(labels);
            (mix.iter().map(|r| r.iter().position(|v| *v == 1.0)).collect::<Vec<_>>(), name)
        };
        let some = |l: &[usize]| l.iter().copied().map(Some).collect::<Vec<_>>();
        assert_eq!(feeds(&[1, 2, 3, 4, 5, 6]), (some(&[0, 1, 2, 3, 4, 5]), "5.1".into()));
        assert_eq!(feeds(&[1, 2, 3, 4, 5, 6, 33, 34, 0, 0]), (some(&[0, 1, 2, 3, 6, 7, 4, 5]), "7.1".into()));
        assert_eq!(feeds(&[1, 2]), (some(&[0, 1]), "2.0".into()));
        assert_eq!(feeds(&[0; 16]), (some(&[0, 1]), String::new()));
        assert_eq!(speaker_map(&[1, 2, 9]).0[2][4..6], [0.7071, 0.7071]);
    }

    #[test]
    fn the_config_survives_damage() {
        let dir = tempfile::tempdir().unwrap();
        assert_eq!(Config::load(dir.path()), Config::default());
        ON.save(dir.path()).unwrap();
        assert_eq!(Config::load(dir.path()), ON);
        std::fs::write(dir.path().join("soft_eq.json"), "[1").unwrap();
        assert_eq!(Config::load(dir.path()), Config::default());
    }
}
