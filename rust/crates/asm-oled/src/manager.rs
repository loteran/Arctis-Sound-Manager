use crate::canvas::Canvas;
use crate::protocol::Protocol;
use crate::renderer::{
    FontSizes, Offsets, Renderer, Status, eq_chat_line, eq_line, line_width, profile_line,
};
use crate::{Config, WeatherService};
use asm_base::{Clock, Dict, Value, pyfmt};
use asm_hidraw::HidError;
use std::collections::HashSet;
use std::panic::{AssertUnwindSafe, catch_unwind};
use std::sync::{Arc, Condvar, Mutex, MutexGuard, PoisonError};
use std::time::Duration;

/// What the manager needs from the daemon. It calls from several threads.
pub trait Host: Send + Sync {
    /// Sends one report on a HID interface of the headset, as a feature
    /// report or an output one. `data` starts with the report id, except for
    /// devices that take unnumbered reports. `Gone` ends the attempt; a
    /// timeout means it was sent but not acknowledged.
    fn send_report(&self, interface: i64, feature: bool, data: &[u8]) -> Result<(), HidError>;
    /// A general setting; Null when it is not known.
    fn setting(&self, name: &str) -> Value;
    /// The parsed readings; None while the headset has reported none.
    fn parsed_status(&self) -> Option<Dict>;
    fn active_profile_name(&self) -> String;
    /// The ASM channels something plays into; empty when that is not known.
    fn playing_channels(&self) -> Vec<String>;
    /// Whether the headset's own equalizer plays, not Sonar.
    fn hardware_eq_active(&self) -> bool;
    /// The preset selected for a channel.
    fn sonar_preset(&self, channel: &str) -> String;
    /// "Artist - Title", or "".
    fn now_playing(&self) -> String;
    /// Whether the session is locked or idle.
    fn user_away(&self) -> bool;
}

const REFRESH_INTERVAL: f64 = 5.0;
const SPLASH_DURATION: f64 = 3.0;
/// Between two looks at whether a line has to scroll. A change of its text or
/// of the settings ends the wait.
const IDLE_WAIT: f64 = 5.0;
/// A frame the panel already shows is only sent again after this long, for a
/// panel that lost it: the Nova Pro ones sleep after a minute without any.
const RESEND_KEEPALIVE: f64 = 60.0;
const RESEND: f64 = 300.0;
/// Less than this is not worth scrolling down for.
const VERTICAL_DEADZONE: i32 = 3;
/// Frames in a row that found the interface busy before the screen is left
/// alone for a while.
const BUSY_FRAMES: u32 = 3;
const BUSY_SUSPEND: f64 = 60.0;
const SEND_ATTEMPTS: u32 = 5;
/// The preamble holds this long, and each of its reports needs a pause.
const PREAMBLE_REFRESH: f64 = 10.0;
const PREAMBLE_GAP: f64 = 0.25;
const BURN_IN_INTERVAL: f64 = 60.0;
const BURN_IN_POSITIONS: [(i32, i32); 9] =
    [(0, 0), (1, 0), (1, 1), (0, 1), (-1, 1), (-1, 0), (-1, -1), (0, -1), (1, -1)];
/// How long the user has to be away for the screen to go off.
const AWAY_DELAY: f64 = 30.0;
const STOP_TIMEOUT: Duration = Duration::from_secs(2);

const WHEEL_KEYS: [&str; 3] = ["station_volume", "chat_mix", "media_mix"];
/// Whose equalizer is shown when several channels play.
const EQ_CHANNEL_PRIORITY: [&str; 5] = ["game", "media", "aux", "output", "chat"];

/// What scrolls on its own.
#[derive(Clone, Copy, PartialEq, Eq)]
enum Line {
    /// The whole screen below its header, up and down.
    Page,
    Eq,
    Profile,
    EqChat,
    Media,
}

const LINES: [Line; 5] = [Line::Page, Line::Eq, Line::Profile, Line::EqChat, Line::Media];

/// Seconds per pixel at a scroll speed.
fn step_time(speed: i64) -> f64 {
    match speed {
        1 => 0.8,
        2 => 0.4,
        4 => 0.1,
        5 => 0.05,
        _ => 0.2,
    }
}

fn lock<T>(m: &Mutex<T>) -> MutexGuard<'_, T> {
    m.lock().unwrap_or_else(PoisonError::into_inner)
}

