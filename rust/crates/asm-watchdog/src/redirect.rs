//! Moving the default output when the headset comes and goes.

use crate::{ActionTimeout, Watchdog};
use asm_pw::{
    RedirectSettings, TargetSource, is_headset_sink, resolve_device_name, resolve_redirect_target, sink_candidates,
};
use std::sync::Arc;

/// A headset that only restarts its radio is back sooner (#349).
const OFFLINE_REDIRECT_DELAY_S: f64 = 5.0;
const OFFLINE_REDIRECT_TIMEOUT_S: f64 = 90.0;

/// What `redirect_audio_on_connect_channel` counts.
const REDIRECT_CHANNELS: [&str; 3] = ["Arctis_Media", "Arctis_Game", "Arctis_Chat"];

impl Watchdog {
    pub fn redirect_to_media_sink(&self) {
        if !self.engine.setting("redirect_audio_on_connect").truthy() || !self.engine.is_device_online() {
            return;
        }
        let channel = self.engine.setting("redirect_audio_on_connect_channel").as_i64().unwrap_or(0);
        let channel = usize::try_from(channel).ok().and_then(|i| REDIRECT_CHANNELS.get(i));
        self.pulse.redirect_audio(channel.unwrap_or(&REDIRECT_CHANNELS[0]));
    }

    /// The headset went away: redirects in a while, if it stays away.
    pub fn schedule_offline_redirect(self: &Arc<Self>) {
        let mut st = self.state();
        if st.offline_redirect.is_none() {
            let w = self.clone();
            let fire = Box::new(move || w.offline_redirect_due());
            st.offline_redirect = Some(self.timers.after(OFFLINE_REDIRECT_DELAY_S, fire));
        }
    }

    fn offline_redirect_due(self: Arc<Self>) {
        self.state().offline_redirect = None;
        if self.engine.stopping() {
            return;
        }
        let w = self.clone();
        let redirect = Box::new(move || {
            if !w.engine.is_device_online() {
                let at_start = !std::mem::replace(&mut w.state().settled, true);
                w.redirect_away(at_start);
            }
        });
        if self.engine.run_audio_action(redirect, OFFLINE_REDIRECT_TIMEOUT_S) == Err(ActionTimeout) {
            log::warn!("offline redirect skipped: the audio server did not answer in time");
        }
    }

    /// The headset is on.
    pub fn cancel_offline_redirect(&self) {
        let cancel = {
            let mut st = self.state();
            st.settled = true;
            st.offline_redirect.take()
        };
        if let Some(cancel) = cancel {
            cancel();
        }
    }

    /// PipeWire was restarted: with the headset off, the default output is
    /// anything again.
    pub(crate) fn pipewire_restarted(self: &Arc<Self>) {
        if !self.engine.is_device_online() {
            self.state().settled = false;
            self.schedule_offline_redirect();
        }
    }

    /// Where the sound went when the headset left, if it did.
    pub fn disconnect_redirected_to(&self) -> Option<String> {
        self.state().redirected_to.clone()
    }

    fn setting_text(&self, name: &str) -> String {
        self.engine.setting(name).as_str().unwrap_or_default().to_string()
    }

    /// Where the sound goes without the headset: a node name, or the saved
    /// device while there is no output at all.
    fn disconnect_target(&self) -> Option<String> {
        let settings = RedirectSettings {
            device: self.setting_text("redirect_audio_on_disconnect_device"),
            remembered_node: self.setting_text("redirect_audio_on_disconnect_node"),
            remembered_for: self.setting_text("redirect_audio_on_disconnect_node_for"),
            external_device: self.setting_text("external_output_device"),
        };
        let target = resolve_redirect_target(&settings, &self.pulse.sink_list_wrapper());
        let device = settings.device;
        let Some(target) = target else {
            if !device.is_empty() {
                // Redirecting waits a little for it to show up.
                return Some(device);
            }
            log::warn!(
                "redirect on disconnect is enabled but no device is configured, and no other output is \
                 available — audio stays where it is. Pick a device in Settings."
            );
            return None;
        };
        let sink = target.sink.as_str();
        if device.is_empty() {
            log::info!(
                "redirect on disconnect is enabled with no device configured — falling back to {sink}. \
                 Pick one in Settings to choose."
            );
        } else if target.is_users_choice() {
            self.state().unresolved_device = None;
            if target.source == TargetSource::Device {
                self.engine.remember_disconnect_node(&device, sink);
            }
        } else if self.state().unresolved_device.replace(device.clone()).as_ref() != Some(&device) {
            let what = match target.source {
                TargetSource::Output => "the Output channel's device",
                _ => "best other output",
            };
            log::warn!(
                "redirect on disconnect: the device '{device}' matches no output right now (unplugged, or renamed \
                 since it was picked) — sending the sound to {sink} ({what}) instead. The setting is kept."
            );
        }
        Some(target.sink)
    }

