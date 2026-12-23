//! The automatic Sonar preset per game.
//!
//! - identity: from "a process plays sound" to a game with a stable key and
//!   a title, by its launcher's environment (Steam, Lutris, Heroic);
//! - configuration: which preset the user tied to which game, kept in
//!   `game_presets.json`;
//! - [`Controller`]: decides when to apply a preset. The tray feeds it the
//!   detected game and the active preset, and carries out what it returns.

mod config;
mod controller;
mod games;
mod titles;

pub use config::{
    Association, Config, association, config_file, is_enabled, set_association, set_enabled,
    target_preset,
};
pub use controller::{Action, Controller};
pub use games::{Game, Games, game_name};
pub use titles::{match_preset, normalize_title, parse_vdf};
