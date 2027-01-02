use crate::probe::Hooks;
use crate::store::{DIAL_INTERFACE, Store};
use crate::{hexed, lock};
use asm_base::{Clock, Dict, Value, pyfmt};
use asm_hidraw::{Hid, HidError};
use asm_profile::{Profile, Setting, Token, hex_bytes};
use std::collections::{BTreeMap, BTreeSet, HashSet, VecDeque};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex, Weak};

/// How long the headset's settings are waited for before device_init, and
/// how long when they win over the saved ones.
const READBACK_WAIT: f64 = 0.5;
const READBACK_WINS_WAIT: f64 = 3.0;
/// Lets a run of clicks settle before the flash is written: the Nova 7
/// firmware blocks every command for 1.5 s after a save.
const SAVE_DELAY: f64 = 2.0;
/// A feature report is ready this long after its request.
pub(crate) const FEATURE_DELAY: f64 = 0.2;
const POLL_STEP: f64 = 0.01;
const READ_TIMEOUT: f64 = 0.5;
/// Without a reply to what the kernel driver asks for this long, it may have
/// stopped asking.
const KERNEL_POLL_FALLBACK: f64 = 10.0;

/// What an [`Engine`] is made of.
pub struct Parts {
    pub profile: Arc<Profile>,
    pub product_id: i64,
    /// The sysfs name of the USB device.
    pub usb_path: String,
    /// The command interface; None: every command answers "gone".
    pub device: Option<Arc<dyn Hid>>,
    /// The other interfaces it reports on.
    pub extra: BTreeMap<i64, Arc<dyn Hid>>,
    pub store: Store,
    /// Where eq_bands.json and .eq_mode are.
    pub config_dir: PathBuf,
    pub clock: Arc<dyn Clock>,
    /// The interface on which the kernel polls (product id, `usb_path`).
    pub kernel_polls: fn(i64, &str) -> Option<i64>,
}

impl Parts {
    /// An engine without a device yet, its settings in `settings_dir`.
    pub fn new(
        profile: Arc<Profile>,
        product_id: i64,
        settings_dir: &Path,
        config_dir: PathBuf,
        clock: Arc<dyn Clock>,
    ) -> Parts {
        let store = Store::open(settings_dir, profile.vendor_id, product_id, &profile.settings);
        let (usb_path, extra) = (String::new(), BTreeMap::new());
        let kernel_polls = asm_hidraw::kernel_poll_interface;
        Parts { profile, product_id, usb_path, device: None, extra, store, config_dir, clock, kernel_polls }
    }
}

#[derive(Default)]
struct Links {
    device: Option<Arc<dyn Hid>>,
    extra: BTreeMap<i64, Arc<dyn Hid>>,
}

/// The settings_readback queries under way, by index in the profile.
#[derive(Default)]
struct ReadbackState {
    pending: BTreeSet<usize>,
    /// Replies count as the device's say on its settings.
    wins_window: bool,
    /// So do these, whenever they come.
    late: BTreeSet<usize>,
}

#[derive(Default)]
struct SaveTimer {
    due: f64,
    running: bool,
}

/// The status polls of the kernel driver, as last looked.
#[derive(Default)]
struct KernelPoll {
    interface: Option<i64>,
    since: f64,
}

type OnChange = Arc<dyn Fn(&Dict) + Send + Sync>;
type OnKey = Arc<dyn Fn(&str, &Value) + Send + Sync>;

