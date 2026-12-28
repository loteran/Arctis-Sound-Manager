//! The automatic Sonar preset per game.
//!
//! - identity: from "a process plays sound" to a game with a stable key and
//!   a title, by its launcher's environment (Steam, Lutris, Heroic), or on
//!   macOS by where it is installed;
//! - configuration: which preset the user tied to which game, kept in
//!   `game_presets.json`;
//! - [`Controller`]: decides when to apply a preset, from the detected game
//!   and the active preset;
//! - [`Runner`]: does so in the background, and tells the tray in a [`State`].

mod config;
mod controller;
mod games;
#[cfg(target_os = "macos")]
mod macos;
mod runner;
mod titles;

pub use config::{
    Association, Config, association, config_file, is_enabled, set_association, set_enabled,
    target_preset,
};
pub use controller::{Action, Controller};
pub use games::{Game, Games, game_name};
pub use runner::{Event, EventKind, Runner, State, state_file};
pub use titles::{match_preset, normalize_title, parse_vdf};