/// What the loops wait for.
#[derive(Default)]
pub(crate) struct Signals {
    pub(crate) stop: bool,
    /// Lines that have to start over.
    restart: [bool; LINES.len()],
    /// Loops still running.
    loops: usize,
}

pub(crate) struct State {
    /// The firmware has the screen.
    handed_back: bool,
    pub(crate) brightness_sent: Option<i64>,
    pub(crate) shown: Option<Status>,
    /// `shown` as drawn, and the height of its header.
    pub(crate) image: Option<(Arc<Canvas>, i32)>,
    blink: bool,
    /// When the user last did something, on the monotonic clock like every
    /// time here.
    pub(crate) last_activity: f64,
    pub(crate) screen_off: bool,
    off_for_away: bool,
    offsets: [i32; LINES.len()],
    eq_channel: String,
    burn_in_step: usize,
    burn_in_moved: f64,
    pub(crate) splash_until: f64,
    now_playing: String,
    /// Wheels whose position is known: the first report is not a turn.
    wheels_seen: HashSet<String>,
    waking: bool,
    busy_frames: u32,
    pub(crate) suspended_until: f64,
}

/// What the panel was last sent.
struct Screen {
    /// When its preamble was.
    preamble: f64,
    /// The frame it shows and when that was sent; None when not known.
    frame: Option<(Vec<Vec<u8>>, f64)>,
}

/// Draws the status screen, keeps the panel awake or dark, and scrolls what
/// does not fit. Drives one attached headset.
pub struct Manager {
    host: Box<dyn Host>,
    weather: Arc<WeatherService>,
    clock: Arc<dyn Clock>,
    interface: i64,
    feature: bool,
    reload_on_exit: bool,
    keepalive: bool,
    protocol: Protocol,
    renderer: Renderer,
    pub(crate) signals: Mutex<Signals>,
    signalled: Condvar,
    pub(crate) state: Mutex<State>,
    /// Held while the reports of one frame go out: another's in between would
    /// garble it.
    screen: Mutex<Screen>,
}

impl Manager {
    /// The error is a screen this version cannot drive.
    pub fn new(
        host: Box<dyn Host>,
        config: &Config,
        weather: Arc<WeatherService>,
        clock: Arc<dyn Clock>,
    ) -> Result<Arc<Manager>, String> {
        let state = State {
            handed_back: false,
            brightness_sent: None,
            shown: None,
            image: None,
            blink: false,
            last_activity: clock.monotonic(),
            screen_off: false,
            off_for_away: false,
            offsets: Default::default(),
            eq_channel: "game".into(),
            burn_in_step: 0,
            burn_in_moved: f64::NEG_INFINITY,
            splash_until: f64::NEG_INFINITY,
            now_playing: String::new(),
            wheels_seen: HashSet::new(),
            waking: false,
            busy_frames: 0,
            suspended_until: f64::NEG_INFINITY,
        };
        Ok(Arc::new(Manager {
            host,
            weather,
            clock,
            interface: config.interface,
            feature: config.feature,
            reload_on_exit: config.reload_on_exit,
            keepalive: config.keepalive,
            protocol: Protocol::new(config)?,
            renderer: Renderer { width: config.width, height: config.height },
            signals: Mutex::default(),
            signalled: Condvar::new(),
            state: Mutex::new(state),
            screen: Mutex::new(Screen { preamble: f64::NEG_INFINITY, frame: None }),
        }))
    }

    fn flag(&self, name: &str) -> bool {
        self.host.setting(name).truthy()
    }

    fn int(&self, name: &str) -> i64 {
        pyfmt::int_of(&self.host.setting(name)).unwrap_or(0)
    }

    fn text(&self, name: &str) -> String {
        self.host.setting(name).as_str().unwrap_or("").to_string()
    }

    /// Shows the splash and starts the loops, all in the background: a panel
    /// that does not acknowledge can hold up a write for seconds.
    pub fn start(self: &Arc<Self>) {
        self.spawn(|m| {
            m.set_brightness(m.int("oled_brightness"));
            m.show_splash();
            m.refresh_loop();
        });
        for line in LINES {
            self.spawn(move |m| m.scroll_loop(line));
        }
        log::info!("OledManager started (interval={REFRESH_INTERVAL:.1}s)");
    }

