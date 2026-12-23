//! The running GUI: the tray, the OSD, the window built on demand, the
//! commands of later launches, upgrades and signals.

use crate::backend::{Backend, Served, Shared};
use crate::i18n::I18n;
use crate::ipc::{Command, Listener};
use crate::settings::{flag, read_general};
use crate::tray::{self, Host, Tray};
use crate::upgrade::Program;
use crate::{mainloop, osd, unit, window};
use asm_base::{ExecRunner, RealClock, Value, assets, dict};
use asm_pulselive::PulseRunner;
use asm_pw::{DEFAULT_RECONFIG_WINDOW_S, Tools};
use asm_pwlive::Live;
use gtk::prelude::*;
use gtk::{gio, glib};
use std::path::Path;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc::{Receiver, Sender, channel};
use std::sync::{Arc, OnceLock};
use std::time::Duration;
use zbus::blocking::Connection;

/// The window is built ahead, so that it opens at once: this long after the
/// daemon found a device, or after the start.
const PREBUILD_AFTER_DEVICE: Duration = Duration::from_secs(1);
const PREBUILD_AFTER_START: Duration = Duration::from_secs(20);
const CLIPS_DELAY: Duration = Duration::from_secs(1);
const URL_DELAY: Duration = Duration::from_millis(500);
const UPGRADE_CHECK: Duration = Duration::from_secs(60);
/// A burst of writes to a settings file is one change.
const SETTLE: Duration = Duration::from_millis(100);

pub struct Launch {
    /// Started in the tray only.
    pub systray: bool,
    /// An `arctis-asm://` link to import.
    pub url: String,
    pub enforce_systemd: bool,
    pub shared: Shared,
    pub backend: Arc<dyn Backend>,
    pub served: Served,
    /// None: later launches cannot reach this process.
    pub listener: Option<Arc<Listener>>,
}

struct App {
    backend: Arc<dyn Backend>,
    served: Served,
    listener: Option<Arc<Listener>>,
    program: Program,
    tray: OnceLock<Arc<Tray>>,
    stopping: AtomicBool,
}

/// What the tray and the OSD react to.
enum Event {
    Status(Value),
    /// The daemon came or went.
    Daemon { running: bool },
    /// The panel came (back).
    Panel,
    ColorScheme,
    Settings,
    GamePresets,
}

/// Runs the GUI until "Exit" or a signal. GTK is initialised, and this is
/// the main thread.
pub fn run(launch: Launch) {
    let app = Arc::new(App {
        backend: launch.backend,
        served: launch.served,
        listener: launch.listener,
        program: Program::current(),
        tray: OnceLock::new(),
        stopping: AtomicBool::new(false),
    });
    let shared = launch.shared;

    for (signal, stop_services) in [(libc::SIGTERM, false), (libc::SIGINT, true)] {
        // At the end of the session the services are systemd's to stop: a
        // "systemctl stop" from here would wait behind that very shutdown.
        let app = app.clone();
        glib::unix_signal_add_local(signal, move || {
            app.exit(stop_services);
            glib::ControlFlow::Continue
        });
    }

    let (events, received) = channel();
    let _monitors = watch_settings(&events);
    std::thread::spawn({
        let (app, shared) = (app.clone(), shared.clone());
        move || app.serve_desktop(shared, events, received)
    });
    if let Some(listener) = app.listener.clone() {
        let app = app.clone();
        std::thread::spawn(move || listener.serve(|c| app.obey(c)));
    }
    std::thread::spawn({
        let app = app.clone();
        move || app.follow_upgrades()
    });
    if launch.enforce_systemd {
        std::thread::spawn(move || unit::ensure(&shared.services, &asm_autostart::Autostart::new()));
    }

    app.later(PREBUILD_AFTER_START, App::prebuild);
    if !launch.url.is_empty() {
        app.later(URL_DELAY, move |a| a.import(&launch.url));
    } else if !launch.systray {
        window::open(&app.served, None);
    } else {
        // Clips are taken by the page, also while the window is closed.
        app.later(CLIPS_DELAY, |a| {
            if clips_enabled() {
                window::build(&a.served);
            }
        });
    }

    gtk::main();
    if let Some(l) = &app.listener {
        l.close();
    }
}

