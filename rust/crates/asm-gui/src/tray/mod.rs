//! The tray item over StatusNotifierItem and dbusmenu: the icon with the
//! battery level, the tooltip and the menu.
//!
//! Nothing here polls: the daemon signals a changed status, the app reports a
//! changed settings file, and the panel says when it opens the menu.

mod dbusmenu;
mod games;
mod icon;
mod maintenance;
mod menu;
mod presets;
mod sni;
mod status;

use crate::i18n::I18n;
use crate::osd::Mix;
use crate::settings::{self, flag};
use asm_base::Value;
use asm_gamepresets::EventKind;
use asm_outputprofiles::{Event, STATE_FILE};
use dbusmenu::{DBusMenu, Model};
use games::Games;
use menu::{Action, Context, Item};
use sni::{ITEM_PATH, MENU_PATH, Shown, StatusNotifierItem};
use std::collections::HashMap;
use std::path::PathBuf;
use std::sync::{Arc, Mutex, MutexGuard, PoisonError};
use zbus::blocking::Connection;
use zbus::object_server::SignalEmitter;
use zbus::proxy::MethodFlags;
use zbus::zvariant;

pub const APP_NAME: &str = "Arctis Sound Manager";
pub const DAEMON: &str = "name.giacomofurlan.ArctisManager.Next";
pub const STATUS_INTERFACE: &str = "name.giacomofurlan.ArctisManager.Next.Status";
const STATUS_PATH: &str = "/name/giacomofurlan/ArctisManager/Next/Status";
const SETTINGS_INTERFACE: &str = "name.giacomofurlan.ArctisManager.Next.Settings";
const SETTINGS_PATH: &str = "/name/giacomofurlan/ArctisManager/Next/Settings";
pub const WATCHER: &str = "org.kde.StatusNotifierWatcher";

const WHITE: &str = "#ffffff";
const BLACK: &str = "#000000";

/// What the tray asks of the rest of the process.
pub trait Host: Send + Sync {
    /// Shows the main window; with the panel's activation token it may take
    /// the focus.
    fn open_window(&self, token: Option<String>);
    /// Shows the dialog of the shortcuts that switch devices.
    fn edit_shortcuts(&self);
    /// "Exit": stops ASM's services, then the GUI.
    fn exit(&self);
    fn apply_profile(&self, name: &str) -> Result<(), String>;
    /// Loads and applies a Sonar preset; returns when it is done.
    fn apply_sonar_preset(&self, channel: &str, name: &str) -> Result<(), String>;
}

pub struct Config {
    pub conn: Connection,
    pub i18n: Arc<I18n>,
    pub services: Arc<asm_svc::Controller>,
    pub tools: Arc<asm_pw::Tools>,
    pub host: Arc<dyn Host>,
    /// The daemon's settings file.
    pub settings: PathBuf,
    /// `game_presets.json`
    pub games: PathBuf,
    /// What the runner of the game presets says.
    pub game_state: PathBuf,
}

pub struct Tray {
    conn: Connection,
    i18n: Arc<I18n>,
    services: Arc<asm_svc::Controller>,
    tools: Arc<asm_pw::Tools>,
    host: Arc<dyn Host>,
    settings: PathBuf,
    /// `~/.config/arctis_manager`
    cfg: PathBuf,
    /// The item's bus name.
    pub name: String,
    games: Games,
    menu: Mutex<Model>,
    shown: Mutex<Shown>,
    state: Mutex<State>,
}

struct State {
    status: Value,
    mix: Option<Mix>,
    /// The colour that suits the desktop's colour scheme.
    desktop_color: &'static str,
    /// What the icon now shows.
    icon: (Option<i64>, &'static str),
    applying_preset: bool,
    /// The default sink when the tray started.
    default_sink: Option<String>,
    /// The last profile told that a new output brought.
    output_profile: i64,
}

#[derive(Clone, Copy)]
enum Severity {
    Information,
    Warning,
}

fn lock<T>(m: &Mutex<T>) -> MutexGuard<'_, T> {
    m.lock().unwrap_or_else(PoisonError::into_inner)
}