/// One headset. Share it with an `Arc`; every method takes `&self`, and no
/// callback runs under a lock.
pub struct Engine {
    pub profile: Arc<Profile>,
    pub product_id: i64,
    pub usb_path: String,
    pub store: Store,
    pub(crate) config_dir: PathBuf,
    pub(crate) clock: Arc<dyn Clock>,
    pub(crate) hooks: Hooks,
    /// The EQ mode the on-device equaliser was last set for.
    pub(crate) applied_eq_mode: Mutex<Option<&'static str>>,
    this: Weak<Engine>,
    links: Mutex<Links>,
    /// When the last command went out; held while one does.
    wire: Mutex<f64>,
    /// Requests sent whose replies carry no opcode, oldest first: the device
    /// answers in order.
    untagged: Mutex<VecDeque<i64>>,
    raw: Mutex<Dict>,
    last_status: Mutex<f64>,
    /// When the main status request was last answered, whoever sent it.
    last_main_reply: Mutex<f64>,
    kernel_polls: fn(i64, &str) -> Option<i64>,
    kernel_poll: Mutex<KernelPoll>,
    last_push: Mutex<f64>,
    readback: Mutex<ReadbackState>,
    save: Mutex<SaveTimer>,
    on_change: Mutex<Option<OnChange>>,
    on_key: Mutex<Option<OnKey>>,
}

/// A command as bytes: a value above 0xff (a request with its report id)
/// spans two.
fn encode(values: &[i64]) -> Vec<u8> {
    values.iter().flat_map(|v| hex_bytes(*v)).collect()
}

/// `value.<name>`: a byte computed from a setting's value.
fn derived(name: &str, v: i64) -> Option<i64> {
    let seconds = v.wrapping_mul(60);
    Some(match name {
        "enabled" => i64::from(v != 0),
        "at_least_1" => v.max(1),
        "minutes_as_seconds_hi" => seconds >> 8 & 0xff,
        "minutes_as_seconds_lo" => seconds & 0xff,
        "b0" => v & 0xff,
        "b1" => v >> 8 & 0xff,
        "b2" => v >> 16 & 0xff,
        _ => return None,
    })
}

/// "settings.<name>[.<derived>]".
fn setting_ref(symbol: &str) -> Option<(&str, Option<&str>)> {
    let s = symbol.strip_prefix("settings.")?;
    Some(s.split_once('.').map_or((s, None), |(name, how)| (name, Some(how))))
}

/// The settings a frame carries.
fn frame_settings(frame: &[Token]) -> impl Iterator<Item = &str> {
    frame.iter().filter_map(|t| match t {
        Token::Symbol(s) => setting_ref(s).map(|(name, _)| name),
        Token::Byte(_) => None,
    })
}

/// ['sleep', ms]: a pause instead of a command, in seconds.
fn pause_of(frame: &[Token]) -> Option<f64> {
    match frame {
        [Token::Symbol(s), Token::Byte(ms)] if s == "sleep" => Some(*ms as f64 / 1000.0),
        _ => None,
    }
}

fn sendable(s: &Setting) -> bool {
    !s.update_sequence.is_empty() || s.extra.contains_key("ten_band_eq")
}

impl Engine {
    pub fn new(parts: Parts) -> Arc<Engine> {
        Arc::new_cyclic(|this| Engine {
            profile: parts.profile,
            product_id: parts.product_id,
            usb_path: parts.usb_path,
            store: parts.store,
            config_dir: parts.config_dir,
            clock: parts.clock,
            hooks: Hooks::default(),
            applied_eq_mode: Mutex::default(),
            this: this.clone(),
            links: Mutex::new(Links { device: parts.device, extra: parts.extra }),
            wire: Mutex::new(f64::NEG_INFINITY),
            untagged: Mutex::default(),
            raw: Mutex::default(),
            last_status: Mutex::new(f64::NEG_INFINITY),
            last_main_reply: Mutex::new(f64::NEG_INFINITY),
            kernel_polls: parts.kernel_polls,
            kernel_poll: Mutex::default(),
            last_push: Mutex::new(f64::NEG_INFINITY),
            readback: Mutex::default(),
            save: Mutex::default(),
            on_change: Mutex::default(),
            on_key: Mutex::default(),
        })
    }