    /// The screen is decoration: a panic in here must not go any further.
    fn spawn(self: &Arc<Self>, run: impl FnOnce(&Arc<Manager>) + Send + 'static) {
        lock(&self.signals).loops += 1;
        let this = self.clone();
        std::thread::spawn(move || {
            if catch_unwind(AssertUnwindSafe(|| run(&this))).is_err() {
                log::error!("OLED loop ended: it panicked");
            }
            lock(&this.signals).loops -= 1;
            this.signalled.notify_all();
        });
    }

    /// Ends the loops, waiting two seconds at most, and gives the screen
    /// back where the profile asks for that. For good: nothing is drawn after.
    pub fn stop(&self) {
        {
            let mut signals = lock(&self.signals);
            signals.stop = true;
            self.signalled.notify_all();
            drop(self.signalled.wait_timeout_while(signals, STOP_TIMEOUT, |s| s.loops > 0));
        }
        if self.reload_on_exit {
            let mut screen = lock(&self.screen);
            let _ = self.write(&self.protocol.return_to_ui(), false);
            screen.frame = None;
        }
        log::info!("OledManager stopped");
    }

    fn stopped(&self) -> bool {
        lock(&self.signals).stop
    }

    /// Sleeps; true when stopped, or `line` restarted, before that.
    fn wait(&self, seconds: f64, line: Option<Line>) -> bool {
        let pending = |s: &mut Signals| s.stop || line.is_some_and(|l| s.restart[l as usize]);
        let timeout = Duration::try_from_secs_f64(seconds).unwrap_or_default();
        let waited = self.signalled.wait_timeout_while(lock(&self.signals), timeout, |s| !pending(s));
        pending(&mut waited.unwrap_or_else(PoisonError::into_inner).0)
    }

    /// Writes one report, with a few attempts. A write the panel did not
    /// acknowledge counts: it draws it anyway.
    fn write(&self, packet: &[u8], feature: bool) -> Result<(), HidError> {
        let mut attempt = 1;
        loop {
            match self.host.send_report(self.interface, feature, packet) {
                Err(HidError::Io(e)) if e.raw_os_error() == Some(libc::ETIMEDOUT) => {
                    log::debug!("OLED write not acknowledged — treating as sent, the panel draws it anyway");
                    return Ok(());
                }
                Err(HidError::Io(_)) if attempt < SEND_ATTEMPTS => {
                    self.clock.sleep(f64::from(attempt * attempt) / 1000.0);
                    attempt += 1;
                }
                Err(e) => {
                    log::debug!("OLED write failed after {attempt} attempts: {e}");
                    return Err(e);
                }
                Ok(()) => return Ok(()),
            }
        }
    }

    /// Writes a control report, unless stopped.
    fn control(&self, packet: &[u8]) {
        if !self.stopped() {
            let _ = self.write(packet, false);
        }
    }

    /// Takes the screen from the firmware and shows a frame; the last error
    /// if a part of it did not get through. Sends nothing when the screen
    /// shows that frame already.
    pub(crate) fn show(&self, packets: Vec<Vec<u8>>) -> Result<(), HidError> {
        let mut screen = lock(&self.screen);
        lock(&self.state).handed_back = false;
        let preamble = self.protocol.preamble();
        if !preamble.is_empty() && self.clock.monotonic() - screen.preamble >= PREAMBLE_REFRESH {
            for packet in &preamble {
                self.control(packet);
                self.clock.sleep(PREAMBLE_GAP);
            }
            screen.preamble = self.clock.monotonic();
            screen.frame = None; // it clears the panel
        }
        let resend = if self.keepalive { RESEND_KEEPALIVE } else { RESEND };
        if let Some((shown, at)) = &screen.frame
            && *shown == packets
            && self.clock.monotonic() - at < resend
        {
            return Ok(());
        }
        let mut result = Ok(());
        for packet in &packets {
            if self.stopped() {
                break;
            }
            if let Err(e) = self.write(packet, self.feature) {
                result = Err(e);
            }
        }
        // After a failure the panel may hold half of it.
        screen.frame = result.is_ok().then(|| (packets, self.clock.monotonic()));
        result
    }

    /// The panel does not show the last frame any more.
    fn forget_frame(&self) {
        lock(&self.screen).frame = None;
    }

