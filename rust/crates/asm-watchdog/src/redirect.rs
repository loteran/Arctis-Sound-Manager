//! Moving the default output when the headset comes and goes.

use crate::{ActionTimeout, Watchdog};
use asm_pw::{STEELSERIES_VENDOR, Sink};
use std::sync::Arc;

/// A headset that only restarts its radio is back sooner (#349).
const OFFLINE_REDIRECT_DELAY_S: f64 = 5.0;
const OFFLINE_REDIRECT_TIMEOUT_S: f64 = 90.0;

/// What `redirect_audio_on_connect_channel` counts.
const REDIRECT_CHANNELS: [&str; 3] = ["Arctis_Media", "Arctis_Game", "Arctis_Chat"];

/// Sinks that play on the headset (exact names, #269).
const HEADSET_SINKS: [&str; 10] = [
    "Arctis_Game", "Arctis_Chat", "Arctis_Media", "Arctis_Aux",
    "effect_input.sonar-game-eq", "effect_input.sonar-chat-eq", "effect_input.sonar-media-eq",
    "effect_input.sonar-output-eq",
    "effect_input.virtual-surround-7.1-hesuvi", "effect_input.virtual-surround-7.1-hesuvi-media",
];

/// The headset itself, or a sink that plays on it.
fn is_headset(s: &Sink) -> bool {
    HEADSET_SINKS.contains(&s.name.as_str())
        || s.name.starts_with("alsa_output") && s.vendor_id() == Some(STEELSERIES_VENDOR)
}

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
                w.redirect_audio_on_disconnect();
            }
        });
        if self.engine.run_audio_action(redirect, OFFLINE_REDIRECT_TIMEOUT_S) == Err(ActionTimeout) {
            log::warn!("offline redirect skipped: the audio server did not answer in time");
        }
    }

    pub fn cancel_offline_redirect(&self) {
        let cancel = self.state().offline_redirect.take();
        if let Some(cancel) = cancel {
            cancel();
        }
    }

    /// Where the sound went when the headset left, if it did.
    pub fn disconnect_redirected_to(&self) -> Option<String> {
        self.state().redirected_to.clone()
    }

    /// The device the user picked for when the headset is away.
    fn disconnect_device(&self) -> Option<String> {
        let v = self.engine.setting("redirect_audio_on_disconnect_device");
        v.as_str().filter(|s| !s.is_empty()).map(str::to_string)
    }

    fn move_away_to(&self, device: String) {
        self.pulse.redirect_audio(&device);
        self.state().redirected_to = Some(device);
    }

    /// Moves the default output off the headset.
    pub fn redirect_audio_on_disconnect(&self) {
        if !self.engine.setting("redirect_audio_on_disconnect").truthy() {
            return;
        }
        let device = self.disconnect_device().or_else(|| {
            let device = self.fallback_disconnect_sink();
            match &device {
                Some(d) => log::info!(
                    "redirect on disconnect is enabled with no device configured — falling back to {d}. \
                     Pick one in Settings to choose."
                ),
                None => log::warn!(
                    "redirect on disconnect is enabled but no device is configured, and no other output is \
                     available — audio stays where it is. Pick a device in Settings."
                ),
            }
            device
        });
        let Some(device) = device else { return };
        if self.pulse.get_default_device().is_none_or(|s| is_headset(&s)) {
            self.move_away_to(device);
        }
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
        let target = self.disconnect_device().or_else(|| self.fallback_disconnect_sink());
        if let Some(target) = target.filter(|t| Some(t) != previous.as_ref()) {
            log::info!("Disconnect device changed while the headset is away — moving the sound to {target}");
            self.move_away_to(target);
        }
    }

    /// The best output that is not the headset's, as the sound server ranks
    /// them.
    pub fn fallback_disconnect_sink(&self) -> Option<String> {
        let sinks = self.pulse.sink_list_wrapper();
        let priority = |s: &Sink| asm_base::pyfmt::int(s.prop("device.priority")).unwrap_or(0);
        sinks
            .iter()
            .filter(|s| !s.name.is_empty() && !is_headset(s))
            .max_by_key(|s| (priority(s), &s.name))
            .map(|s| s.name.clone())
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