    /// Releases the interfaces; every later command answers "gone".
    pub fn close(&self) {
        let links = std::mem::take(&mut *lock(&self.links));
        for d in links.device.iter().chain(links.extra.values()) {
            d.close();
        }
    }

    fn device(&self) -> Result<Arc<dyn Hid>, HidError> {
        lock(&self.links).device.clone().ok_or(HidError::Gone)
    }

    /// Called with the parsed status whenever a report changes it.
    pub fn on_status_change(&self, f: impl Fn(&Dict) + Send + Sync + 'static) {
        *lock(&self.on_change) = Some(Arc::new(f));
    }

    /// Called with the name and raw value of each status value that changed.
    pub fn on_status_key(&self, f: impl Fn(&str, &Value) + Send + Sync + 'static) {
        *lock(&self.on_key) = Some(Arc::new(f));
    }

    // Commands.

    /// Runs `op` on the command interface, one at a time and with the
    /// family's minimum gap between two.
    pub(crate) fn command<T>(&self, op: impl FnOnce(&dyn Hid) -> Result<T, HidError>) -> Result<T, HidError> {
        let mut last = lock(&self.wire);
        self.device()?;
        let gap = self.profile.time_between_commands_ms as f64 / 1000.0;
        let wait = *last + gap - self.clock.monotonic();
        if gap > 0.0 && wait > 0.0 {
            self.clock.sleep(wait);
        }
        let out = op(&*self.device()?);
        *last = self.clock.monotonic();
        out
    }

    pub(crate) fn send(&self, values: &[i64]) -> Result<(), HidError> {
        self.send_frame(&encode(values))
    }

    pub(crate) fn send_frame(&self, frame: &[u8]) -> Result<(), HidError> {
        if self.left_to_kernel(frame) {
            // Still says when the headset is gone.
            return self.device().map(drop);
        }
        self.command(|d| {
            let status = self.profile.status.as_ref();
            let request = status.into_iter().flat_map(|s| s.response_mapping.iter().filter_map(|m| m.reply_to));
            // Queued first: the reply may be read before write returns.
            let request = request.into_iter().find(|r| hex_bytes(*r) == frame);
            lock(&self.untagged).extend(request);
            d.write(frame).inspect_err(|_| {
                // No reply will come: left queued, it would take the next
                // request's (#507).
                let mut pending = lock(&self.untagged);
                if let Some(i) = pending.iter().rposition(|r| Some(*r) == request) {
                    pending.remove(i);
                }
            })
        })
    }

    /// The interface on which the kernel driver asks for the status.
    fn polled_by_kernel(&self) -> Option<i64> {
        let polled = (self.kernel_polls)(self.product_id, &self.usb_path)
            .filter(|i| self.profile.listen_interfaces.contains(i));
        let mut known = lock(&self.kernel_poll);
        if polled.is_some() && known.interface.is_none() {
            log::info!("The kernel driver polls this headset's status: reading its replies instead of asking too");
            known.since = self.clock.monotonic();
        }
        known.interface = polled;
        polled
    }

    /// Whether `frame` is a status request the kernel driver sends, to a
    /// device that cannot take both (#482). Its first reply is waited for as
    /// long as one that got lost.
    fn left_to_kernel(&self, frame: &[u8]) -> bool {
        let Some(status) = &self.profile.status else { return false };
        let mut requests = std::iter::once(&status.request).chain(&status.extra_requests);
        if !asm_hidraw::kernel_polls_alone(self.product_id)
            || !requests.any(|r| hex_bytes(*r) == frame)
            || self.polled_by_kernel().is_none()
        {
            return false;
        }
        let heard = lock(&self.last_main_reply).max(lock(&self.kernel_poll).since);
        self.clock.monotonic() - heard < KERNEL_POLL_FALLBACK
    }

    pub(crate) fn forget_untagged(&self) {
        lock(&self.untagged).clear();
    }

