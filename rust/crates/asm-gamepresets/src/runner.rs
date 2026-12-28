//! Gives games their presets without a window (#325).
//!
//! asm-router runs one of these, so that it also works where there is no
//! tray (the Steam Deck's Game Mode); the tray runs one for when the router
//! is not there. A lock makes exactly one of them act, the other takes over
//! when that process ends. The tray shows what the state file says.

use crate::{Action, Association, Config, Controller, Game, config_file};
use asm_base::{Cmd, Dict, Runner as Commands, Value, assets, dict, pyfmt};
use asm_pw::Tools;
use std::fs::File;
use std::io;
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::time::Duration;

const POLL: Duration = Duration::from_secs(5);
const APPLY_TIMEOUT_S: f64 = 60.0;
const LOCK_FILE: &str = ".game_preset.lock";

/// `~/.config/arctis_manager/.game_preset_state.json`
pub fn state_file() -> PathBuf {
    state_in(&assets::config_dir())
}

fn state_in(dir: &Path) -> PathBuf {
    dir.join(".game_preset_state.json")
}

/// What the acting runner sees and did, for the tray.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct State {
    /// The game being played; without a pid.
    pub game: Option<Game>,
    /// The last thing done.
    pub event: Option<Event>,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Event {
    /// Counts up, so that each is shown once.
    pub seq: i64,
    pub kind: EventKind,
    pub preset: String,
    /// The game's title.
    pub game: String,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum EventKind {
    Applied,
    Remembered,
}

impl EventKind {
    fn name(self) -> &'static str {
        match self {
            EventKind::Applied => "applied",
            EventKind::Remembered => "remembered",
        }
    }
}

impl State {
    /// Empty when the file cannot be read.
    pub fn load(path: &Path) -> State {
        let raw = std::fs::read_to_string(path).ok().and_then(|s| Value::loads(&s).ok());
        let raw = raw.unwrap_or_default();
        let text = |v: &Value, key: &str| v.get(key).as_str().unwrap_or_default().to_string();
        let game = Some(raw.get("game")).filter(|g| !text(g, "key").is_empty());
        let event = raw.get("event");
        let kind = [EventKind::Applied, EventKind::Remembered]
            .into_iter()
            .find(|k| event.get("kind").as_str() == Some(k.name()));
        State {
            game: game.map(|g| Game { key: text(g, "key"), title: text(g, "title"), pid: None }),
            event: kind.map(|kind| Event {
                seq: event.get("seq").as_i64().unwrap_or(0),
                kind,
                preset: text(event, "preset"),
                game: text(event, "game"),
            }),
        }
    }

    fn save(&self, path: &Path) -> io::Result<()> {
        let game = self.game.as_ref().map(|g| dict! {"key" => &g.key, "title" => &g.title});
        let event = self.event.as_ref().map(|e| {
            dict! {"seq" => e.seq, "kind" => e.kind.name(), "preset" => &e.preset, "game" => &e.game}
        });
        let state: Dict = dict! {"game" => game, "event" => event};
        if let Some(dir) = path.parent() {
            std::fs::create_dir_all(dir)?;
        }
        let tmp = path.with_extension("json.tmp");
        std::fs::write(&tmp, Value::from(state).dumps())?;
        std::fs::rename(&tmp, path)
    }
}

type Detect = Box<dyn FnMut() -> Option<Game> + Send>;
type Apply = Box<dyn FnMut(&str) -> bool + Send>;

pub struct Runner {
    /// `~/.config/arctis_manager`
    dir: PathBuf,
    /// `game_presets.json`
    config: PathBuf,
    detect: Detect,
    apply: Apply,
    controller: Controller,
    /// Held while this is the one that acts.
    lock: Option<File>,
    was_enabled: bool,
    /// The game's choice at the last look.
    choice: Option<(String, Association)>,
    state: State,
}