impl Tray {
    /// Exports the item, the plain logo and the menu; [`Tray::start`] shows it.
    pub fn new(c: Config) -> Result<Arc<Tray>, Box<dyn std::error::Error + Send + Sync>> {
        let desktop_color = desktop_color(&c.conn);
        let color = icon_color(&settings::read(&c.settings), desktop_color);
        let shown = Shown {
            icon: icon::render(None, color).map_err(|e| e.to_string())?,
            tooltip: APP_NAME.into(),
            activation_token: None,
        };
        let output_profile = Event::last(&c.tools.config_dir.join(STATE_FILE)).map_or(0, |e| e.seq);
        let name = format!("org.kde.StatusNotifierItem-{}-1", std::process::id());
        let tray = Arc::new(Tray {
            conn: c.conn,
            i18n: c.i18n,
            services: c.services,
            cfg: c.tools.config_dir.clone(),
            tools: c.tools,
            host: c.host,
            settings: c.settings,
            name,
            games: Games::new(c.games, c.game_state),
            menu: Mutex::default(),
            shown: Mutex::new(shown),
            state: Mutex::new(State {
                status: Value::Null,
                mix: None,
                desktop_color,
                icon: (None, color),
                applying_preset: false,
                default_sink: None,
                output_profile,
            }),
        });
        tray.rebuild_menu();
        let server = tray.conn.object_server();
        server.at(MENU_PATH, DBusMenu(Arc::downgrade(&tray)))?;
        server.at(ITEM_PATH, StatusNotifierItem(Arc::downgrade(&tray)))?;
        drop(server);
        tray.conn.request_name(tray.name.as_str())?;
        Ok(tray)
    }

    /// Puts the item in the panel, asks the daemon for its status.
    pub fn start(self: &Arc<Self>) {
        self.register();
        let tray = self.clone();
        std::thread::spawn(move || {
            if let Err(e) = tray.daemon(SETTINGS_PATH, SETTINGS_INTERFACE, "ShowSplash", &()) {
                log::debug!("ShowSplash: {e}");
            }
        });
        self.prepare_audio();
        self.fetch_status();
    }

    /// Registers with the panel; again whenever the panel restarts.
    pub fn register(&self) {
        let r = self.conn.call_method(
            Some(WATCHER), "/StatusNotifierWatcher", Some(WATCHER), "RegisterStatusNotifierItem",
            &self.name,
        );
        if let Err(e) = r {
            log::warn!("No tray in this desktop yet: {e}");
        }
    }