impl Shared {
    pub(crate) fn new() -> Shared {
        let which = asm_svc::system_which();
        let runner = Arc::new(PulseRunner::new(Arc::new(ExecRunner)));
        let mut tools = Tools::with(runner, Arc::new(RealClock), assets::config_dir())
            .with_live(Arc::new(Live::start()));
        tools.host_exec = asm_svc::host_exec(unit::in_container(), &which).unwrap_or_default();
        tools.pipewire_config_name = std::env::var("PIPEWIRE_CONFIG_NAME").unwrap_or_default();
        let tools = Arc::new(tools);

        let mut services = asm_svc::Controller::new();
        let t = tools.clone();
        services.begin_reconfig = Some(Box::new(move || {
            let marker = asm_pw::reconfig_marker_path();
            t.reconfig_begin(&marker, DEFAULT_RECONFIG_WINDOW_S).map_err(|e| e.to_string())
        }));
        let t = tools.clone();
        services.quiesce_filter_chain = Some(Box::new(move || {
            t.quiesce_filter_chain();
            Ok(())
        }));
        Shared { tools, services: Arc::new(services) }
    }
}

fn clips_enabled() -> bool {
    flag(&read_general(), "clips_enabled", false)
}

/// Reports changes of the settings files.
fn watch_settings(events: &Sender<Event>) -> Vec<gio::FileMonitor> {
    let watch = |path: &Path, event: fn() -> Event| {
        // GIO polls for a directory that does not exist.
        if let Some(dir) = path.parent() {
            let _ = std::fs::create_dir_all(dir);
        }
        let file = gio::File::for_path(path);
        let monitor = file
            .monitor_file(gio::FileMonitorFlags::NONE, None::<&gio::Cancellable>)
            .inspect_err(|e| log::warn!("{}: {e}", path.display()))
            .ok()?;
        let events = events.clone();
        let waiting = std::rc::Rc::new(std::cell::Cell::new(false));
        monitor.connect_changed(move |_, _, _, _| {
            if waiting.replace(true) {
                return;
            }
            let (events, waiting) = (events.clone(), waiting.clone());
            glib::timeout_add_local_once(SETTLE, move || {
                waiting.set(false);
                let _ = events.send(event());
            });
        });
        Some(monitor)
    };
    let games = asm_gamepresets::config_file();
    [watch(&asm_general::path(), || Event::Settings), watch(&games, || Event::GamePresets)]
        .into_iter()
        .flatten()
        .collect()
}

/// Passes on the bus signals that matter, until the connection ends.
fn listen(conn: &Connection, events: &Sender<Event>) -> zbus::Result<()> {
    const DBUS: &str = "org.freedesktop.DBus";
    let messages = zbus::blocking::MessageIterator::from(conn);
    let owner = |name| {
        format!("type='signal',sender='{DBUS}',member='NameOwnerChanged',arg0='{name}'")
    };
    let bus = zbus::blocking::fdo::DBusProxy::new(conn)?;
    for rule in [
        owner(tray::DAEMON),
        owner(tray::WATCHER),
        format!("type='signal',interface='{}',member='StatusChanged'", tray::STATUS_INTERFACE),
        "type='signal',interface='org.freedesktop.portal.Settings',member='SettingChanged',\
         arg0='org.freedesktop.appearance'"
            .into(),
    ] {
        bus.add_match_rule(rule.as_str().try_into()?)?;
    }
    for message in messages {
        let message = message?;
        let header = message.header();
        if message.message_type() != zbus::message::Type::Signal {
            continue;
        }
        let (body, member) = (message.body(), header.member().map(|m| m.as_str()));
        let event = match member.unwrap_or_default() {
            "StatusChanged" => {
                let text = body.deserialize::<&str>().unwrap_or_default();
                Value::loads(text).ok().map(Event::Status)
            }
            "NameOwnerChanged" => match body.deserialize::<(&str, &str, &str)>() {
                Ok((tray::DAEMON, _, new)) => Some(Event::Daemon { running: !new.is_empty() }),
                Ok((tray::WATCHER, _, new)) if !new.is_empty() => Some(Event::Panel),
                _ => None,
            },
            "SettingChanged" => Some(Event::ColorScheme),
            _ => None,
        };
        if event.is_some_and(|e| events.send(e).is_err()) {
            break;
        }
    }
    Ok(())
}

impl App {
    /// Runs `f` on the main thread after a while.
    fn later(self: &Arc<Self>, delay: Duration, f: impl FnOnce(&Arc<App>) + Send + 'static) {
        let app = self.clone();
        glib::timeout_add_once(delay, move || f(&app));
    }