impl Runner {
    /// `detect` finds the running game; `apply` puts a preset on the Game
    /// channel and tells whether that worked.
    pub fn new(
        dir: PathBuf, config: PathBuf, detect: impl FnMut() -> Option<Game> + Send + 'static,
        apply: impl FnMut(&str) -> bool + Send + 'static,
    ) -> Runner {
        let resolve = {
            let (dir, config) = (dir.clone(), config.clone());
            move |g: &Game| Config::load(&config).target_preset(g, &game_preset_names(&dir))
        };
        let may_remember = {
            let config = config.clone();
            // "Do not change" is the user's choice too.
            move |g: &Game| Config::load(&config).association(&g.key) != Association::Keep
        };
        Runner {
            state: State::load(&state_in(&dir)),
            dir,
            config,
            detect: Box::new(detect),
            apply: Box::new(apply),
            controller: Controller::new(resolve, may_remember),
            lock: None,
            was_enabled: false,
            choice: None,
        }
    }

    /// The runner of the services: applies with `asm-cli preset`, whose
    /// process takes the memory that needs along.
    pub fn system(tools: Arc<Tools>) -> Runner {
        let commands = tools.runner.clone();
        #[cfg(target_os = "macos")]
        let detect = {
            let mut games = crate::macos::Finder::default();
            move || games.current()
        };
        #[cfg(not(target_os = "macos"))]
        let detect = {
            let games = crate::Games::new(tools);
            move || games.current()
        };
        Runner::new(assets::config_dir(), config_file(), detect, move |preset| {
            apply_with_cli(&*commands, &asm_cli(), preset)
        })
    }

    /// Runs on a thread of its own for as long as the process does.
    pub fn spawn(mut self) -> io::Result<()> {
        let run = move || {
            loop {
                self.tick();
                std::thread::sleep(POLL);
            }
        };
        std::thread::Builder::new().name("game-presets".into()).spawn(run).map(drop)
    }

    fn acts(&mut self) -> bool {
        if self.lock.is_some() {
            return true;
        }
        let open = || {
            std::fs::create_dir_all(&self.dir)?;
            File::options().read(true).append(true).create(true).open(self.dir.join(LOCK_FILE))
        };
        let Ok(file) = open() else { return false };
        if file.try_lock().is_err() {
            return false;
        }
        log::info!("Automatic game presets are applied by this process");
        self.lock = Some(file);
        true
    }

    fn show(&mut self, game: Option<&Game>, done: Option<(EventKind, &str, &str)>) {
        let mut state = self.state.clone();
        state.game = game.map(|g| Game { pid: None, ..g.clone() });
        if let Some((kind, preset, game)) = done {
            let seq = state.event.map_or(0, |e| e.seq) + 1;
            state.event = Some(Event { seq, kind, preset: preset.into(), game: game.into() });
        }
        if state != self.state {
            if let Err(e) = state.save(&state_in(&self.dir)) {
                log::warn!("Could not write the game preset state: {e}");
            }
            self.state = state;
        }
    }

    /// Looks for a game once and does what is due.
    pub fn tick(&mut self) {
        let config = Config::load(&self.config);
        if !config.enabled {
            if std::mem::take(&mut self.was_enabled) {
                self.choice = None;
                self.controller.reset();
                self.show(None, None);
            }
            return;
        }
        if !self.acts() {
            return;
        }
        self.was_enabled = true;
        let mode = line(&self.dir.join(".eq_mode"));
        if mode.as_deref() != Some("sonar") {
            return self.show(None, None);
        }

        let game = (self.detect)();
        self.show(game.as_ref(), None);
        let choice = game.as_ref().map(|g| (g.key.clone(), config.association(&g.key)));
        // Changed in the tray's menu.
        if let (Some(now), Some(before)) = (&choice, &self.choice)
            && now.0 == before.0
            && now.1 != before.1
        {
            self.controller.reassess();
        }
        self.choice = choice;

        let active = line(&self.dir.join(".sonar_preset_game")).unwrap_or_else(|| "Flat".into());
        match self.controller.tick(game, Some(active.as_str()).filter(|p| !p.is_empty())) {
            None => {}
            Some(Action::Remember { preset, game }) => {
                let chosen = Association::Preset(preset.clone());
                // As it is now: detecting took a while.
                let mut config = Config::load(&self.config);
                config.associate(&game.key, &game.title, chosen.clone());
                if let Err(e) = config.save(&self.config) {
                    return log::warn!("Could not save game preset choice: {e}");
                }
                self.choice = Some((game.key.clone(), chosen));
                self.show(Some(&game), Some((EventKind::Remembered, &preset, &game.title)));
            }
            Some(Action::Apply { preset, game }) => {
                log::info!("Game preset: {} -> {preset}", game.title);
                if (self.apply)(&preset) {
                    self.show(Some(&game), Some((EventKind::Applied, &preset, &game.title)));
                } else {
                    self.controller.apply_failed(&preset);
                }
            }
        }
    }
}

