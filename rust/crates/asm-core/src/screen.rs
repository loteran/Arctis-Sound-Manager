//! The daemon's side of the base station's display.

use crate::{Core, lock, timed_out};
use asm_base::{Dict, RealClock, Value};
use asm_device::Engine;
use asm_hidraw::HidError;
use asm_oled::{Config, Host, Manager, for_profile};
use std::sync::{Arc, Mutex, Weak};
use std::time::{Duration, Instant};

/// A write the panel does not acknowledge holds the headset's control
/// channel until the kernel gives up (5 s). One that never acknowledges (the
/// wired GameDAC, #197) would keep every other command waiting, so it is
/// left alone after a few.
const SLOW_WRITE: Duration = Duration::from_secs(1);
const SLOW_STREAK: u32 = 2;

type Send = Box<dyn Fn(i64, bool, &[u8]) -> Result<(), HidError> + std::marker::Send + Sync>;

pub(crate) struct Screen {
    core: Weak<Core>,
    engine: Arc<Engine>,
    send: Send,
    slow: Mutex<u32>,
}

impl Screen {
    fn new(core: Weak<Core>, engine: Arc<Engine>, send: Send) -> Screen {
        Screen { core, engine, send, slow: Mutex::new(0) }
    }

    fn note(&self, result: &Result<(), HidError>, took: Duration) {
        let mut slow = lock(&self.slow);
        if *slow >= SLOW_STREAK {
            return;
        }
        *slow = if took >= SLOW_WRITE && result.as_ref().is_err_and(timed_out) { *slow + 1 } else { 0 };
        if *slow == SLOW_STREAK {
            log::warn!(
                "OLED: the screen does not acknowledge what it is sent, which blocks the headset's other \
                 commands — leaving the screen alone until the headset is reconnected"
            );
        }
    }

    fn muted(&self) -> bool {
        *lock(&self.slow) >= SLOW_STREAK
    }

    fn config_file(&self, name: &str) -> Option<String> {
        let text = std::fs::read_to_string(self.core.upgrade()?.parts.config_dir.join(name)).ok()?;
        Some(text.trim().to_string())
    }
}

impl Host for Screen {
    fn send_report(&self, interface: i64, feature: bool, data: &[u8]) -> Result<(), HidError> {
        if self.muted() {
            return Err(HidError::Gone);
        }
        let start = Instant::now();
        let result = (self.send)(interface, feature, data);
        self.note(&result, start.elapsed());
        result
    }
    fn setting(&self, name: &str) -> Value {
        self.core.upgrade().map(|c| c.parts.general.get(name)).unwrap_or_default()
    }
    fn parsed_status(&self) -> Option<Dict> {
        Some(self.engine.status()).filter(|s| !s.is_empty())
    }
    fn active_profile_name(&self) -> String {
        let headset = || Some(self.engine.profile.name.clone());
        let name = self.config_file(".active_profile").filter(|n| !n.is_empty()).or_else(headset);
        name.filter(|n| !n.is_empty()).unwrap_or_else(|| "Unknown".into())
    }
    fn playing_channels(&self) -> Vec<String> {
        let playing = self.core.upgrade().and_then(|c| c.parts.tools.playing_channels());
        playing.unwrap_or_default().into_iter().map(str::to_string).collect()
    }
    fn hardware_eq_active(&self) -> bool {
        self.engine.profile.has_hardware_eq() && self.core.upgrade().is_some_and(|c| !c.eq_mode_is_sonar())
    }
    fn sonar_preset(&self, channel: &str) -> String {
        self.config_file(&format!(".sonar_preset_{channel}")).unwrap_or_else(|| "Flat".into())
    }
    fn now_playing(&self) -> String {
        self.core.upgrade().map(|c| c.parts.desktop.now_playing()).unwrap_or_default()
    }
    fn user_away(&self) -> bool {
        self.core.upgrade().is_some_and(|c| c.parts.desktop.user_away())
    }
}

impl Core {
    fn screen(&self) -> Option<Arc<Manager>> {
        lock(&self.state).screen.clone()
    }

    /// Starts the display of a headset that has one.
    pub(crate) fn start_screen(self: &Arc<Self>, engine: &Arc<Engine>) {
        let config = match for_profile(&engine.profile) {
            Ok(None) => return,
            Ok(Some(config)) => config,
            Err(e) => return log::error!("OLED display disabled, initialisation failed: {e}"),
        };
        let device = engine.clone();
        let send = Box::new(move |interface, feature, data: &[u8]| device.send_report(interface, feature, data));
        self.run_screen(engine, &config, send);
    }

