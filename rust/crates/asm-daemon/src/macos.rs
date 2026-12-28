//! The audio side on macOS. There are no channels to build: the headset is
//! one output and one input of the Mac. What is left is having the Mac use
//! them, and the soft EQ in front of them.

use crate::{Audio, Daemon};
use asm_base::{Dict, Value, dict};
use asm_core::task::spawn;
use asm_core::{Core, Desktop, note_eq_wheel, output_levels, switched_mic};
use asm_device::Engine;
use asm_devstate::State as DeviceState;
use asm_general::Settings;
use asm_macos::coreaudio::{AudioSystem, Side};
use asm_macos::routing::{self, Balanced};
use asm_macos::softeq::{SoftEq, Surroundings};
use asm_oled::GeoResult;
use asm_profile::Profile;
use std::collections::HashSet;
use std::io;
use std::sync::{Arc, Mutex, MutexGuard, PoisonError, Weak};
use std::time::Duration;

/// How long the headset may be off before the sound leaves it.
const OFFLINE_DELAY: Duration = if cfg!(test) { Duration::from_millis(60) } else { Duration::from_secs(5) };

fn lock<T>(m: &Mutex<T>) -> MutexGuard<'_, T> {
    m.lock().unwrap_or_else(PoisonError::into_inner)
}

/// What the display asks for. macOS tells nobody what plays.
pub struct MacDesktop;

impl Desktop for MacDesktop {
    fn now_playing(&self) -> String {
        String::new()
    }
    fn user_away(&self) -> bool {
        asm_macos::presence::user_away()
    }
}

/// What the soft EQ asks.
pub struct Around {
    pub general: Arc<Settings>,
    pub device: &'static DeviceState,
}

impl Surroundings for Around {
    fn hrir_id(&self) -> String {
        self.general.get_str("hrir_id")
    }
    fn spatial_engine(&self) -> String {
        self.device.spatial_engine()
    }
    fn generic(&self, side: Side) -> String {
        match side {
            Side::Output => self.device.physical_out_game(),
            Side::Input => self.device.physical_in(),
        }
    }
    fn mic_override(&self) -> String {
        let other = self.general.get_str("micro_alt_source");
        let on = self.general.get_int("micro_autoswitch") != 0;
        if on && self.general.get_str("micro_input_source") == other { other } else { String::new() }
    }
    fn balance(&self) -> [f64; 2] {
        output_levels(&self.general)
    }
}

#[derive(Default)]
struct State {
    engine: Option<Arc<Engine>>,
    /// The output and input of generic mode, while that is on.
    generic: Option<[String; 2]>,
    /// Where the sound went when the headset left.
    left_to: String,
    /// Counts the times the headset came on or off.
    power: u64,
}

/// The devices whose balance was set.
#[derive(Default)]
struct Balance {
    touched: HashSet<String>,
    unsupported: bool,
}

pub struct MacSound {
    this: Weak<MacSound>,
    /// Of this only the display, the profiles and the health report are used.
    core: Arc<Core>,
    ca: Arc<dyn AudioSystem>,
    eq: Arc<SoftEq>,
    state: Mutex<State>,
    balance: Mutex<Balance>,
}

impl MacSound {
    pub fn new(core: Arc<Core>, ca: Arc<dyn AudioSystem>, eq: Arc<SoftEq>) -> Arc<MacSound> {
        Arc::new_cyclic(|this| MacSound {
            this: this.clone(),
            core,
            ca,
            eq,
            state: Mutex::default(),
            balance: Mutex::default(),
        })
    }

    fn general(&self) -> &Settings {
        &self.core.parts.general
    }

    /// Whether there is a headset that is on; None without one. The device
    /// of generic mode always is.
    fn online(&self) -> Option<bool> {
        let st = lock(&self.state);
        st.generic.is_some().then_some(true).or_else(|| st.engine.as_ref().map(|e| e.online()))
    }

    fn moved(&self, result: io::Result<Option<String>>) -> Option<String> {
        result.unwrap_or_else(|e| {
            log::warn!("could not move the Mac's sound: {e}");
            None
        })
    }

    /// Makes the headset the Mac's output, if the settings want that.
    fn take_output(&self) {
        if self.online() != Some(true) || !self.general().get_bool("redirect_audio_on_connect") {
            return;
        }
        let chosen = self.eq.config().output_device;
        let wanted = if chosen.is_empty() { self.core.parts.device.physical_out_game() } else { chosen };
        let loopback = self.eq.output_loopback().unwrap_or_default();
        self.moved(routing::take_output(&*self.ca, &loopback, &wanted));
    }