    /// Draws the splash and leaves it for a few seconds.
    pub fn show_splash(&self) {
        if !self.flag("oled_custom_display") {
            return;
        }
        lock(&self.state).splash_until = self.clock.monotonic() + SPLASH_DURATION;
        let _ = self.show(self.protocol.frame(&self.renderer.splash()));
        self.forget_frame();
    }

    pub fn set_brightness(&self, level: i64) {
        self.control(&self.protocol.brightness(level));
        lock(&self.state).brightness_sent = Some(level);
    }

    pub(crate) fn keep_brightness(&self) {
        let level = self.int("oled_brightness");
        if self.keepalive || lock(&self.state).brightness_sent != Some(level) {
            self.set_brightness(level);
        }
    }

    pub(crate) fn go_dark(&self) {
        if self.protocol.can_go_dark() {
            self.control(&self.protocol.brightness(0));
        } else {
            let _ = self.show(self.protocol.blank_frame());
        }
        self.forget_frame();
    }

    pub(crate) fn hand_back(&self) {
        let mut screen = lock(&self.screen);
        self.control(&self.protocol.return_to_ui());
        *screen = Screen { preamble: f64::NEG_INFINITY, frame: None };
        lock(&self.state).handed_back = true;
    }

    /// The `oled_custom_display` setting changed.
    pub fn set_custom_display(&self, enabled: bool) {
        if enabled {
            self.update_display(true);
        } else {
            self.hand_back();
        }
    }

    /// Draws again with the current settings.
    pub fn refresh(&self) {
        if self.flag("oled_custom_display") {
            self.update_display(true);
        }
    }

    /// The weather settings changed.
    pub fn invalidate_weather_cache(&self) {
        self.weather.invalidate();
    }

    fn restart(&self, lines: &[Line]) {
        {
            let mut state = lock(&self.state);
            lines.iter().for_each(|l| state.offsets[*l as usize] = 0);
        }
        let mut signals = lock(&self.signals);
        lines.iter().for_each(|l| signals.restart[*l as usize] = true);
        self.signalled.notify_all();
    }

    /// Everything there is to show, but the offsets.
    fn collect(&self, parsed: &Dict) -> Status {
        let percent = |key: &str| {
            let v = parsed.get(key).and_then(pyfmt::int_of).unwrap_or(-1);
            v.clamp(-1, i64::from(i32::MAX)) as i32
        };
        let string = |key: &str| parsed.get(key).and_then(Value::as_str).unwrap_or("");
        let power = pyfmt::strip(string("headset_power_status")).to_lowercase();
        let connected = !matches!(power.as_str(), "off" | "offline");
        let battery_percent = percent("headset_battery_charge");
        let sonar = !self.host.hardware_eq_active();
        let channel = if sonar && self.flag("oled_show_eq") {
            self.listened_channel()
        } else {
            lock(&self.state).eq_channel.clone()
        };
        let (eq_label, eq_preset) = self.displayed_eq(&channel);
        let show_media = self.flag("oled_show_media");
        let now_playing = if show_media { self.host.now_playing() } else { String::new() };
        let mut restart = Vec::new();
        let blink = {
            let mut state = lock(&self.state);
            if state.eq_channel != channel {
                state.eq_channel = channel;
                restart.push(Line::Eq);
            }
            if state.now_playing != now_playing {
                state.now_playing = now_playing.clone();
                restart.push(Line::Media);
            }
            state.blink = !state.blink;
            state.blink
        };
        self.restart(&restart);

        let (lat, lon) = (self.host.setting("weather_lat"), self.host.setting("weather_lon"));
        let weather = (self.flag("weather_enabled") && lat.truthy() && lon.truthy()).then(|| {
            let mut city = self.text("weather_city_display");
            if city.is_empty() {
                city = self.text("weather_location");
            }
            self.weather.get(&lat, &lon, &self.text("weather_units"), &city)
        });
        let font = |name: &str| {
            let size = self.int(&format!("oled_font_{name}"));
            size.clamp(0, 100) as i32
        };
        let order = self.host.setting("oled_display_order");
        Status {
            battery_percent,
            charging: power == "cable_charging",
            time: clock_text(self.clock.wall(), self.flag("oled_time_24h")),
            active_profile: self.host.active_profile_name(),
            connected,
            blink,
            eq_preset,
            eq_label,
            weather: weather.flatten(),
            show_time: self.flag("oled_show_time"),
            show_battery: self.flag("oled_show_battery") && (battery_percent >= 0 || !connected),
            show_profile: self.flag("oled_show_profile"),
            show_eq: self.flag("oled_show_eq"),
            show_mic_status: self.flag("oled_show_mic_status"),
            show_sonar_mode: self.flag("oled_show_sonar_mode"),
            show_eq_chat: self.flag("oled_show_eq_chat"),
            show_weather_city: self.flag("oled_show_weather_city"),
            mic_status: parsed.get("mic_status").filter(|v| !v.is_null()).map(pyfmt::str).unwrap_or_default(),
            sonar,
            eq_chat_preset: if sonar { self.host.sonar_preset("chat") } else { String::new() },
            show_media,
            now_playing,
            display_order: order.as_list().unwrap_or(&[]).iter().filter_map(|e| Some(e.as_str()?.into())).collect(),
            fonts: FontSizes {
                time: font("time"),
                battery: font("battery"),
                mic: font("mic"),
                profile: font("profile"),
                eq: font("eq"),
                eq_chat: font("eq_chat"),
                media: font("media"),
                spare_battery: font("spare_battery"),
                anc: font("anc"),
                sonar_mode: font("sonar_mode"),
                weather_temp: font("weather_temp"),
            },
            offsets: Offsets::default(),
            show_spare_battery: self.flag("oled_show_spare_battery"),
            spare_battery_percent: percent("charge_slot_battery_charge"),
            show_anc: self.flag("oled_show_anc"),
            anc_mode: if connected { string("noise_cancelling").into() } else { String::new() },
        }
    }