/// The text of a one-line file.
fn line(path: &Path) -> Option<String> {
    let text = std::fs::read(path).ok()?;
    Some(pyfmt::strip(&String::from_utf8_lossy(&text)).to_string())
}

/// The names of the Game channel's presets: the bundled ones, the user's,
/// the community's and the synced ones.
fn game_preset_names(dir: &Path) -> Vec<String> {
    let bundled = assets::dir("ASM_GUI_PRESETS", "gui/presets");
    let own = ["sonar_presets", "sonar_presets_community", "sonar_presets_synced"].map(|d| dir.join(d));
    let mut names = Vec::new();
    for dir in std::iter::once(bundled).chain(own) {
        let files = std::fs::read_dir(dir).into_iter().flatten().flatten();
        let mut files: Vec<_> = files.map(|f| f.file_name().to_string_lossy().into_owned()).collect();
        files.sort();
        let presets = files.iter().filter_map(|f| f.strip_suffix(" [Game].json"));
        names.extend(presets.map(|n| pyfmt::strip(n).to_string()));
    }
    names
}

/// The asm-cli that came with this program, or the one installed.
fn asm_cli() -> String {
    let beside = std::env::current_exe().map(|e| e.with_file_name("asm-cli")).ok();
    beside.filter(|p| p.is_file()).map_or("asm-cli".into(), |p| p.to_string_lossy().into_owned())
}

fn apply_with_cli(commands: &dyn Commands, cli: &str, preset: &str) -> bool {
    let cmd = Cmd::new(&[cli, "preset", "game", "--", preset]).timeout(APPLY_TIMEOUT_S);
    let error = match commands.run(&cmd) {
        Ok(out) if out.ok() => return true,
        Ok(out) => {
            let said = String::from_utf8_lossy(&out.stderr).into_owned();
            pyfmt::strip(&said).lines().last().unwrap_or("no reason given").to_string()
        }
        Err(e) => e.to_string(),
    };
    log::warn!("Could not apply the game preset '{preset}': {error}");
    false
}

#[cfg(test)]
mod tests {
    use super::*;
    use asm_base::{Output, RunError};
    use std::sync::Mutex;

    /// What the runners of one test share.
    struct World {
        dir: tempfile::TempDir,
        game: Arc<Mutex<Option<Game>>>,
        applied: Arc<Mutex<Vec<String>>>,
    }

    fn rocket_league() -> Game {
        Game { key: "steam:252950".into(), title: "Rocket League".into(), pid: Some(1234) }
    }

    impl World {
        fn new() -> World {
            let w = World { dir: tempfile::tempdir().unwrap(), game: Arc::default(), applied: Arc::default() };
            std::fs::create_dir(w.dir.path().join("sonar_presets")).unwrap();
            w.write("sonar_presets/Rocket League [Game].json", "{}");
            w.write(".eq_mode", "sonar\n");
            w.write("game_presets.json", r#"{"enabled": true}"#);
            w.play(Some(rocket_league()));
            w
        }
        fn write(&self, name: &str, text: &str) {
            std::fs::write(self.dir.path().join(name), text).unwrap();
        }
        fn play(&self, game: Option<Game>) {
            *self.game.lock().unwrap() = game;
        }
        fn config(&self) -> PathBuf {
            self.dir.path().join("game_presets.json")
        }
        fn runner(&self, works: bool) -> Runner {
            let (game, applied) = (self.game.clone(), self.applied.clone());
            let active = self.dir.path().join(".sonar_preset_game");
            let apply = move |preset: &str| {
                applied.lock().unwrap().push(preset.into());
                if works {
                    std::fs::write(&active, preset).unwrap();
                }
                works
            };
            let detect = move || game.lock().unwrap().clone();
            Runner::new(self.dir.path().into(), self.config(), detect, apply)
        }
        fn applied(&self) -> Vec<String> {
            self.applied.lock().unwrap().clone()
        }
        fn state(&self) -> State {
            State::load(&state_in(self.dir.path()))
        }
        fn choice(&self) -> Association {
            Config::load(&self.config()).association("steam:252950")
        }
    }