    /// Writes `data` as it is, without padding or gap, to HID interface
    /// `interface`: a feature report or an output one. Serialised with the
    /// commands; "gone" when that interface is not open.
    pub fn send_report(&self, interface: i64, feature: bool, data: &[u8]) -> Result<(), HidError> {
        let _wire = lock(&self.wire);
        let command = self.device()?;
        let device = if interface == self.profile.command_interface {
            command
        } else {
            lock(&self.links).extra.get(&interface).cloned().ok_or(HidError::Gone)?
        };
        if feature { device.set_feature(data) } else { device.write_output(data) }
    }

    /// Asks for the status and whatever else the profile polls. The replies
    /// come through [`Engine::read_loop`].
    pub fn request_status(&self) -> Result<(), HidError> {
        let Some(status) = &self.profile.status else { return Ok(()) };
        self.forget_untagged();
        self.send(&[status.request])?;
        self.request_extra_status()
    }

    /// Asks for what the main status request does not answer. Only a headset
    /// that is gone is an error: the status itself came through.
    pub fn request_extra_status(&self) -> Result<(), HidError> {
        for r in self.profile.status.iter().flat_map(|s| &s.extra_requests) {
            match self.send(&[*r]) {
                Err(HidError::Gone) => return Err(HidError::Gone),
                Err(e) => log::debug!("Extra status request {r:#04x} failed: {e}"),
                Ok(()) => {}
            }
        }
        Ok(())
    }

    /// The periodic [`Engine::request_status`]: leaves out the request the
    /// kernel driver sends already. Twice the traffic makes some dongles drop
    /// off the bus (#271).
    pub fn poll_status(&self) -> Result<(), HidError> {
        let polled = self.polled_by_kernel();
        let fresh = self.clock.monotonic() - *lock(&self.last_main_reply) < KERNEL_POLL_FALLBACK;
        if polled.is_some() && fresh { self.request_extra_status() } else { self.request_status() }
    }

    /// Whether the headset answers a status request within `timeout`
    /// seconds; true for one that has no status.
    pub fn probe_status(&self, timeout: f64) -> bool {
        let Some(status) = &self.profile.status else { return true };
        // The kernel driver asks in its own time.
        let timeout =
            if self.left_to_kernel(&encode(&[status.request])) { timeout.max(KERNEL_POLL_FALLBACK) } else { timeout };
        let sent = self.clock.monotonic();
        self.forget_untagged();
        self.send(&[status.request]).is_ok() && self.wait_until(timeout, || *lock(&self.last_status) >= sent)
    }

    /// Polls `done` for up to `timeout` seconds.
    pub(crate) fn wait_until(&self, timeout: f64, done: impl Fn() -> bool) -> bool {
        let deadline = self.clock.monotonic() + timeout;
        while !done() {
            if self.clock.monotonic() >= deadline {
                return false;
            }
            self.clock.sleep(POLL_STEP);
        }
        true
    }

    /// Sent before the device is released; best effort.
    pub fn send_shutdown_commands(&self) {
        for frame in &self.profile.shutdown_commands {
            let sent = self.resolve(frame, None).and_then(|v| self.send(&v).map_err(|e| e.to_string()));
            if let Err(e) = sent {
                log::warn!("Shutdown command {frame:?} failed: {e}");
            }
        }
    }

    // Settings.

    /// A setting's current value, else its profile default.
    pub fn setting_value(&self, name: &str) -> i64 {
        self.store.get(name).unwrap_or_else(|| self.profile.default_int(name))
    }

    fn accepts(&self, name: &str, v: i64) -> bool {
        self.profile.setting(name).is_none_or(|s| s.accepts(v))
    }

