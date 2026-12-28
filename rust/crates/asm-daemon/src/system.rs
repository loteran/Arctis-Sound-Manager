//! The real audio side, headsets and D-Bus interface.

use crate::{Audio, Daemon, Headsets};
use asm_base::{Dict, Value, dict};
use asm_core::Core;
use asm_device::{AttachError, Engine};
use asm_general::Settings;
use asm_hidraw::Holder;
use asm_oled::GeoResult;
use asm_profile::Profile;
use asm_pw::PickerOption;
use asm_watchdog::Watchdog;
use std::io;
use std::sync::Arc;

pub struct Sound {
    pub core: Arc<Core>,
    pub watchdog: Arc<Watchdog>,
}

impl Audio for Sound {
    fn configure(&self, e: &Arc<Engine>) -> bool {
        self.core.configure(e)
    }
    fn finish(&self, e: &Arc<Engine>) {
        self.core.finish(e);
    }
    fn stop_screen(&self) {
        self.core.stop_screen();
    }
    fn teardown(&self) {
        self.core.teardown();
    }
    fn no_device(&self) {
        self.core.no_device();
    }
    fn awaits_output(&self) -> bool {
        self.core.awaits_output()
    }
    fn on_status_key(&self, e: &Engine, key: &str, value: &Value) {
        self.core.on_status_key(e, key, value);
    }
    fn reconcile_routing(&self) {
        self.watchdog.reconcile_audio_routing_for_power_state();
    }
}

/// The USB headsets the core has a profile for.
pub struct Headphones(pub Arc<Core>);

impl Headsets for Headphones {
    fn attach(&self, preferred: &str) -> Result<Arc<Engine>, AttachError> {
        asm_device::attach(&self.0.profiles(), preferred)
    }
    fn holders(&self, usb_path: &str) -> Vec<Holder> {
        asm_hidraw::usb_holders(usb_path)
    }
    fn reset(&self, usb_path: &str) -> io::Result<()> {
        asm_hidraw::reset_usb(usb_path)
    }
}

/// What the D-Bus interface reaches.
pub struct Interface {
    pub core: Arc<Core>,
    pub watchdog: Arc<Watchdog>,
    pub daemon: Arc<Daemon>,
    pub load_profiles: fn() -> Vec<Arc<Profile>>,
}

impl asm_dbussvc::Daemon for Interface {
    fn general(&self) -> &Settings {
        &self.core.parts.general
    }
    fn engine(&self) -> Option<Arc<Engine>> {
        self.daemon.engine()
    }
    fn connected(&self) -> Vec<Dict> {
        self.core.connected()
    }
    fn status_json(&self) -> String {
        self.daemon.status_json()
    }
    fn physical_nodes(&self) -> Option<[String; 3]> {
        let d = &self.core.parts.device;
        let nodes = [d.physical_out_game(), d.physical_out_chat(), d.physical_in()];
        (!nodes[0].is_empty()).then_some(nodes)
    }
    fn show_splash(&self) -> bool {
        self.core.show_splash()
    }

    fn list_options(&self, list: &str) -> Vec<Dict> {
        let tools = &self.core.parts.tools;
        let options = if list == "pulse_audio_sources" {
            let translator = asm_i18n::translator();
            let tr = |key: &str| translator.t("settings_values", key).to_string();
            let generic = self.core.generic_microphone();
            let auto = asm_pw::micro_auto_label(tr, generic.as_deref(), self.engine().is_some());
            tools.get_pulse_audio_sources_options(&auto, &tr("micro_source_manual"))
        } else {
            asm_pw::build_sink_options(&tools.sink_list_wrapper(), list)
        };
        options.into_iter().map(|PickerOption { id, name }| dict! {"id" => id, "name" => name}).collect()
    }

    fn geocode(&self, city: &str) -> Option<GeoResult> {
        self.core.parts.weather.geocode(city)
    }

    fn setting_changed(&self, name: &str, value: &Value) {
        if name.starts_with("oled_") || name.starts_with("weather_") {
            return self.core.screen_setting_changed(name);
        }
        let v = || value.dumps();
        match name {
            "pipewire_quantum" => {
                self.core.parts.tools.apply_force_quantum(value.as_i64().unwrap_or(0));
            }
            "redirect_audio_on_disconnect" | "redirect_audio_on_disconnect_device" => {
                self.watchdog.remember_disconnect_node();
                self.watchdog.follow_disconnect_target();
            }
            "output_balance_enabled" | "output_volume_left" | "output_volume_right" => self.core.apply_balance(),
            "aux_enabled" => {
                log::info!("aux_enabled set to {} — reconfiguring virtual sinks", v());
                self.core.reconfigure_channels(self.engine().as_ref());
            }
            "streamer_mode" => {
                log::info!("streamer_mode set to {} — applying", v());
                self.core.apply_streamer_mode();
            }
            "preferred_device" => {
                log::info!("{name} set to {} — attaching the headset again", v());
                self.daemon.reattach();
            }
            _ => {}
        }
    }

    fn restore_automatic_output(&self, device: &str) {
        self.core.parts.sonar.restore_automatic_output(device);
    }

    fn reload_configs(&self) {
        self.core.set_profiles((self.load_profiles)());
        match self.engine() {
            Some(e) => drop(self.core.configure(&e)),
            None => self.core.no_device(),
        }
    }
    fn apply_channel_outputs(&self) {
        self.core.apply_channel_outputs();
    }
    fn recreate_loopbacks(&self) {
        self.core.recreate_loopbacks();
    }
    fn recreate_game_media(&self) {
        self.core.recreate_game_media();
    }
    fn recreate_single(&self, channel: &str) {
        self.core.recreate_single(channel);
    }
    fn reset_filter_chain_safe_mode(&self) {
        self.core.parts.sonar.reset_filter_chain_safe_mode();
    }
    fn apply_spatial_audio(&self) {
        self.core.apply_spatial_audio();
    }
    fn regenerate_hesuvi(&self) -> bool {
        self.core.regenerate_hesuvi()
    }
    fn watch_summary(&self) -> String {
        asm_watch::summary_json()
    }
    fn chat_mix_json(&self) -> String {
        let parts = &self.core.parts;
        let mix = parts.tools.pulse_sink_inputs().map(|inputs| {
            asm_pw::summarize_mix(&asm_pw::mix_stream_levels(&inputs, parts.tools.ducking()), &parts.general.chatmix_channels())
        });
        // Without a sound server there is nothing to report.
        Value::from(mix.unwrap_or_default()).dumps()
    }
    fn health_seen(&self) {
        self.core.health_seen();
    }
    fn health_json(&self) -> String {
        self.core.health_json(self.engine().as_deref())
    }
    fn repair_audio(&self) -> String {
        self.core.parts.health.repair_now()
    }
}