    /// Runs the tray and the OSD, on a thread of its own: the desktop
    /// answers when it likes.
    fn serve_desktop(
        self: Arc<Self>, shared: Shared, events: Sender<Event>, received: Receiver<Event>,
    ) {
        let conn = zbus::blocking::connection::Builder::session()
            .map(|b| b.method_timeout(Duration::from_secs(25)))
            .and_then(|b| b.build());
        let conn = match conn {
            Ok(c) => c,
            Err(e) => {
                log::error!("no session bus: no tray, no OSD: {e}");
                return mainloop::post(window::closing_quits);
            }
        };
        std::thread::spawn({
            let conn = conn.clone();
            move || {
                if let Err(e) = listen(&conn, &events) {
                    log::error!("session bus: {e}");
                }
            }
        });

        let i18n = Arc::new(I18n::default());
        let osd = self.osd(&conn, &i18n);
        osd.start();
        if osd.enabled() {
            std::thread::spawn(|| osd::gnome::enable_extension_once(&ExecRunner));
        }
        let tray = Tray::new(tray::Config {
            conn,
            i18n,
            services: shared.services,
            tools: shared.tools,
            host: Arc::new(Desk(self.clone())),
            settings: asm_general::path(),
            games: asm_gamepresets::config_file(),
        });
        let tray = match tray {
            Ok(t) => {
                let _ = self.tray.set(t.clone());
                t.start();
                Some(t)
            }
            Err(e) => {
                log::error!("tray unavailable: {e}");
                mainloop::post(window::closing_quits);
                None
            }
        };

        for event in received {
            match &event {
                Event::Status(s) => osd.on_wheel(osd::dac_wheel_level(s)),
                Event::Daemon { .. } => osd.on_wheel(None),
                Event::Settings => osd.refresh_settings(),
                _ => {}
            }
            let Some(tray) = &tray else { continue };
            match event {
                Event::Status(s) => tray.on_status(s),
                Event::Daemon { running: true } => tray.fetch_status(),
                Event::Daemon { running: false } => {}
                Event::Panel => tray.register(),
                Event::ColorScheme => tray.on_color_scheme(),
                Event::Settings => tray.update_icon(),
                Event::GamePresets => tray.games.settings_changed(),
            }
        }
    }

    fn osd(self: &Arc<Self>, conn: &Connection, i18n: &Arc<I18n>) -> Arc<osd::Watcher> {
        let backend = self.backend.clone();
        let conn = conn.clone();
        let show = move |style: osd::Style, value| {
            // GNOME's own extension draws it where no window may float.
            let gnome = osd::gnome::is_gnome_session();
            let elsewhere = mainloop::ask({
                let style = style.clone();
                move || {
                    if osd::available() {
                        osd::pop(style, value);
                        return false;
                    }
                    !mainloop::window_active()
                }
            });
            if gnome && elsewhere == Some(true) {
                osd::gnome::show(&conn, &style, value);
            }
        };
        let palette = move || backend.theme_colors();
        Arc::new(osd::Watcher::new(i18n.clone(), &read_general(), palette, show))
    }

    /// A command from another launch.
    fn obey(self: &Arc<Self>, command: Command) {
        match command {
            Command::Show => self.open(None),
            Command::Alive => {}
            Command::Url(url) => {
                let app = self.clone();
                mainloop::post(move || app.import(&url));
            }
            Command::Restart => self.restart("asked to by the package upgrade"),
        }
    }

    fn open(self: &Arc<Self>, token: Option<String>) {
        let app = self.clone();
        mainloop::post(move || window::open(&app.served, token.as_deref()));
    }

    /// Main thread only.
    fn prebuild(self: &Arc<Self>) {
        // With clips the page's work would start with it.
        if !window::is_built() && !self.stopping.load(Ordering::Relaxed) && !clips_enabled() {
            window::build(&self.served);
            log::info!("Main window prebuilt");
        }
    }

    /// Opens the window with an `arctis-asm://` link to import: kept for a
    /// page still loading, and announced to one that is there. Main thread
    /// only.
    fn import(self: &Arc<Self>, url: &str) {
        self.backend.set_pending_import(url);
        window::open(&self.served, None);
        let event = Value::Dict(dict! {"url" => url});
        self.later(Duration::from_millis(300), |a| {
            let backend = a.backend.clone();
            std::thread::spawn(move || backend.publish("import_url", event));
        });
    }

    fn follow_upgrades(&self) {
        loop {
            std::thread::sleep(UPGRADE_CHECK);
            if let Some(version) = self.program.upgraded(&ExecRunner) {
                self.restart(&format!("upgraded to {version}"));
            }
        }
    }

    /// Returns only when it fails.
    fn restart(&self, reason: &str) {
        log::info!("{reason} — restarting on the new code");
        if let Some(l) = &self.listener {
            l.close();
        }
        log::error!("Could not restart the GUI in place: {}", self.program.restart());
    }

    /// Ends the GUI, after ASM's services if they are to stop too.
    fn exit(self: &Arc<Self>, stop_services: bool) {
        if self.stopping.swap(true, Ordering::Relaxed) {
            return;
        }
        match self.tray.get().cloned().filter(|_| stop_services) {
            Some(tray) => drop(std::thread::spawn(move || {
                tray.stop_services();
                mainloop::quit();
            })),
            None => mainloop::quit(),
        }
    }
}