    fn run_screen(self: &Arc<Self>, engine: &Arc<Engine>, config: &Config, send: Send) {
        let host = Screen::new(Arc::downgrade(self), engine.clone(), send);
        match Manager::new(Box::new(host), config, self.parts.weather.clone(), Arc::new(RealClock)) {
            Ok(m) => {
                lock(&self.state).screen = Some(m.clone());
                m.start();
            }
            Err(e) => log::error!("OLED display disabled, initialisation failed: {e}"),
        }
    }

    /// Gives the display back to the firmware; only works while the headset
    /// is still open.
    pub fn stop_screen(&self) {
        let screen = lock(&self.state).screen.take();
        if let Some(s) = screen {
            s.stop();
        }
    }

    pub(crate) fn screen_status_changed(&self, key: &str) {
        if let Some(s) = self.screen() {
            s.on_status_changed(key);
        }
    }

    /// Puts an oled_* or weather_* setting on the display at once (#172).
    pub fn screen_setting_changed(&self, name: &str) {
        let Some(s) = self.screen() else { return };
        match name {
            "oled_brightness" => s.set_brightness(self.parts.general.get_int(name)),
            "oled_custom_display" => s.set_custom_display(self.parts.general.get_bool(name)),
            _ => {
                if name.starts_with("weather_") {
                    s.invalidate_weather_cache();
                }
                s.refresh();
            }
        }
    }

    /// Draws the splash; false without a display.
    pub fn show_splash(&self) -> bool {
        let screen = self.screen();
        if let Some(s) = &screen {
            s.show_splash();
        }
        screen.is_some()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::tests::{Rig, engine, profile};
    use asm_oled::{CMD_BRIGHTNESS, CMD_RETURN_UI, CMD_SCREEN};
    use std::io;

    fn etimedout() -> Result<(), HidError> {
        Err(HidError::Io(io::Error::from_raw_os_error(libc::ETIMEDOUT)))
    }

    #[test]
    fn a_panel_that_never_acknowledges_is_left_alone() {
        let rig = Rig::new();
        let e = engine(&rig, profile("arctis_nova_pro_wired"), None);
        let s = Screen::new(Arc::downgrade(&rig.core), e, Box::new(|_, _, _| Ok(())));
        let (slow, quick) = (Duration::from_secs(5), Duration::from_millis(20));
        for (result, took) in
            [(etimedout(), slow), (Ok(()), quick), (etimedout(), slow), (etimedout(), quick), (etimedout(), slow)]
        {
            s.note(&result, took);
        }
        assert!(s.send_report(4, false, &[]).is_ok(), "muted without a streak");
        s.note(&etimedout(), slow);
        s.note(&etimedout(), slow);
        assert!(matches!(s.send_report(4, false, &[]), Err(HidError::Gone)));
    }

    /// From the bundled profile to the reports on the wire: brightness and
    /// splash at the start, the display handed back once at the end.
    #[test]
    fn reports_reach_the_device() {
        let rig = Rig::new();
        assert!(!rig.core.show_splash(), "no display yet");
        let e = engine(&rig, profile("arctis_nova_pro_wired"), None);
        let config = for_profile(&e.profile).unwrap().unwrap();
        type Sent = Vec<(i64, bool, Vec<u8>)>;
        let sent: Arc<Mutex<Sent>> = Arc::default();
        let log = sent.clone();
        let send = Box::new(move |interface, feature, data: &[u8]| {
            lock(&log).push((interface, feature, data.to_vec()));
            Ok(())
        });
        rig.core.run_screen(&e, &config, send);
        let give_up = Instant::now() + Duration::from_secs(5);
        while !lock(&sent).iter().any(|r| r.1) && Instant::now() < give_up {
            std::thread::sleep(Duration::from_millis(5));
        }
        assert!(rig.core.show_splash());
        rig.core.stop_screen();
        let n = lock(&sent).len();
        rig.core.stop_screen();
        let sent = lock(&sent);
        assert_eq!(sent.len(), n, "handed back twice");
        assert!(sent.iter().all(|r| r.0 == 4));
        let feature = sent.iter().find(|r| r.1).unwrap();
        assert_eq!(feature.2[..2], [0x06, CMD_SCREEN]);
        let outputs: Vec<u8> = sent.iter().filter(|r| !r.1).map(|r| r.2[1]).collect();
        assert_eq!((outputs[0], *outputs.last().unwrap()), (CMD_BRIGHTNESS, CMD_RETURN_UI));
    }
}
