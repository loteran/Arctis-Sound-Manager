//! The automatic Sonar preset per game: looks for a running game while the
//! feature is on, applies its preset and remembers one picked by hand.

use super::{Severity, Tray, lock, presets};
use asm_gamepresets::{Action, Association, Config, Controller, Game, Games};
use std::path::PathBuf;
use std::sync::{Arc, Condvar, Mutex, PoisonError};
use std::time::Duration;

const POLL: Duration = Duration::from_secs(5);

pub struct GameWatcher {
    /// `game_presets.json`
    file: PathBuf,
    state: Mutex<State>,
    wake: Condvar,
}

#[derive(Default)]
struct State {
    settings_changed: bool,
    game: Option<Game>,
}

impl GameWatcher {
    pub(super) fn new(file: PathBuf) -> GameWatcher {
        GameWatcher { file, state: Mutex::default(), wake: Condvar::new() }
    }

    pub(super) fn config(&self) -> Config {
        Config::load(&self.file)
    }

    fn associate(&self, game: &Game, choice: Association) -> bool {
        let mut config = self.config();
        config.associate(&game.key, &game.title, choice);
        let saved = config.save(&self.file);
        saved.inspect_err(|e| log::warn!("Could not save game preset choice: {e}")).is_ok()
    }

    /// The game running at the last look, while the feature is on.
    pub fn current(&self) -> Option<Game> {
        lock(&self.state).game.clone().filter(|_| self.config().enabled)
    }

    /// The feature was switched, or a game's choice changed.
    pub fn settings_changed(&self) {
        lock(&self.state).settings_changed = true;
        self.wake.notify_all();
    }

    pub(super) fn choose(&self, tray: &Tray, game: &Game, choice: Association) {
        if self.associate(game, choice) {
            self.settings_changed();
            tray.refresh_menu();
        }
    }

    /// Until the next look at the games is due; whether the settings changed
    /// meanwhile. Without the feature only a change of them ends it.
    fn wait(&self, enabled: bool) -> bool {
        let st = lock(&self.state);
        let unchanged = |st: &mut State| !st.settings_changed;
        let mut st = if enabled {
            let r = self.wake.wait_timeout_while(st, POLL, unchanged);
            r.unwrap_or_else(PoisonError::into_inner).0
        } else {
            self.wake.wait_while(st, unchanged).unwrap_or_else(PoisonError::into_inner)
        };
        std::mem::take(&mut st.settings_changed)
    }

    pub(super) fn run(&self, tray: &Arc<Tray>) -> ! {
        let (host, file) = (tray.host.clone(), self.file.clone());
        let config = move || Config::load(&file);
        let mut controller = Controller::new(
            {
                let config = config.clone();
                move |g| config().target_preset(g, &host.game_presets())
            },
            // "Do not change" is the user's choice too.
            move |g| config().association(&g.key) != Association::Keep,
        );
        let games = Games::new(tray.tools.clone());
        let mut enabled = self.config().enabled;
        loop {
            let changed = self.wait(enabled);
            enabled = self.config().enabled;
            if !enabled {
                controller.reset();
                lock(&self.state).game = None;
                continue;
            }
            if changed {
                controller.reassess();
            }
            let game = games.current();
            lock(&self.state).game.clone_from(&game);
            if tray.state().applying_preset {
                continue;
            }
            let preset = presets::active_sonar_preset(&tray.cfg, "game");
            let preset = Some(preset.unwrap_or_else(|| "Flat".into())).filter(|p| !p.is_empty());
            if let Some(action) = controller.tick(game, preset.as_deref()) {
                self.follow(tray, &mut controller, action);
            }
        }
    }

    fn follow(&self, tray: &Tray, controller: &mut Controller, action: Action) {
        let text = match action {
            Action::Remember { preset, game } => {
                if !self.associate(&game, Association::Preset(preset.clone())) {
                    return;
                }
                let text = tray.i18n.ui("auto_preset_remembered");
                text.replace("{preset}", &preset).replace("{game}", &game.title)
            }
            Action::Apply { preset, .. } => {
                if tray.apply_sonar_preset("game", &preset).is_err() {
                    return controller.apply_failed(&preset);
                }
                tray.i18n.ui("auto_preset_applied").replace("{preset}", &preset)
            }
        };
        tray.notify(&text, Severity::Information, 4000);
    }
}