    /// The bytes of a profile frame; `value` is the setting being sent.
    fn resolve(&self, frame: &[Token], value: Option<i64>) -> Result<Vec<i64>, String> {
        let mut out = Vec::with_capacity(frame.len());
        for t in frame {
            let symbol = match t {
                Token::Byte(b) => {
                    out.push(*b);
                    continue;
                }
                Token::Symbol(s) => s.as_str(),
            };
            let resolved = if let Some((name, how)) = setting_ref(symbol) {
                let v = self.setting_value(name);
                how.map_or(Some(v), |how| derived(how, v))
            } else if symbol == "status.request" {
                let Some(status) = &self.profile.status else {
                    log::warn!("device status configuration is not available, skipping status.request");
                    continue;
                };
                Some(status.request)
            } else if symbol == "value" {
                value
            } else {
                symbol.strip_prefix("value.").zip(value).and_then(|(how, v)| derived(how, v))
            };
            out.push(resolved.ok_or_else(|| format!("invalid sequence value {}", pyfmt::repr_str(symbol)))?);
        }
        Ok(out)
    }

    fn send_setting(&self, s: &Setting, value: i64) -> Result<(), String> {
        if let Some(spec) = s.extra.get("ten_band_eq") {
            return self.send_ten_band(&s.name, spec, value).map_err(|e| e.to_string());
        }
        let frame = encode(&self.resolve(&s.update_sequence, Some(value))?);
        log::info!("send_command: {}={value} → {}", s.name, hexed(&frame));
        self.send_frame(&frame).map_err(|e| e.to_string())
    }

    /// A change made by the user: stored, then sent.
    pub fn set_setting(&self, name: &str, value: i64) -> Result<(), String> {
        let s = self.profile.setting(name).ok_or_else(|| format!("unknown setting {}", pyfmt::repr_str(name)))?;
        self.store.set(name, value).map_err(|e| e.to_string())?;
        if sendable(s) {
            self.send_setting(s, value)?;
            self.schedule_save();
        }
        Ok(())
    }

    /// Has the headset store its settings once changes have settled.
    fn schedule_save(&self) {
        if self.profile.save_command.is_empty() {
            return;
        }
        let Some(this) = self.this.upgrade() else { return };
        {
            let mut save = lock(&self.save);
            save.due = self.clock.monotonic() + SAVE_DELAY;
            if std::mem::replace(&mut save.running, true) {
                return;
            }
        }
        std::thread::spawn(move || {
            loop {
                let wait = {
                    let mut save = lock(&this.save);
                    let wait = save.due - this.clock.monotonic();
                    if wait <= 0.0 {
                        save.running = false;
                        break;
                    }
                    wait
                };
                this.clock.sleep(wait);
            }
            let frame = encode(&this.profile.save_command);
            log::info!("Saving the headset's settings to its flash ({})", hexed(&frame));
            if let Err(e) = this.send_frame(&frame) {
                log::warn!("could not save the headset's settings: {e}");
            }
        });
    }

    // Init and replay.

    /// Brings a newly attached headset to the saved settings, having asked
    /// for its own first. [`Engine::read_loop`] must already be running.
    /// True when most commands failed: the device looks wedged.
    pub fn init(&self) -> bool {
        log::info!("Initializing device...");
        let keep = self.readback_first();
        let (failed, attempted) = self.send_init_sequence("init_device", &keep);
        self.reset_eq_mode();
        self.reconcile_eq();
        // Closed under us: unplugged or suspending, not wedged.
        if failed * 2 <= attempted || self.device().is_err() {
            return false;
        }
        log::error!("init_device: {failed} of {attempted} commands failed, the device looks wedged");
        true
    }

    /// Sends the settings again after the headset came back on.
    pub fn replay(&self) {
        log::info!("Headset came back on — replaying its settings");
        // What it holds now (set from the phone app, say) may win.
        let keep = if self.profile.settings_readback_wins { self.readback_first() } else { HashSet::new() };
        self.send_init_sequence("settings replay", &keep);
        self.replay_missing();
        self.reset_eq_mode();
        self.reconcile_eq();
    }