    /// Moves the Mac's output off the headset, if the settings want that.
    fn leave_output(&self) {
        if !self.general().get_bool("redirect_audio_on_disconnect") {
            return;
        }
        let wanted = self.general().get_str("redirect_audio_on_disconnect_device");
        let generic = self.core.parts.device.physical_out_game();
        let before = lock(&self.state).left_to.clone();
        if let Some(to) = self.moved(routing::leave_output(&*self.ca, &wanted, &generic, &before)) {
            lock(&self.state).left_to = to;
        }
    }

    /// The headset came on or went off.
    fn power_changed(&self, online: bool) {
        let power = {
            let mut st = lock(&self.state);
            st.power += 1;
            st.power
        };
        let Some(this) = self.this.upgrade() else { return };
        if online {
            return spawn("sound to the headset", move || {
                this.eq.tick();
                this.take_output();
            });
        }
        spawn("sound off the headset", move || {
            // A headset that only loses touch for a moment keeps it.
            std::thread::sleep(OFFLINE_DELAY);
            if lock(&this.state).power == power && this.online() == Some(false) {
                this.leave_output();
            }
        });
    }

    fn mic_switched(&self) {
        if self.eq.config().mic_enabled {
            // Apps go on recording its loopback.
            return self.eq.tick();
        }
        let around = [self.general().get_str("micro_input_source"), self.core.parts.device.physical_in()];
        let wanted = around.into_iter().find(|w| !w.is_empty() && w != asm_pw::MICRO_SOURCE_AUTO);
        self.moved(routing::take_input(&*self.ca, &wanted.unwrap_or_default()));
    }

    /// Puts the left and right levels in effect: in the soft EQ while it
    /// plays, else as the balance of the headset.
    pub fn apply_balance(&self) {
        let playing = self.eq.output_loopback().is_some();
        let value = if playing { 0.5 } else { routing::balance_value(output_levels(self.general())) };
        let mut balance = lock(&self.balance);
        let device = self.core.parts.device.physical_out_game();
        match routing::set_balance(&*self.ca, value, &device, &mut balance.touched) {
            Ok(Balanced::Unsupported(name)) => {
                if !std::mem::replace(&mut balance.unsupported, true) {
                    log::info!("{name} has no balance: the left and right volume apply while the soft EQ plays");
                }
            }
            Ok(_) => balance.unsupported = false,
            Err(e) => log::debug!("balance: {e}"),
        }
    }

    /// The devices generic mode is to use now.
    fn generic_devices(&self) -> Option<[String; 2]> {
        let general = self.general();
        if !general.get_bool("generic_device_mode") {
            return None;
        }
        let find = |side, name| routing::resolve(&*self.ca, side, &general.get_str(name)).map(|d| d.uid);
        let output = find(Side::Output, "generic_output_device")?;
        Some([output, find(Side::Input, "generic_input_device").unwrap_or_default()])
    }

    /// Follows changed settings about where the sound goes without a headset.
    fn follow_disconnect_target(&self) {
        if self.online() != Some(true) {
            self.leave_output();
        }
    }

    pub fn shut_down(&self) {
        self.eq.stop();
    }
}

impl Audio for MacSound {
    /// False until macOS shows the headset as an output.
    fn configure(&self, e: &Arc<Engine>) -> bool {
        let p = &e.profile;
        self.core.parts.device.set_current_device("", "", "", &p.spatial_engine, &p.name, &p.channel_label);
        {
            let mut st = lock(&self.state);
            (st.engine, st.generic) = (Some(e.clone()), None);
        }
        let outputs = routing::choices(&*self.ca, Side::Output);
        routing::pick(&outputs, Side::Output, &self.eq.config().output_device).is_some()
    }

    fn finish(&self, e: &Arc<Engine>) {
        self.core.stop_screen();
        self.core.start_screen(e);
        self.eq.tick();
        self.take_output();
    }

    fn stop_screen(&self) {
        self.core.stop_screen();
    }

    fn teardown(&self) {
        self.core.stop_screen();
        self.leave_output();
        self.core.parts.device.clear();
        let mut st = lock(&self.state);
        (st.engine, st.generic) = (None, None);
    }

    /// Generic mode: any output takes the headset's place.
    fn no_device(&self) {
        let now = self.generic_devices();
        let before = lock(&self.state).generic.clone();
        if now == before {
            return;
        }
        if before.is_some() {
            log::info!("Generic mode: its output is gone or not wanted any more");
            self.teardown();
        }
        let Some([output, input]) = now else { return };
        self.core.parts.device.set_current_device(&output, &output, &input, "hesuvi", "Generic device", "");
        lock(&self.state).generic = Some([output, input]);
        self.eq.tick();
        self.take_output();
    }

    fn awaits_output(&self) -> bool {
        false
    }

    fn on_status_key(&self, e: &Engine, key: &str, value: &Value) {
        if e.profile.online.as_ref().is_some_and(|o| o.variable == key) {
            self.power_changed(e.online());
        }
        note_eq_wheel(e, key, value);
        if switched_mic(self.general(), e, key)
            && let Some(this) = self.this.upgrade()
        {
            spawn("microphone switch", move || this.mic_switched());
        }
        self.core.screen_status_changed(key);
    }