    /// Draws the status screen and sends it. `activity`: the user did
    /// something, which lights a dark panel and restarts the scrolling.
    pub(crate) fn update_display(&self, activity: bool) {
        if self.clock.monotonic() < lock(&self.state).splash_until {
            return;
        }
        let Some(parsed) = self.host.parsed_status() else { return };
        if activity {
            self.light_up();
        }
        let status = self.collect(&parsed);
        let height = |s: &State| s.image.as_ref().map(|(image, _)| image.h);
        let mut changed = Vec::new();
        let old_height = {
            let mut state = lock(&self.state);
            if let Some(old) = &state.shown {
                let lines = [
                    (Line::Profile, old.active_profile != status.active_profile),
                    (Line::Eq, old.eq_label != status.eq_label || old.eq_preset != status.eq_preset),
                    (Line::EqChat, old.eq_chat_preset != status.eq_chat_preset),
                ];
                changed.extend(lines.into_iter().filter(|(_, c)| *c).map(|(l, _)| l));
            }
            state.shown = Some(status);
            height(&state)
        };
        self.restart(if activity { &LINES } else { &changed });
        self.redraw();
        let new_height = height(&lock(&self.state));
        if old_height.is_some() && new_height != old_height {
            self.restart(&[Line::Page]);
        }
        self.send_frame();
    }

    /// Notes that the user is there; true when the panel was dark.
    fn light_up(&self) -> bool {
        let was_off = {
            let mut state = lock(&self.state);
            state.last_activity = self.clock.monotonic();
            state.off_for_away = false;
            std::mem::take(&mut state.screen_off)
        };
        if was_off {
            self.forget_frame();
            self.set_brightness(self.int("oled_brightness"));
        }
        was_off
    }

    /// Draws what is shown with the current offsets.
    fn redraw(&self) {
        let status = {
            let state = lock(&self.state);
            let Some(mut status) = state.shown.clone() else { return };
            let at = |l: Line| state.offsets[l as usize];
            status.offsets = Offsets {
                eq: at(Line::Eq),
                profile: at(Line::Profile),
                eq_chat: at(Line::EqChat),
                media: at(Line::Media),
            };
            status
        };
        let (image, header) = self.renderer.draw(&status);
        lock(&self.state).image = Some((Arc::new(image), header));
    }