/// The app as the tray sees it.
struct Desk(Arc<App>);

impl Host for Desk {
    fn open_window(&self, token: Option<String>) {
        self.0.open(token);
    }
    fn exit(&self) {
        self.0.exit(true);
    }
    fn first_status(&self) {
        self.0.later(PREBUILD_AFTER_DEVICE, App::prebuild);
    }
    fn apply_profile(&self, name: &str) -> Result<(), String> {
        self.0.backend.call("home.profile_apply", Value::Dict(dict! {"name" => name})).map(drop)
    }

    fn apply_sonar_preset(&self, channel: &str, name: &str) -> Result<(), String> {
        apply_sonar_preset(self.0.backend.as_ref(), channel, name)
    }
    fn game_presets(&self) -> Vec<String> {
        game_presets(self.0.backend.as_ref())
    }
}

/// The names of the Game channel's presets.
fn game_presets(backend: &dyn Backend) -> Vec<String> {
    let presets = backend.call("equalizer.sonar.presets", Value::Dict(dict! {"channel" => "game"}));
    let presets = presets.inspect_err(|e| log::warn!("Could not list the Game presets: {e}"));
    let presets = presets.unwrap_or_default();
    let names = presets.as_list().unwrap_or_default().iter().filter_map(|p| p.get("name").as_str());
    names.map(str::to_string).collect()
}

/// Loads a preset and applies it, as the Equalizer page does.
fn apply_sonar_preset(backend: &dyn Backend, channel: &str, name: &str) -> Result<(), String> {
    let which = dict! {"channel" => channel, "name" => name};
    let preset = backend.call("equalizer.sonar.load", Value::Dict(which.clone()))?;
    if !preset.get("ok").truthy() {
        return Err(format!("Sonar preset '{name}' not found for channel '{channel}'"));
    }
    let level = |key| match preset.get("macros").get(key) {
        Value::Null => 0.0.into(),
        v => v.clone(),
    };
    let settings = dict! {
        "channel" => channel,
        "bands" => preset.get("bands").clone(),
        "basses" => level("basses"),
        "voix" => level("voix"),
        "aigus" => level("aigus"),
    };
    if !backend.call("equalizer.apply", Value::Dict(settings))?.truthy() {
        return Err("apply failed".into());
    }
    backend.publish("sonar_preset", Value::Dict(which));
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::collections::HashMap;
    use std::sync::Mutex;

    #[derive(Default)]
    struct Pages(Mutex<Vec<String>>);
    impl Backend for Pages {
        fn start(&self) -> std::io::Result<Served> {
            Err(std::io::ErrorKind::Unsupported.into())
        }
        fn set_start_page(&self, _: &str) {}
        fn call(&self, name: &str, args: Value) -> Result<Value, String> {
            self.0.lock().unwrap().push(format!("{name} {}", args.dumps()));
            Ok(match (name, args.get("name").as_str()) {
                ("equalizer.sonar.presets", _) => {
                    Value::loads(r#"[{"name": "Mine", "origin": "custom"}, {}, {"name": "Doom"}]"#).unwrap()
                }
                ("equalizer.sonar.load", Some("Doom")) => {
                    Value::loads(r#"{"ok": true, "bands": [1], "macros": {"voix": 2}}"#).unwrap()
                }
                ("equalizer.sonar.load", _) => Value::loads(r#"{"ok": false}"#).unwrap(),
                _ => (args.get("channel").as_str() == Some("game")).into(),
            })
        }
        fn publish(&self, event: &str, data: Value) {
            self.0.lock().unwrap().push(format!("event {event} {}", data.dumps()));
        }
        fn set_pending_import(&self, _: &str) {}
        fn theme_colors(&self) -> HashMap<String, String> {
            HashMap::new()
        }
    }

    #[test]
    fn lists_the_game_presets() {
        assert_eq!(game_presets(&Pages::default()), ["Mine", "Doom"]);
    }

    #[test]
    fn applies_a_sonar_preset() {
        let pages = Pages::default();
        apply_sonar_preset(&pages, "game", "Doom").unwrap();
        assert_eq!(
            *pages.0.lock().unwrap(),
            [
                r#"equalizer.sonar.load {"channel": "game", "name": "Doom"}"#,
                r#"equalizer.apply {"channel": "game", "bands": [1], "basses": 0.0, "voix": 2, "aigus": 0.0}"#,
                r#"event sonar_preset {"channel": "game", "name": "Doom"}"#,
            ]
        );
        assert!(apply_sonar_preset(&pages, "game", "none").unwrap_err().contains("not found"));
        assert_eq!(apply_sonar_preset(&pages, "chat", "Doom").unwrap_err(), "apply failed");
    }
}