    /// When settings last went out, on the engine's monotonic clock;
    /// negative infinity: never.
    pub fn last_push(&self) -> f64 {
        *lock(&self.last_push)
    }

    fn pushed(&self) {
        *lock(&self.last_push) = self.clock.monotonic();
    }

    /// Sends device_init and tells how many commands failed, of how many.
    /// Settings in `keep` are left as the device has them.
    fn send_init_sequence(&self, context: &str, keep: &HashSet<&str>) -> (usize, usize) {
        let left_to_device = |frame: &[Token]| {
            let mut names = frame_settings(frame).peekable();
            names.peek().is_some()
                && (frame_settings(frame).all(|n| keep.contains(n))
                    || names.any(|n| !self.accepts(n, self.setting_value(n))))
        };
        let frames = &self.profile.device_init;
        let (mut failed, mut attempted) = (0, 0);
        let mut sent: Vec<String> = Vec::new();
        for (i, frame) in frames.iter().enumerate() {
            if let Some(seconds) = pause_of(frame) {
                self.clock.sleep(seconds);
                continue;
            }
            if left_to_device(frame) {
                continue;
            }
            attempted += 1;
            let what = format!("{context} cmd {}/{}", i + 1, frames.len());
            let bytes = match self.resolve(frame, None) {
                Ok(v) => encode(&v),
                Err(e) => {
                    log::error!("{what} could not be built: {e}");
                    failed += 1;
                    continue;
                }
            };
            let result = self.send_frame(&bytes).or_else(|e| {
                if matches!(e, HidError::Gone) {
                    return Err(e);
                }
                log::warn!("{what} failed ({e}); retrying once.");
                self.send_frame(&bytes)
            });
            match result {
                Ok(()) => {
                    for n in frame_settings(frame) {
                        let s = format!("{n}={}", self.setting_value(n));
                        if !sent.contains(&s) {
                            sent.push(s);
                        }
                    }
                }
                Err(HidError::Gone) => return (failed + 1, attempted),
                Err(e) => {
                    failed += 1;
                    log::error!("{what} still failing after retry: {e}");
                }
            }
        }
        self.pushed();
        if !sent.is_empty() {
            log::info!("{context} sent the saved settings: {}", sent.join(", "));
        }
        (failed, attempted)
    }

    /// Sends the settings the user chose that device_init does not cover.
    fn replay_missing(&self) {
        let covered: HashSet<&str> = self.profile.device_init.iter().flat_map(|f| frame_settings(f)).collect();
        for s in &self.profile.settings {
            // One the headset also changes by itself, with a button say.
            let own = s.extra.get("replay").and_then(Value::as_bool) == Some(false);
            if own || covered.contains(s.name.as_str()) || !sendable(s) || !self.store.chosen(&s.name) {
                continue;
            }
            let v = self.setting_value(&s.name);
            if let Err(e) = self.send_setting(s, v) {
                log::warn!("Could not replay {}={v} after power-on: {e}", s.name);
            }
        }
        self.pushed();
    }

    // Settings readback.

    /// Asks the headset for its settings and waits for the replies. With
    /// settings_readback_wins they replace the saved ones; returned are the
    /// settings to leave alone, for want of a reply.
    fn readback_first(&self) -> HashSet<&str> {
        let rbs = &self.profile.settings_readback;
        if rbs.is_empty() {
            return HashSet::new();
        }
        let wins = self.profile.settings_readback_wins;
        let wait = if wins { READBACK_WINS_WAIT } else { READBACK_WAIT };
        *lock(&self.readback) =
            ReadbackState { pending: (0..rbs.len()).collect(), wins_window: true, late: BTreeSet::new() };
        self.request_readback();
        self.wait_until(wait, || lock(&self.readback).pending.is_empty());

        let mut state = lock(&self.readback);
        state.wins_window = false;
        let pending = state.pending.clone();
        if pending.is_empty() {
            return HashSet::new();
        }
        if wins {
            state.late = pending.clone();
        }
        drop(state);
        let unanswered: Vec<String> = pending.iter().map(|i| hexed(&rbs[*i].request)).collect();
        let unanswered = unanswered.join(", ");
        if !wins {
            log::info!(
                "Settings readback: no reply to {unanswered} within {wait} s; device_init sends the saved values"
            );
            return HashSet::new();
        }
        let keep: BTreeSet<&str> =
            pending.iter().flat_map(|i| rbs[*i].mapping.iter().map(|(name, _)| name.as_str())).collect();
        log::info!(
            "Settings readback: no reply to {unanswered} within {wait} s; device_init leaves these to the device: {}",
            keep.iter().copied().collect::<Vec<_>>().join(", ")
        );
        keep.into_iter().collect()
    }