    /// Sends the part of the image that is on the screen now.
    pub(crate) fn send_frame(&self) {
        let (image, header, scroll, (dx, dy)) = {
            let state = lock(&self.state);
            if state.off_for_away || self.clock.monotonic() < state.suspended_until {
                return;
            }
            let Some((image, header)) = state.image.clone() else { return };
            (image, header, state.offsets[Line::Page as usize], BURN_IN_POSITIONS[state.burn_in_step])
        };
        let sent = self.show(self.protocol.frame(&self.renderer.crop(&image, scroll + dy, header, dx)));
        let mut state = lock(&self.state);
        match sent {
            Err(HidError::Io(e)) if e.raw_os_error() == Some(libc::EBUSY) => state.busy_frames += 1,
            _ => state.busy_frames = 0,
        }
        if state.busy_frames >= BUSY_FRAMES {
            state.busy_frames = 0;
            state.suspended_until = self.clock.monotonic() + BUSY_SUSPEND;
            drop(state);
            log::warn!(
                "OLED suspended for {BUSY_SUSPEND:.0}s: interface busy — likely another process or container USB passthrough"
            );
        }
    }

    fn refresh_loop(&self) {
        while !self.stopped() {
            let splash = lock(&self.state).splash_until - self.clock.monotonic();
            if splash > 0.0 {
                self.wait(splash + 0.05, None);
            } else if !self.wait(REFRESH_INTERVAL, None) {
                self.tick();
            }
        }
    }

    /// Keeps the panel ours, dark, or the firmware's.
    pub(crate) fn tick(&self) {
        let now = self.clock.monotonic();
        {
            let mut state = lock(&self.state);
            if now - state.burn_in_moved >= BURN_IN_INTERVAL {
                state.burn_in_step = (state.burn_in_step + 1) % BURN_IN_POSITIONS.len();
                state.burn_in_moved = now;
            }
        }
        if self.apply_away() {
            return;
        }
        let timeout = self.int("oled_screen_timeout");
        let custom = self.flag("oled_custom_display");
        let (times_out, handed_back) = {
            let mut state = lock(&self.state);
            if state.screen_off {
                return;
            }
            state.screen_off = timeout > 0 && !custom && now - state.last_activity >= timeout as f64;
            (state.screen_off, state.handed_back)
        };
        if times_out {
            self.go_dark();
        } else if custom {
            self.update_display(false);
            self.keep_brightness();
        } else {
            if self.keepalive || !handed_back {
                self.hand_back();
            }
            if timeout == 0 {
                self.keep_brightness();
            }
        }
    }

    /// Darkens the panel while the user is away; true while it is dark.
    pub(crate) fn apply_away(&self) -> bool {
        if !self.flag("oled_off_when_away") || !self.host.user_away() {
            if lock(&self.state).off_for_away {
                log::info!("OLED: user is back — screen on");
                self.light_up();
                self.restart(&LINES);
            }
            return false;
        }
        {
            let mut state = lock(&self.state);
            if state.screen_off {
                return true;
            }
            if self.clock.monotonic() - state.last_activity < AWAY_DELAY {
                return false;
            }
            state.screen_off = true;
            state.off_for_away = true;
        }
        log::info!("OLED: session locked or idle — screen off");
        self.go_dark();
        true
    }

    /// A reading of the headset changed: a turned wheel lights a dark panel,
    /// in the background.
    pub fn on_status_changed(self: &Arc<Self>, key: &str) {
        if !WHEEL_KEYS.contains(&key) {
            return;
        }
        {
            let mut state = lock(&self.state);
            if state.wheels_seen.insert(key.into()) {
                return;
            }
            state.last_activity = self.clock.monotonic();
            if !state.screen_off || state.waking {
                return;
            }
            state.waking = true;
        }
        self.spawn(|m| {
            m.wake();
            lock(&m.state).waking = false;
        });
    }

    pub(crate) fn wake(&self) {
        if !self.light_up() {
            return;
        }
        log::info!("OLED: wheel turned — screen on");
        if self.flag("oled_custom_display") {
            self.restart(&LINES);
            self.update_display(false);
        } else {
            self.hand_back();
        }
    }

    /// The channel whose equalizer to show: the last one while it plays.
    fn listened_channel(&self) -> String {
        let mut playing = self.host.playing_channels();
        // Someone talking does not change what is being listened to.
        if playing.iter().any(|c| c != "chat") {
            playing.retain(|c| c != "chat");
        }
        let current = lock(&self.state).eq_channel.clone();
        if playing.contains(&current) {
            return current;
        }
        EQ_CHANNEL_PRIORITY
            .into_iter()
            .find(|c| playing.iter().any(|p| p == c))
            .map_or(current, String::from)
    }