    fn menu(&self) -> MutexGuard<'_, Model> {
        lock(&self.menu)
    }
    fn shown(&self) -> MutexGuard<'_, Shown> {
        lock(&self.shown)
    }
    fn state(&self) -> MutexGuard<'_, State> {
        lock(&self.state)
    }

    fn daemon<B>(
        &self, path: &str, interface: &str, method: &str, body: &B,
    ) -> zbus::Result<zbus::Message>
    where
        B: serde::Serialize + zvariant::DynamicType,
    {
        self.conn.call_method(Some(DAEMON), path, Some(interface), method, body)
    }

    pub fn fetch_status(&self) {
        let reply = self
            .daemon(STATUS_PATH, STATUS_INTERFACE, "GetStatus", &())
            .and_then(|m| m.body().deserialize::<String>());
        match reply {
            Ok(s) => self.on_status(Value::loads(&s).unwrap_or_default()),
            Err(e) => log::error!("Error getting status: {e}"),
        }
    }

    /// A status payload of the daemon.
    pub fn on_status(&self, status: Value) {
        if std::mem::replace(&mut self.state().status, status.clone()) != status {
            self.update_icon();
        }
    }

    /// The ChatMix balance, for the tooltip.
    pub fn on_mix(&self, mix: Option<Mix>) {
        let applying = {
            let mut st = self.state();
            if st.mix == mix {
                return;
            }
            st.mix = mix;
            st.applying_preset
        };
        // Meanwhile the tooltip shows the progress; the icon is updated after.
        if !applying {
            self.update_icon();
        }
    }

    /// Tells of a profile that asm-router applied because the output
    /// changed; its name when there was a new one.
    pub fn on_output_profile(&self) -> Option<String> {
        let event = Event::last(&self.cfg.join(STATE_FILE))?;
        let before = std::mem::replace(&mut self.state().output_profile, event.seq);
        if event.seq <= before {
            return None;
        }
        let text = self.i18n.ui("output_profile_applied");
        let text = text.replace("{profile}", &event.profile).replace("{output}", &event.output);
        self.notify(&text, Severity::Information, 4000);
        Some(event.profile)
    }

    /// The game or its settings changed. Tells what was done for it; the
    /// preset when a new one was applied.
    pub fn on_games(&self) -> Option<String> {
        self.refresh_menu();
        let event = self.games.news()?;
        self.notify(&games::message(&self.i18n, &event), Severity::Information, 4000);
        (event.kind == EventKind::Applied).then_some(event.preset)
    }

    /// The desktop switched between light and dark.
    pub fn on_color_scheme(&self) {
        let color = desktop_color(&self.conn);
        self.state().desktop_color = color;
        self.update_icon();
    }

    /// Brings the icon and the tooltip in line with status and settings.
    pub fn update_icon(&self) {
        self.i18n.refresh();
        let settings = settings::read(&self.settings);
        let show_battery = flag(&settings, "systray_show_battery", true);
        let (icon, changed, tooltip) = {
            let mut st = self.state();
            let percent = status::battery_percent(&st.status).filter(|_| show_battery);
            let icon = (percent, icon_color(&settings, st.desktop_color));
            let tr = |s: &str, k: &str| self.i18n.t(s, k);
            let tooltip = status::tooltip(&st.status, percent, show_battery, st.mix.as_ref(), &tr);
            (icon, std::mem::replace(&mut st.icon, icon) != icon, tooltip)
        };
        if changed {
            match icon::render(icon.0, icon.1) {
                Ok(p) => {
                    self.shown().icon = p;
                    self.emit(async |e| StatusNotifierItem::new_icon(&e).await);
                }
                Err(e) => log::debug!("Could not update the tray icon: {e}"),
            }
        }
        self.set_tooltip(tooltip);
    }

    fn set_tooltip(&self, text: String) {
        let changed = std::mem::replace(&mut self.shown().tooltip, text.clone()) != text;
        if changed {
            self.emit(async |e| StatusNotifierItem::new_tool_tip(&e).await);
        }
    }

    fn emit(&self, signal: impl AsyncFnOnce(SignalEmitter<'_>) -> zbus::Result<()>) {
        let sent = SignalEmitter::new(self.conn.inner(), ITEM_PATH)
            .and_then(|e| zbus::block_on(signal(e)));
        if let Err(e) = sent {
            log::debug!("tray: {e}");
        }
    }

    fn build_menu(&self) -> Vec<Item> {
        self.i18n.refresh();
        let status = self.state().status.clone();
        let sinks = self.tools.pulse_sinks();
        Context {
            mac: false,
            cfg: &self.cfg,
            i18n: &self.i18n,
            status: &status,
            sinks: sinks.inspect_err(|e| log::debug!("Output routing section failed: {e}")).ok(),
            service_manager: self.services.manager_available(),
            aux: flag(&settings::read(&self.settings), "aux_enabled", false),
            game: self.games.current(),
        }
        .build()
    }

    /// Builds the menu anew and returns its revision.
    fn rebuild_menu(&self) -> u32 {
        let items = self.build_menu();
        let mut menu = self.menu();
        menu.set(items);
        menu.revision
    }

    /// Rebuilds the menu and tells the panel.
    fn refresh_menu(&self) {
        let revision = self.rebuild_menu();
        let sent = SignalEmitter::new(self.conn.inner(), MENU_PATH)
            .and_then(|e| zbus::block_on(DBusMenu::layout_updated(&e, revision, 0)));
        if let Err(e) = sent {
            log::debug!("tray: {e}");
        }
    }

    /// Does what a menu entry says; returns when it is done.
    fn act(self: &Arc<Self>, action: Action) {
        match action {
            Action::Open => self.host.open_window(None),
            Action::DeviceShortcuts => self.host.edit_shortcuts(),
            Action::Exit => self.host.exit(),
            Action::Profile(name) => {
                if let Err(e) = self.host.apply_profile(&name) {
                    log::warn!("Could not apply the profile '{name}': {e}");
                }
                self.refresh_menu();
            }
            Action::CustomPreset(name) => match presets::custom_preset_json(&self.cfg, &name) {
                Some(bands) => {
                    let sent =
                        self.daemon(SETTINGS_PATH, SETTINGS_INTERFACE, "SendEqCommand", &bands);
                    if let Err(e) = sent {
                        log::error!("Error in send_eq_command: {e}");
                    }
                }
                None => log::warn!("Custom preset '{name}' not found"),
            },
            Action::SonarPreset { channel, name } => {
                let _ = self.apply_sonar_preset(channel, &name);
            }
            Action::GamePreset { game, choice } => {
                if self.games.choose(&game, choice) {
                    self.refresh_menu();
                }
            }
            Action::ReclaimAudio => {
                let moved = self.tools.reclaim_misrouted_streams().len();
                let text = match moved {
                    0 => self.i18n.ui("reclaim_audio_none"),
                    n => format!("{n} — {}", self.i18n.ui("reclaim_audio_done")),
                };
                self.notify(&text, Severity::Information, 4000);
            }
            Action::ChannelOutput { channel, sink } => {
                let saved = presets::set_channel_output(&self.cfg, channel, sink.as_deref());
                if let Err(e) = saved {
                    log::warn!("Failed to save channel output: {e}");
                }
                self.refresh_menu();
            }
            Action::RestartAudioEngine => self.restart_audio_engine(),
            Action::RestartAsm => self.restart_asm(),
            Action::RegenerateConfigs => self.regenerate_configs(),
        }
    }

    /// Applies a Sonar preset, with the progress in the tooltip. One at a
    /// time: a second one meanwhile is refused.
    fn apply_sonar_preset(&self, channel: &str, name: &str) -> Result<(), String> {
        if std::mem::replace(&mut self.state().applying_preset, true) {
            log::warn!("A preset is already being applied, ignoring {channel}/{name}");
            return Err("busy".into());
        }
        self.set_tooltip(format!("{} {name}", self.i18n.ui("applying_preset")));
        let done = self.host.apply_sonar_preset(channel, name);
        self.state().applying_preset = false;
        match &done {
            Ok(()) => {
                self.update_icon();
                self.refresh_menu();
            }
            Err(e) => {
                log::warn!("Could not apply the preset {channel}/{name}: {e}");
                self.set_tooltip(format!("{}: {name}", self.i18n.ui("preset_apply_failed")));
            }
        }
        done
    }

    /// A desktop notification, as Qt's tray shows a message.
    /// Shows a text to the user.
    pub fn announce(&self, text: &str) {
        self.notify(text, Severity::Information, 4000);
    }

    fn notify(&self, text: &str, severity: Severity, milliseconds: i32) {
        let (icon, urgency) = match severity {
            Severity::Information => ("dialog-information", 0u8),
            Severity::Warning => ("dialog-warning", 1),
        };
        const SERVICE: &str = "org.freedesktop.Notifications";
        let hints = HashMap::from([("urgency", zvariant::Value::from(urgency))]);
        let body =
            (APP_NAME, 0u32, icon, APP_NAME, text, ["default", ""].as_slice(), hints, milliseconds);
        let sent = zbus::blocking::Proxy::new(
            &self.conn, SERVICE, "/org/freedesktop/Notifications", SERVICE,
        )
        .and_then(|p| p.call_noreply("Notify", &body));
        if let Err(e) = sent {
            log::debug!("notification: {e}");
        }
    }
}

/// White on dark, black on light panels; the user's own choice first.
fn icon_color(settings: &Value, desktop: &'static str) -> &'static str {
    match settings.get("systray_icon_color").as_i64() {
        Some(1) => WHITE,
        Some(2) => BLACK,
        _ => desktop,
    }
}

/// The portal's colour scheme preference, white when there is none.
fn desktop_color(conn: &Connection) -> &'static str {
    let ask = || -> zbus::Result<u32> {
        const PORTAL: &str = "org.freedesktop.portal.Settings";
        let p = zbus::blocking::Proxy::new(
            conn, "org.freedesktop.portal.Desktop", "/org/freedesktop/portal/desktop", PORTAL,
        )?;
        let args = ("org.freedesktop.appearance", "color-scheme");
        let flags = MethodFlags::NoAutoStart.into();
        let reply = p.call_with_flags::<_, _, zvariant::OwnedValue>("ReadOne", flags, &args)?;
        Ok(reply.and_then(|v| v.downcast_ref::<u32>().ok()).unwrap_or(0))
    };
    if ask().unwrap_or(0) == 2 { BLACK } else { WHITE }
}

#[cfg(test)]
mod tests;
