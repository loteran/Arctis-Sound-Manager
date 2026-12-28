//! Deciding when the OSD shows: when the mix, or the DAC's wheel, moved from
//! where it was last seen.

use super::style::{Levels, Mix, Palette, Style};
use crate::i18n::I18n;
use crate::settings::{flag, read_general};
use asm_base::Value;
use std::sync::{Arc, Mutex, MutexGuard};

/// The wheel's level in a GetStatus payload, when the device reports one.
pub fn dac_wheel_level(status: &Value) -> Option<i64> {
    let wheel = status.get("gamedac").get("station_volume");
    if wheel.get("type").as_str() != Some("percentage") {
        return None;
    }
    wheel.get("value").as_i64()
}

type Show = Box<dyn Fn(Style, i64) + Send + Sync>;

pub struct Watcher {
    i18n: Arc<I18n>,
    palette: Box<dyn Fn() -> Palette + Send + Sync>,
    show: Show,
    /// Called when the levels changed.
    moved: Box<dyn Fn() + Send + Sync>,
    state: Mutex<State>,
}

#[derive(Default)]
struct State {
    position: Option<i64>,
    levels: Option<Levels>,
    wheel: Option<i64>,
    chatmix_enabled: bool,
    wheel_enabled: bool,
    /// The channels ChatMix moves against Chat.
    channels: Vec<String>,
}

impl Watcher {
    pub fn new(
        i18n: Arc<I18n>, settings: &Value, palette: impl Fn() -> Palette + Send + Sync + 'static,
        show: impl Fn(Style, i64) + Send + Sync + 'static, moved: impl Fn() + Send + Sync + 'static,
    ) -> Watcher {
        let w = Watcher {
            i18n, palette: Box::new(palette), show: Box::new(show), moved: Box::new(moved),
            state: Mutex::default(),
        };
        w.set_settings(settings);
        w
    }

    /// Follows the mix, on a thread of its own.
    pub fn start(self: &Arc<Self>) {
        let w = self.clone();
        std::thread::spawn(move || super::levels::follow(|l| w.on_levels(l)));
    }

    fn lock(&self) -> MutexGuard<'_, State> {
        self.state.lock().unwrap_or_else(|e| e.into_inner())
    }

    pub fn refresh_settings(&self) {
        self.set_settings(&read_general());
    }

    fn set_settings(&self, g: &Value) {
        let channels = match g.get("chatmix_channels").as_list() {
            Some(l) if !l.is_empty() => {
                l.iter().filter_map(Value::as_str).map(String::from).collect()
            }
            _ => vec!["game".to_string()],
        };
        let mut st = self.lock();
        st.chatmix_enabled = flag(g, "systray_chatmix_osd", true);
        st.wheel_enabled = flag(g, "systray_master_osd", false);
        st.channels = channels;
    }

    pub fn enabled(&self) -> bool {
        let st = self.lock();
        st.chatmix_enabled || st.wheel_enabled
    }

    /// The balance as last seen.
    pub fn mix(&self) -> Option<Mix> {
        let st = self.lock();
        Mix::of(st.levels.as_ref()?, &st.channels)
    }

    /// New stream levels; None makes the next ones the starting point.
    pub fn on_levels(&self, levels: Option<Levels>) {
        if levels.is_some() && std::mem::replace(&mut self.lock().levels, levels.clone()) != levels {
            (self.moved)();
        }
        let (position, channels) = {
            let mut st = self.lock();
            let Some(levels) = levels else {
                st.position = None;
                return;
            };
            let Some(new) = Mix::of(&levels, &st.channels).map(|m| m.bar_position()) else { return };
            let old = st.position.replace(new);
            if old.is_none_or(|o| o == new) || !st.chatmix_enabled {
                return;
            }
            (new, st.channels.clone())
        };
        if asm_pw::ducking_moves(&asm_base::assets::config_dir()) {
            return; // rounding, not the dial
        }
        self.i18n.refresh();
        let style = Style::chatmix(&channels, &(self.palette)(), |k| self.i18n.ui(k));
        (self.show)(style, position);
    }

    /// The wheel's level; None makes the next one the starting point.
    pub fn on_wheel(&self, level: Option<i64>) {
        {
            let mut st = self.lock();
            let old = std::mem::replace(&mut st.wheel, level);
            if level.is_none() || old.is_none() || old == level || !st.wheel_enabled {
                return;
            }
        }
        let level = level.unwrap_or_default();
        self.i18n.refresh();
        (self.show)(Style::master(level, &(self.palette)(), |k| self.i18n.ui(k)), level);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// The first reading is a starting point, a move shows, the same position
    /// does not, a switched-off OSD stays quiet.
    #[test]
    fn shows_moves_only() {
        let shown = Arc::new(Mutex::new(Vec::new()));
        let s = shown.clone();
        let moves = Arc::new(Mutex::new(0));
        let m = moves.clone();
        let w = Watcher::new(
            Arc::new(I18n::english()), &Value::Null, Palette::new,
            move |_, v| s.lock().unwrap().push(v), move || *m.lock().unwrap() += 1,
        );
        let set = |chatmix, wheel| {
            let mut st = w.lock();
            (st.chatmix_enabled, st.wheel_enabled) = (chatmix, wheel);
            st.channels = vec!["game".into()];
        };
        let levels = |g, c| Some(Levels::from([("game", g), ("chat", c)]));
        set(true, false);
        w.on_levels(None);
        w.on_levels(levels(100, 100));
        w.on_levels(levels(100, 100));
        w.on_levels(levels(100, 50)); // 25
        w.on_levels(levels(100, 50));
        w.on_levels(None);
        w.on_levels(levels(100, 20));
        w.on_levels(levels(60, 100)); // 70
        w.on_levels(Some(Levels::from([("game", 1)])));
        w.on_wheel(Some(10));
        w.on_wheel(Some(20));
        set(true, true);
        w.on_wheel(Some(30)); // 30
        w.on_wheel(None);
        w.on_wheel(Some(40));
        set(false, true);
        w.on_levels(levels(100, 100));
        assert_eq!(*shown.lock().unwrap(), [25, 70, 30]);
        assert_eq!(*moves.lock().unwrap(), 6);
        // A lost connection keeps the last mix.
        w.on_levels(None);
        assert_eq!(w.mix().map(|m| (m.channels, m.level, m.chat)), Some((vec!["game".into()], 100, 100)));
    }
}