    /// Label and preset of the "eq" line.
    fn displayed_eq(&self, channel: &str) -> (String, String) {
        if self.host.hardware_eq_active() {
            return ("EQ".into(), "Custom".into());
        }
        let mut label = channel.to_string();
        if let Some(first) = label.get_mut(..1) {
            first.make_ascii_uppercase();
        }
        (label, self.host.sonar_preset(channel))
    }

    /// How far a line has to go to show its end; 0 when it stays.
    fn overflow(&self, line: Line) -> i32 {
        let (off, image_height, channel, now_playing) = {
            let s = lock(&self.state);
            let height = s.image.as_ref().map_or(0, |(image, _)| image.h);
            (s.screen_off, height, s.eq_channel.clone(), s.now_playing.clone())
        };
        let (show, font) = match line {
            Line::Page => ("oled_custom_display", ""),
            Line::Eq => ("oled_show_eq", "oled_font_eq"),
            Line::Profile => ("oled_show_profile", "oled_font_profile"),
            Line::EqChat => ("oled_show_eq_chat", "oled_font_eq_chat"),
            Line::Media => ("oled_show_media", "oled_font_media"),
        };
        if off || !self.flag(show) || !self.flag("oled_custom_display") || self.int(speed_setting(line)) == 0 {
            return 0;
        }
        let text = match line {
            Line::Page => {
                let over = image_height - self.renderer.height;
                return if over > VERTICAL_DEADZONE { over } else { 0 };
            }
            Line::Eq => {
                let (label, preset) = self.displayed_eq(&channel);
                eq_line(&label, &preset)
            }
            Line::Profile => profile_line(&self.host.active_profile_name()),
            Line::EqChat if self.host.hardware_eq_active() => return 0,
            Line::EqChat => eq_chat_line(&self.host.sonar_preset("chat")),
            Line::Media if now_playing.is_empty() => return 0,
            Line::Media => now_playing,
        };
        line_width(&text, self.int(font).clamp(0, 100) as i32) - (self.renderer.width - 1)
    }

    fn move_to(&self, line: Line, offset: i32) {
        lock(&self.state).offsets[line as usize] = offset;
        if line != Line::Page {
            self.redraw();
        }
        self.send_frame();
    }

    /// Moves a line there pixel by pixel; false when interrupted.
    fn glide(&self, line: Line, from: i32, to: i32) -> bool {
        let mut at = from;
        while at != to {
            at += (to - at).signum();
            self.move_to(line, at);
            if self.wait(step_time(self.int(speed_setting(line))), Some(line)) {
                return false;
            }
        }
        true
    }

    fn scroll_loop(&self, line: Line) {
        // Seconds at the start and at the end.
        let (first, last) = if line == Line::Page { (5.0, 3.0) } else { (2.0, 2.0) };
        while !self.stopped() {
            lock(&self.signals).restart[line as usize] = false;
            lock(&self.state).offsets[line as usize] = 0;
            let end = self.overflow(line);
            if end <= 0 {
                self.wait(IDLE_WAIT, Some(line));
            } else if !self.wait(first, Some(line)) && self.glide(line, 0, end) && !self.wait(last, Some(line)) {
                if line == Line::Page {
                    self.glide(line, end, 0);
                } else {
                    self.move_to(line, 0);
                }
            }
        }
    }
}

fn speed_setting(line: Line) -> &'static str {
    if line == Line::Page { "oled_scroll_speed" } else { "oled_eq_scroll_speed" }
}

/// The local time at `wall`: "15:04", or "3:04 PM".
fn clock_text(wall: f64, full_day: bool) -> String {
    let secs = wall as libc::time_t;
    // SAFETY: localtime_r only writes to `tm`, which is ours; all zeroes is
    // a valid value for it.
    let tm = unsafe {
        let mut tm: libc::tm = std::mem::zeroed();
        libc::localtime_r(&secs, &mut tm);
        tm
    };
    if full_day {
        return format!("{:02}:{:02}", tm.tm_hour, tm.tm_min);
    }
    let hour = if tm.tm_hour % 12 == 0 { 12 } else { tm.tm_hour % 12 };
    format!("{hour}:{:02} {}", tm.tm_min, if tm.tm_hour < 12 { "AM" } else { "PM" })
}
