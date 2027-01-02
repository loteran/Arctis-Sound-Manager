//! When to apply a game's preset, and when to remember one picked by hand.

use crate::Game;

/// What to do about the game's preset.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Action {
    Apply { preset: String, game: Game },
    /// The user picked it by hand: it is the game's from now on.
    Remember { preset: String, game: Game },
}

type Resolve = Box<dyn Fn(&Game) -> Option<String> + Send>;
type MayRemember = Box<dyn Fn(&Game) -> bool + Send>;

/// A preset is not put back when its game closes: it stays until the user or
/// the next game changes it. Only a change made while the game runs is
/// remembered for it.
pub struct Controller {
    resolve: Resolve,
    can_remember: MayRemember,
    game: Option<Game>,
    /// The preset set, or found, for this game.
    expected: Option<String>,
    reassess: bool,
}

impl Controller {
    /// `resolve` gives a game's preset, None to leave it alone;
    /// `can_remember` tells whether a choice may be tied to the game.
    pub fn new(
        resolve: impl Fn(&Game) -> Option<String> + Send + 'static,
        can_remember: impl Fn(&Game) -> bool + Send + 'static,
    ) -> Self {
        Controller {
            resolve: Box::new(resolve),
            can_remember: Box::new(can_remember),
            game: None,
            expected: None,
            reassess: false,
        }
    }

    /// Forgets the game: none is there, or the feature was turned off.
    pub fn reset(&mut self) {
        self.game = None;
        self.expected = None;
        self.reassess = false;
    }

    /// Looks the active game's preset up again at the next tick.
    pub fn reassess(&mut self) {
        self.reassess = self.game.is_some();
    }

    /// Applying `preset` did not work, so the preset still active is not
    /// one the user picked.
    pub fn apply_failed(&mut self, preset: &str) {
        if self.expected.as_deref() == Some(preset) {
            self.expected = None;
        }
    }

    /// Takes the game detected and the active preset, None when unknown.
    pub fn tick(&mut self, game: Option<Game>, current: Option<&str>) -> Option<Action> {
        let Some(game) = game else {
            self.reset();
            return None;
        };
        let same = self.game.as_ref().is_some_and(|g| g.key == game.key);
        self.game = Some(game.clone());
        let current = current.map(str::to_string);
        if !same || std::mem::take(&mut self.reassess) {
            self.reassess = false;
            let target = (self.resolve)(&game);
            self.expected = target.clone().or_else(|| current.clone());
            let preset = target.filter(|_| self.expected != current)?;
            return Some(Action::Apply { preset, game });
        }
        if self.expected.is_none() {
            self.expected = current;
            return None;
        }
        let preset = current.filter(|c| self.expected.as_ref() != Some(c))?;
        self.expected = Some(preset.clone());
        (self.can_remember)(&game).then_some(Action::Remember { preset, game })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::collections::HashMap;
    use std::sync::{Arc, Mutex};

    type Targets = Arc<Mutex<HashMap<&'static str, &'static str>>>;

    fn controller(targets: &[(&'static str, &'static str)]) -> (Controller, Targets) {
        let t: Targets = Arc::new(Mutex::new(targets.iter().copied().collect()));
        let of = t.clone();
        let resolve = move |g: &Game| of.lock().unwrap().get(&*g.key).map(|p| p.to_string());
        (Controller::new(resolve, |_| true), t)
    }
    const BOTH: [(&str, &str); 2] = [("steam:1", "PA"), ("steam:2", "PB")];

    fn a() -> Game {
        Game { key: "steam:1".into(), title: "A".into(), pid: Some(1) }
    }
    fn b() -> Game {
        Game { key: "steam:2".into(), title: "B".into(), pid: Some(2) }
    }
    fn apply(p: &str, game: Game) -> Option<Action> {
        Some(Action::Apply { preset: p.into(), game })
    }
    fn remember(p: &str, game: Game) -> Option<Action> {
        Some(Action::Remember { preset: p.into(), game })
    }

    #[test]
    fn applies_at_the_start_only() {
        let (mut c, _) = controller(&BOTH);
        assert_eq!(c.tick(Some(a()), Some("Flat")), apply("PA", a()));
        assert_eq!(c.tick(Some(a()), Some("PA")), None);
        assert_eq!(c.tick(None, Some("PA")), None);
        // Already right.
        assert_eq!(c.tick(Some(a()), Some("PA")), None);
        // No preset for it.
        let (mut c, _) = controller(&[]);
        assert_eq!(c.tick(Some(a()), Some("Flat")), None);
        assert_eq!(c.tick(None, Some("Flat")), None);
    }

    #[test]
    fn a_change_after_the_game_is_not_about_it() {
        let (mut c, t) = controller(&BOTH);
        assert_eq!(c.tick(Some(a()), Some("Flat")), apply("PA", a()));
        assert_eq!(c.tick(Some(a()), Some("Forza")), remember("Forza", a()));
        t.lock().unwrap().insert("steam:1", "Forza");
        assert_eq!(c.tick(None, Some("Forza")), None);
        assert_eq!(c.tick(None, Some("Palworld")), None);
        assert_eq!(c.tick(Some(a()), Some("Palworld")), apply("Forza", a()));
        assert_eq!(c.tick(Some(a()), Some("Forza")), None);
    }

    #[test]
    fn from_one_game_to_another() {
        let (mut c, _) = controller(&BOTH);
        assert_eq!(c.tick(Some(a()), Some("Flat")), apply("PA", a()));
        assert_eq!(c.tick(Some(b()), Some("PA")), apply("PB", b()));
        let (mut c, _) = controller(&BOTH[..1]);
        c.tick(Some(a()), Some("Flat"));
        assert_eq!(c.tick(Some(b()), Some("PA")), None);
        assert_eq!(c.tick(Some(b()), Some("PA")), None);
    }

    #[test]
    fn looks_again_when_told() {
        let (mut c, t) = controller(&BOTH);
        c.tick(Some(a()), Some("Flat"));
        t.lock().unwrap().remove("steam:1");
        c.reassess();
        assert_eq!(c.tick(Some(a()), Some("PA")), None);
        assert_eq!(c.tick(Some(a()), Some("PA")), None);

        let (mut c, t) = controller(&BOTH);
        c.tick(Some(a()), Some("Flat"));
        assert_eq!(c.tick(Some(a()), Some("Mine")), remember("Mine", a()));
        t.lock().unwrap().insert("steam:1", "PX");
        c.reassess();
        assert_eq!(c.tick(Some(a()), Some("Mine")), apply("PX", a()));
        assert_eq!(c.tick(Some(a()), Some("PX")), None);
    }

    #[test]
    fn a_failed_apply_is_not_a_choice() {
        let (mut c, _) = controller(&BOTH);
        c.tick(Some(a()), Some("Flat"));
        c.apply_failed("PA");
        assert_eq!(c.tick(Some(a()), Some("Flat")), None);
        assert_eq!(c.tick(Some(a()), Some("Mine")), remember("Mine", a()));
        // Another preset's failure says nothing.
        c.reset();
        c.tick(Some(a()), Some("Flat"));
        c.apply_failed("Other");
        assert_eq!(c.tick(Some(a()), Some("Flat")), remember("Flat", a()));
    }

    #[test]
    fn not_remembered_when_not_allowed() {
        let mut c = Controller::new(|_| None, |_| false);
        assert_eq!(c.tick(Some(a()), Some("Flat")), None);
        assert_eq!(c.tick(Some(a()), Some("Mine")), None);
        assert_eq!(c.tick(Some(a()), Some("Mine")), None);
    }
}