    #[test]
    fn applies_once_and_tells() {
        let w = World::new();
        let mut r = w.runner(true);
        r.tick();
        r.tick();
        assert_eq!(w.applied(), ["Rocket League"]);
        // The format the tray of the Python version reads as well.
        assert_eq!(
            std::fs::read_to_string(state_in(w.dir.path())).unwrap(),
            r#"{"game": {"key": "steam:252950", "title": "Rocket League"}, "event": {"seq": 1, "kind": "applied", "preset": "Rocket League", "game": "Rocket League"}}"#
        );
        w.play(None);
        r.tick();
        assert_eq!(w.state().game, None);
        // The next one goes on counting.
        drop(r);
        w.write(".sonar_preset_game", "Flat");
        w.play(Some(rocket_league()));
        w.runner(true).tick();
        assert_eq!(w.state().event.unwrap().seq, 2);
    }

    #[test]
    fn only_when_asked_to() {
        for (file, text) in [("game_presets.json", r#"{"enabled": false}"#), (".eq_mode", "custom")] {
            let w = World::new();
            w.write(file, text);
            w.runner(true).tick();
            assert!(w.applied().is_empty());
            assert_eq!(w.state(), State::default());
        }
        // Turned off meanwhile.
        let w = World::new();
        let mut r = w.runner(true);
        r.tick();
        assert!(w.state().game.is_some());
        w.write("game_presets.json", r#"{"enabled": false}"#);
        r.tick();
        assert_eq!(w.state().game, None);
    }

    #[test]
    fn follows_the_user() {
        let w = World::new();
        let mut r = w.runner(true);
        r.tick();
        w.write(".sonar_preset_game", "Flat");
        r.tick();
        assert_eq!(w.choice(), Association::Preset("Flat".into()));
        assert_eq!(w.state().event.unwrap().kind, EventKind::Remembered);
        r.tick();
        assert_eq!(w.applied().len(), 1, "remembering applies nothing");
        // Chosen in the tray's menu.
        let mut c = Config::load(&w.config());
        c.associate("steam:252950", "Rocket League", Association::Preset("Shooter".into()));
        c.save(&w.config()).unwrap();
        r.tick();
        assert_eq!(w.applied(), ["Rocket League", "Shooter"]);
    }

    #[test]
    fn a_failure_is_not_a_choice() {
        let w = World::new();
        let mut r = w.runner(false);
        r.tick();
        r.tick();
        assert_eq!(w.choice(), Association::Automatic);
        assert_eq!(w.state().event, None);
    }

    #[test]
    fn only_one_acts() {
        let w = World::new();
        let (mut router, mut tray) = (w.runner(true), w.runner(true));
        router.tick();
        w.write(".sonar_preset_game", "Flat");
        tray.tick();
        assert_eq!(w.applied(), ["Rocket League"]);
        assert_eq!(w.choice(), Association::Automatic);
        // It takes over.
        drop(router);
        tray.tick();
        assert_eq!(w.applied().len(), 2);
    }

    #[test]
    fn damaged_state() {
        let w = World::new();
        for text in ["{not json", r#"["x"]"#, r#"{"game": 3, "event": {"kind": "other"}}"#] {
            w.write(".game_preset_state.json", text);
            assert_eq!(w.state(), State::default());
        }
    }

    #[test]
    fn through_asm_cli() {
        struct Cli(i32, Mutex<Vec<Cmd>>);
        impl Commands for Cli {
            fn run(&self, cmd: &Cmd) -> Result<Output, RunError> {
                self.1.lock().unwrap().push(cmd.clone());
                Ok(Output { code: self.0, stderr: b"no preset\n".into(), ..Default::default() })
            }
        }
        let cli = Cli(0, Mutex::default());
        assert!(apply_with_cli(&cli, "/x/asm-cli", "-A B"));
        assert_eq!(cli.1.lock().unwrap()[0].argv, ["/x/asm-cli", "preset", "game", "--", "-A B"]);
        assert!(!apply_with_cli(&Cli(2, Mutex::default()), "asm-cli", "x"));
    }
}