    fn request_readback(&self) {
        for (i, rb) in self.profile.settings_readback.iter().enumerate() {
            if let Err(e) = self.send_frame(&rb.request) {
                log::warn!("Settings readback {} failed: {e}", hexed(&rb.request));
                continue;
            }
            if let Some((id, size)) = rb.feature {
                self.clock.sleep(FEATURE_DELAY);
                match self.get_feature(id, size) {
                    Ok(reply) => self.absorb_readback(&reply),
                    Err(e) => log::warn!("Settings readback feature report failed: {e}"),
                }
                lock(&self.readback).pending.remove(&i);
            }
        }
    }

    /// Reads a feature report; no command gap, none is being sent.
    pub(crate) fn get_feature(&self, id: u8, size: usize) -> Result<Vec<u8>, HidError> {
        let _wire = lock(&self.wire);
        self.device()?.get_feature(id, size)
    }

    /// Adopts what the headset reports for the settings never chosen here,
    /// or for all of them where its own win.
    fn absorb_readback(&self, frame: &[u8]) {
        if frame.is_empty() {
            return;
        }
        for (i, rb) in self.profile.settings_readback.iter().enumerate() {
            if !rb.matches(frame) {
                continue;
            }
            let device_wins = {
                let state = &mut *lock(&self.readback);
                let late = state.late.remove(&i);
                (state.wins_window || late) && self.profile.settings_readback_wins
            };
            let values = rb.values(frame);
            if device_wins {
                log::info!("Settings readback from the device: {values:?}");
            }
            for (name, v) in values {
                self.adopt(name, v, device_wins, rb.silent);
            }
            // Only now: whoever waits for the reply goes on to send these.
            lock(&self.readback).pending.remove(&i);
        }
    }

    fn adopt(&self, name: &str, v: i64, device_wins: bool, silent: bool) {
        if !self.accepts(name, v) {
            log::debug!("Readback {name}={v} is outside the profile's range, ignored");
            return;
        }
        let setting = self.profile.setting(name);
        let hidden = setting.is_some_and(Setting::hidden);
        if (self.store.chosen(name) && !device_wins && !hidden) || self.store.get(name) == Some(v) {
            return;
        }
        let from = if device_wins { "device" } else { "headset (never set here)" };
        log::info!("Adopting {name}={v} read back from the {from}");
        self.store.adopt(name, v);
        if let Some(s) = setting.filter(|s| !silent && sendable(s))
            && let Err(e) = self.send_setting(s, v)
        {
            log::warn!("could not send adopted setting {name}: {e}");
        }
    }

    // Reports.

    /// Reads and handles reports until `stop` is set or the device goes
    /// away, which is an error.
    pub fn read_loop(&self, stop: &Arc<AtomicBool>) -> Result<(), HidError> {
        let extra = lock(&self.links).extra.clone();
        if let Some(this) = self.this.upgrade() {
            for (interface, device) in extra {
                let (this, stop) = (this.clone(), stop.clone());
                std::thread::spawn(move || this.read_extra(interface, &*device, &stop));
            }
        }
        while !stop.load(Ordering::Relaxed) {
            if let Some(frame) = self.device()?.read(READ_TIMEOUT)? {
                self.handle(&frame);
            }
        }
        Ok(())
    }

