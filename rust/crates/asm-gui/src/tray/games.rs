//! The automatic Sonar preset per game, as the menu and the notifications
//! show it. `asm_gamepresets::Runner` detects the games and applies.

use super::Tray;
use crate::i18n::I18n;
use asm_gamepresets::{Association, Config, Event, EventKind, Game, State};
use std::path::PathBuf;
use std::sync::atomic::{AtomicI64, Ordering};

pub struct Games {
    /// `game_presets.json`
    config: PathBuf,
    /// What the runner says.
    state: PathBuf,
    /// The last of its events that is no news.
    told: AtomicI64,
}

fn last_event(state: &State) -> i64 {
    state.event.as_ref().map_or(0, |e| e.seq)
}

pub(super) fn message(i18n: &I18n, event: &Event) -> String {
    let key = match event.kind {
        EventKind::Applied => "auto_preset_applied",
        EventKind::Remembered => "auto_preset_remembered",
    };
    i18n.ui(key).replace("{preset}", &event.preset).replace("{game}", &event.game)
}

impl Games {
    pub(super) fn new(config: PathBuf, state: PathBuf) -> Games {
        let told = last_event(&State::load(&state)).into();
        Games { config, state, told }
    }

    /// The game being played and the choice made for it, while the feature
    /// is on.
    pub(super) fn current(&self) -> Option<(Game, Association)> {
        let config = Config::load(&self.config);
        let game = State::load(&self.state).game.filter(|_| config.enabled)?;
        let choice = config.association(&game.key);
        Some((game, choice))
    }

    /// What the runner did since the last time.
    pub(super) fn news(&self) -> Option<Event> {
        let state = State::load(&self.state);
        let last = last_event(&state);
        // Lower when the file was reset.
        let told = self.told.swap(last, Ordering::Relaxed);
        state.event.filter(|_| last > told)
    }

    /// The runner follows at its next look.
    pub(super) fn choose(&self, tray: &Tray, game: &Game, choice: Association) {
        let mut config = Config::load(&self.config);
        config.associate(&game.key, &game.title, choice);
        match config.save(&self.config) {
            Ok(()) => tray.refresh_menu(),
            Err(e) => log::warn!("Could not save game preset choice: {e}"),
        }
    }
}