    /// Notes which node the saved device is now, before its nick changes.
    pub fn remember_disconnect_node(&self) {
        let device = self.setting_text("redirect_audio_on_disconnect_device");
        if device.is_empty() {
            return;
        }
        if let Some(node) = resolve_device_name(&device, &sink_candidates(&self.pulse.sink_list_wrapper())) {
            self.engine.remember_disconnect_node(&device, &node);
        }
    }

    fn move_away_to(&self, device: String) {
        self.pulse.redirect_audio(&device);
        self.state().redirected_to = Some(device);
    }

    /// Moves the default output off the headset. Any other output stays: the
    /// user may have picked it.
    pub fn redirect_audio_on_disconnect(&self) {
        self.redirect_away(false);
    }

    /// `at_start`, with the headset off already, the default output is
    /// whatever WirePlumber or an earlier quit left, not the user's pick.
    fn redirect_away(&self, at_start: bool) {
        if !self.engine.setting("redirect_audio_on_disconnect").truthy() {
            return;
        }
        let Some(target) = self.disconnect_target() else { return };
        match self.pulse.get_default_device() {
            Some(s) if !is_headset_sink(&s) => {
                if !at_start {
                    return;
                }
                log::info!(
                    "headset already off at start: moving the default from {} to the disconnect device {target}",
                    s.name
                );
            }
            _ => {}
        }
        self.move_away_to(target);
    }

    /// The user picked another device: moves the sound there if the headset
    /// is away.
    pub fn follow_disconnect_target(&self) {
        let on = self.engine.setting("redirect_audio_on_disconnect").as_bool() == Some(true);
        if !on || self.engine.device_generic() || self.engine.is_device_online() {
            return;
        }
        let previous = self.disconnect_redirected_to();
        let current = self.pulse.get_default_device();
        let still_there = match (&previous, &current) {
            (Some(p), Some(c)) => *p == c.name || p == c.prop("node.nick"),
            _ => false,
        };
        if !still_there {
            return self.redirect_audio_on_disconnect();
        }
        if let Some(target) = self.disconnect_target().filter(|t| Some(t) != previous.as_ref()) {
            log::info!("Disconnect device changed while the headset is away — moving the sound to {target}");
            self.move_away_to(target);
        }
    }

    /// Puts the default output where it belongs for the headset's power
    /// state (#128).
    pub fn reconcile_audio_routing_for_power_state(&self) {
        if !self.engine.have_device() {
            return;
        }
        if self.engine.is_device_online() {
            self.redirect_to_media_sink();
        } else {
            self.redirect_audio_on_disconnect();
        }
    }

    /// The headset was switched on: undoes an idle cut at once (#445).
    pub fn wake_from_idle_cut(&self) {
        let now = self.clock.monotonic();
        let woke = self.state().idle.as_mut().is_some_and(|t| t.wake(now));
        if !woke || self.idle_off_minutes() == 0 {
            return;
        }
        match self.relink_output(None) {
            Ok(()) => log::info!(
                "idle_detect: RESTORE — headset came back on, relinked the physical output (#180, #445)"
            ),
            Err(e) => log::warn!("idle_detect: restore on power-on failed: {e}"),
        }
    }
}