    fn read_extra(&self, interface: i64, device: &dyn Hid, stop: &AtomicBool) {
        while !stop.load(Ordering::Relaxed) {
            match device.read(READ_TIMEOUT) {
                Err(_) => return,
                Ok(None) => {}
                Ok(Some(frame)) => {
                    if self.handle_from(interface, &frame) {
                        self.remember_dial(interface);
                    }
                }
            }
        }
    }

    /// The dial reports on `interface`: next time only that one is opened.
    fn remember_dial(&self, interface: i64) {
        if self.profile.listen_interfaces.contains(&interface)
            || self.store.get(DIAL_INTERFACE) == Some(interface)
        {
            return;
        }
        log::info!("Dial interface detected on interface {interface}, caching");
        if let Err(e) = self.store.set(DIAL_INTERFACE, interface) {
            log::warn!("could not cache the dial interface: {e}");
        }
    }

    /// Takes in one input report of the command interface; true when it
    /// carried status.
    pub fn handle(&self, frame: &[u8]) -> bool {
        self.handle_from(self.profile.command_interface, frame)
    }

    fn handle_from(&self, interface: i64, frame: &[u8]) -> bool {
        if frame.is_empty() {
            return false;
        }
        self.hooks.feed(frame);
        self.absorb_readback(frame);
        let Some(status) = &self.profile.status else { return false };
        let (asked, answers) = {
            let mut pending = lock(&self.untagged);
            (!pending.is_empty(), asm_hidraw::pop_answered(&mut pending, self.product_id, frame))
        };
        let answers = answers.or_else(|| {
            // Not asked for here: the kernel driver did.
            let kernels = !asked && status.is_untagged() && lock(&self.kernel_poll).interface == Some(interface);
            kernels.then(|| asm_hidraw::kernel_request_answered(self.product_id, frame, status.request)).flatten()
        });
        let Some(values) = status.status_values(frame, answers) else { return false };
        let now = self.clock.monotonic();
        *lock(&self.last_status) = now;
        if status.is_main_reply(frame, answers) {
            *lock(&self.last_main_reply) = now;
        }
        let changed: Vec<(String, Value)> = {
            let mut raw = lock(&self.raw);
            let new = values.into_iter().filter(|(k, v)| raw.get(k) != Some(v)).collect::<Vec<_>>();
            raw.extend(new.iter().cloned());
            new
        };
        if changed.is_empty() {
            return true;
        }
        let on_key = lock(&self.on_key).clone();
        if let Some(f) = on_key {
            changed.iter().for_each(|(k, v)| f(k, v));
        }
        let on_change = lock(&self.on_change).clone();
        if let Some(f) = on_change {
            f(&self.status());
        }
        true
    }

    /// The status as the GUI shows it.
    pub fn status(&self) -> Dict {
        let raw = lock(&self.raw).clone();
        self.profile.parse_all(&raw)
    }

    /// One status value as the headset sent it; Null when it has not.
    pub fn raw_status(&self, name: &str) -> Value {
        lock(&self.raw).get(name).cloned().unwrap_or_default()
    }

    /// Whether the headset itself, not just its dongle, is on.
    pub fn online(&self) -> bool {
        let Some(online) = &self.profile.online else { return true };
        let status = self.status();
        let Some(actual) = status.get(&online.variable) else { return false };
        // An on_off value reads 'on'; some profiles compare it to 'online'.
        let same = |v: &Value| match v {
            Value::Str(s) => Value::Str(match s.to_lowercase().as_str() {
                "online" => "on".into(),
                "offline" => "off".into(),
                other => other.into(),
            }),
            v => v.clone(),
        };
        same(actual) == same(&online.value)
    }
}
