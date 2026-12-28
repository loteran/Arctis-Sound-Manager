//! What the menu bar's icon tells and does. [`crate::menubar`] draws it.

#[path = "../tray/games.rs"]
mod games;
#[path = "../tray/menu.rs"]
pub mod menu;
#[path = "../tray/presets.rs"]
#[allow(dead_code)]
mod presets;
#[path = "../tray/status.rs"]
mod status;

use crate::i18n::I18n;
use crate::settings::{self, flag};
use asm_base::{Dict, Value};
use asm_gamepresets::EventKind;
use asm_macos::service;
use games::Games;
use menu::{Action, Context, Item};
use std::path::PathBuf;
use std::sync::{Arc, Mutex, MutexGuard, PoisonError};

pub const APP_NAME: &str = "Arctis Sound Manager";

/// What the tray asks of the rest of the process.
pub trait Host: Send + Sync {
    fn open_window(&self);
    /// "Exit": ends the GUI; the daemon goes on.
    fn exit(&self);
    /// Loads and applies a Sonar preset; returns when it is done.
    fn apply_sonar_preset(&self, channel: &str, name: &str) -> Result<(), String>;
    /// Writes a custom preset's bands to the headset.
    fn send_eq(&self, bands: &str);
    /// Shows the icon with this text beside it.
    fn show(&self, title: String, tooltip: String);
}

pub struct Tray {
    i18n: I18n,
    host: Box<dyn Host>,
    settings: PathBuf,
    /// `~/.config/arctis_manager`
    cfg: PathBuf,
    games: Games,
    status: Mutex<Value>,
    /// A preset is being applied.
    busy: Mutex<()>,
}

impl Tray {
    pub fn new(host: Box<dyn Host>) -> Arc<Tray> {
        Arc::new(Tray {
            i18n: I18n::default(),
            host,
            settings: asm_general::path(),
            cfg: asm_base::assets::config_dir(),
            games: Games::new(asm_gamepresets::config_file(), asm_gamepresets::state_file()),
            status: Mutex::default(),
            busy: Mutex::default(),
        })
    }

    fn status(&self) -> MutexGuard<'_, Value> {
        self.status.lock().unwrap_or_else(PoisonError::into_inner)
    }

    /// A status payload of the daemon.
    pub fn on_status(&self, status: Value) {
        *self.status() = status;
        self.update();
    }

    /// The daemon went away, and what it knew with it.
    pub fn on_daemon_gone(&self) {
        self.on_status(Dict::new().into());
    }

    /// Brings the icon in line with status and settings.
    pub fn update(&self) {
        self.i18n.refresh();
        let show_battery = flag(&settings::read(&self.settings), "systray_show_battery", true);
        let status = self.status().clone();
        let percent = status::battery_percent(&status).filter(|_| show_battery);
        let tooltip =
            status::tooltip(&status, percent, show_battery, None, &|s: &str, k: &str| self.i18n.t(s, k));
        self.host.show(percent.map(|p| format!("{p}%")).unwrap_or_default(), tooltip);
    }

    /// Tells what was done for a game; the preset when a new one was applied.
    pub fn on_games(&self) -> Option<String> {
        let event = self.games.news()?;
        self.notify(&games::message(&self.i18n, &event));
        (event.kind == EventKind::Applied).then_some(event.preset)
    }

    /// The menu as it is now.
    pub fn menu(&self) -> Vec<Item> {
        self.i18n.refresh();
        let status = self.status().clone();
        Context {
            mac: true,
            cfg: &self.cfg,
            i18n: &self.i18n,
            status: &status,
            sinks: None,
            service_manager: false,
            aux: false,
            game: self.games.current(),
        }
        .build()
    }

    /// Does what a menu entry says; returns when it is done.
    pub fn act(&self, action: Action) {
        match action {
            Action::Open => self.host.open_window(),
            Action::Exit => self.host.exit(),
            Action::CustomPreset(name) => match presets::custom_preset_json(&self.cfg, &name) {
                Some(bands) => self.host.send_eq(&bands),
                None => log::warn!("Custom preset '{name}' not found"),
            },
            Action::SonarPreset { channel, name } => {
                let Ok(_one) = self.busy.try_lock() else {
                    return log::warn!("A preset is already being applied, ignoring {channel}/{name}");
                };
                if let Err(e) = self.host.apply_sonar_preset(channel, &name) {
                    log::warn!("Could not apply the preset {channel}/{name}: {e}");
                    self.notify(&format!("{}: {name}", self.i18n.ui("preset_apply_failed")));
                }
            }
            Action::GamePreset { game, choice } => drop(self.games.choose(&game, choice)),
            Action::RestartAsm => {
                self.notify(&self.i18n.ui("restart_daemon_progress"));
                let key = if service::restart_daemon() { "restart_daemon_done" } else { "restart_daemon_failed" };
                self.notify(&self.i18n.ui(key));
            }
            // Not in a Mac's menu.
            Action::Profile(_)
            | Action::ReclaimAudio
            | Action::ChannelOutput { .. }
            | Action::RestartAudioEngine
            | Action::RegenerateConfigs
            | Action::DeviceShortcuts => {}
        }
    }

    fn notify(&self, text: &str) {
        asm_macos::notify::notify(APP_NAME, text);
    }
}