    fn reconcile_routing(&self) {
        self.eq.tick();
        match self.online() {
            Some(true) => self.take_output(),
            Some(false) => self.leave_output(),
            None => {}
        }
    }
}

/// Tells the daemon when the Mac sleeps.
pub struct Sleep(pub Arc<Daemon>);

impl asm_macos::power::Sleeper for Sleep {
    fn sleep(&self) {
        self.0.prepare_for_sleep();
    }
    fn wake(&self) {
        self.0.resume_from_sleep();
    }
}

/// What the D-Bus interface reaches.
pub struct MacInterface {
    pub sound: Arc<MacSound>,
    pub daemon: Arc<Daemon>,
    pub load_profiles: fn() -> Vec<Arc<Profile>>,
}

impl asm_dbussvc::Daemon for MacInterface {
    fn general(&self) -> &Settings {
        self.sound.general()
    }
    fn engine(&self) -> Option<Arc<Engine>> {
        self.daemon.engine()
    }
    fn connected(&self) -> Vec<Dict> {
        self.sound.core.connected()
    }
    fn status_json(&self) -> String {
        self.daemon.status_json()
    }
    fn physical_nodes(&self) -> Option<[String; 3]> {
        self.sound.online()?;
        let device = &self.sound.core.parts.device;
        let name = |side, wanted: String| {
            let devices = routing::choices(&*self.sound.ca, side);
            routing::pick(&devices, side, &wanted).map(|d| d.name.clone()).unwrap_or_default()
        };
        let output = name(Side::Output, device.physical_out_game());
        (!output.is_empty()).then(|| [output.clone(), output, name(Side::Input, device.physical_in())])
    }
    fn show_splash(&self) -> bool {
        self.sound.core.show_splash()
    }
    fn list_options(&self, list: &str) -> Vec<Dict> {
        let side = if list == "pulse_audio_sources" { Side::Input } else { Side::Output };
        let devices = routing::choices(&*self.sound.ca, side);
        devices.into_iter().map(|d| dict! {"id" => d.uid, "description" => &d.name, "name" => &d.name}).collect()
    }
    fn geocode(&self, city: &str) -> Option<GeoResult> {
        self.sound.core.parts.weather.geocode(city)
    }

    fn setting_changed(&self, name: &str, value: &Value) {
        if name.starts_with("oled_") || name.starts_with("weather_") {
            return self.sound.core.screen_setting_changed(name);
        }
        match name {
            "redirect_audio_on_disconnect" | "redirect_audio_on_disconnect_device" => {
                self.sound.follow_disconnect_target();
            }
            "redirect_audio_on_connect" => self.sound.take_output(),
            "output_balance_enabled" | "output_volume_left" | "output_volume_right" => {
                self.sound.eq.tick();
                self.sound.apply_balance();
            }
            "hrir_id" => self.sound.eq.reload(),
            "micro_autoswitch" | "micro_alt_source" => self.sound.eq.tick(),
            "preferred_device" => {
                log::info!("{name} set to {} — attaching the headset again", value.dumps());
                self.daemon.reattach();
            }
            _ => {}
        }
    }

    fn reload_configs(&self) {
        self.sound.core.set_profiles((self.load_profiles)());
    }
    fn apply_spatial_audio(&self) {
        self.sound.eq.reload();
    }
    fn regenerate_hesuvi(&self) -> bool {
        self.sound.eq.reload();
        true
    }
    fn soft_eq(&self, reload: bool) -> Dict {
        if reload {
            self.sound.eq.reload();
            self.sound.apply_balance();
        }
        let mut status = dict! {"available" => true};
        status.extend(self.sound.eq.status());
        status
    }
    fn runtime(&self) -> Option<Dict> {
        Some(asm_macos::service::runtime_info())
    }

    // Only on Linux are there channels.
    fn restore_automatic_output(&self, _: &str) {}
    fn apply_channel_outputs(&self) {}
    fn recreate_loopbacks(&self) {}
    fn recreate_game_media(&self) {}
    fn recreate_single(&self, _: &str) {}
    fn reset_filter_chain_safe_mode(&self) {}
    fn chat_mix_json(&self) -> String {
        "{}".into()
    }

    fn watch_summary(&self) -> String {
        asm_watch::summary_json()
    }
    fn health_seen(&self) {
        self.sound.core.health_seen();
    }
    fn health_json(&self) -> String {
        self.sound.core.health_json(self.engine().as_deref())
    }
    fn repair_audio(&self) -> String {
        self.sound.eq.reload();
        Value::from(dict! {"ok" => true, "steps" => Vec::<Value>::new(), "error" => Value::Null}).dumps()
    }
}

#[cfg(test)]
mod tests;
