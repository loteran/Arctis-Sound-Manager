//! The running GUI on macOS: the menu bar's icon, the window built on demand,
//! the commands of later launches, upgrades and signals.

use crate::backend::{Backend, Served};
use crate::ipc::{Command, Listener};
use crate::launch::{Launch, apply_sonar_preset};
use crate::tray::{Host, Tray};
use crate::upgrade::Program;
use crate::{mainloop, menubar, window};
use asm_base::{ExecRunner, Value, dict, run};
use asm_macos::service;
use objc2::rc::Retained;
use objc2::runtime::{NSObject, ProtocolObject};
use objc2::{DefinedClass, MainThreadMarker, MainThreadOnly, define_class, msg_send};
use objc2_app_kit::{NSApplication, NSApplicationActivationPolicy, NSApplicationDelegate};
use objc2_foundation::{NSArray, NSNotification, NSObjectProtocol, NSURL};
use std::path::Path;
use std::sync::{Arc, OnceLock};
use std::time::{Duration, SystemTime};
use zbus::blocking::{Connection, MessageIterator, fdo::DBusProxy};

const DAEMON: &str = "name.giacomofurlan.ArctisManager.Next";
const DAEMON_PATH: &str = "/name/giacomofurlan/ArctisManager/Next";
const UPGRADE_CHECK: Duration = Duration::from_secs(60);
/// Between two looks at the settings files.
const FILE_CHECK: Duration = Duration::from_secs(1);
const RECONNECT: Duration = Duration::from_secs(10);

struct App {
    backend: Arc<dyn Backend>,
    served: Served,
    listener: Option<Arc<Listener>>,
    program: Program,
    tray: OnceLock<Arc<Tray>>,
}

define_class!(
    // SAFETY: NSObject has no rules for subclasses, and there is no Drop.
    #[unsafe(super(NSObject))]
    #[thread_kind = MainThreadOnly]
    #[ivars = Arc<App>]
    struct Delegate;

    unsafe impl NSObjectProtocol for Delegate {}

    unsafe impl NSApplicationDelegate for Delegate {
        /// Opened again from the Finder, Spotlight or `open`.
        #[unsafe(method(applicationShouldHandleReopen:hasVisibleWindows:))]
        fn reopened(&self, _app: &NSApplication, _visible: bool) -> bool {
            window::open(&self.ivars().served, self.mtm());
            false
        }

        #[unsafe(method(application:openURLs:))]
        fn open_urls(&self, _app: &NSApplication, urls: &NSArray<NSURL>) {
            for url in urls.iter().filter_map(|u| u.absoluteString()) {
                self.ivars().import(&url.to_string(), self.mtm());
            }
        }

        #[unsafe(method(applicationWillTerminate:))]
        fn will_terminate(&self, _: &NSNotification) {
            self.ivars().close();
        }
    }
);

/// Runs the GUI until "Exit" or a signal; does not return. This is the main
/// thread.
pub fn run(launch: Launch) {
    let Some(main) = MainThreadMarker::new() else { return log::error!("not on the main thread") };
    let signals = run::block_signals(&[libc::SIGTERM, libc::SIGINT]);
    std::thread::spawn(move || {
        signals.wait();
        mainloop::quit();
    });

    let app = Arc::new(App {
        backend: launch.backend,
        served: launch.served,
        listener: launch.listener,
        program: Program::current(),
        tray: OnceLock::new(),
    });
    let ns_app = NSApplication::sharedApplication(main);
    // In the menu bar only, also when not started from its bundle.
    ns_app.setActivationPolicy(NSApplicationActivationPolicy::Accessory);
    let delegate = Delegate::alloc(main).set_ivars(app.clone());
    // SAFETY: NSObject's init takes nothing.
    let delegate: Retained<Delegate> = unsafe { msg_send![super(delegate), init] };
    ns_app.setDelegate(Some(ProtocolObject::from_ref(&*delegate)));
    window::install_keys(main);

    let tray = Tray::new(Box::new(Desk(app.clone())));
    let _ = app.tray.set(tray.clone());
    menubar::install(tray.clone(), main);
    tray.update();

    if launch.start_daemon {
        // It outlives this program, and nothing else starts it unless "Start
        // at login" is on.
        std::thread::spawn(|| {
            if let Err(e) = service::start_daemon() {
                log::error!("could not start asm-daemon: {e}");
            }
        });
    }
    std::thread::spawn({
        let tray = tray.clone();
        move || follow_daemon(&tray)
    });
    std::thread::spawn({
        let app = app.clone();
        move || app.follow_files(&tray)
    });
    std::thread::spawn({
        let app = app.clone();
        move || app.follow_upgrades()
    });
    if let Some(listener) = app.listener.clone() {
        let app = app.clone();
        std::thread::spawn(move || listener.serve(|c| app.obey(c)));
    }
    app.backend.start_statistics();
    if let Err(e) = asm_gamepresets::Runner::system(launch.shared.tools).spawn() {
        log::warn!("Automatic game presets unavailable: {e}");
    }

    if !launch.url.is_empty() {
        app.import(&launch.url, main);
    } else if !launch.systray {
        window::open(&app.served, main);
    }
    ns_app.run();
}

/// Passes the daemon's status on to the tray, on a thread of its own.
fn follow_daemon(tray: &Tray) {
    loop {
        if let Err(e) = follow_daemon_once(tray) {
            log::warn!("cannot follow the daemon: {e}");
        }
        std::thread::sleep(RECONNECT);
    }
}

fn follow_daemon_once(tray: &Tray) -> zbus::Result<()> {
    let conn = Connection::session()?;
    let bus = DBusProxy::new(&conn)?;
    let messages = MessageIterator::from(&conn);
    for rule in [
        format!("type='signal',sender='org.freedesktop.DBus',member='NameOwnerChanged',arg0='{DAEMON}'"),
        format!("type='signal',interface='{DAEMON}.Status',member='StatusChanged'"),
    ] {
        bus.add_match_rule(rule.as_str().try_into()?)?;
    }
    // On another connection: the replies are not for the loop below.
    let asking = Connection::session()?;
    let fetch = || match call(&asking, "Status", "GetStatus", &()) {
        Ok(reply) => tray.on_status(status_of(&reply).unwrap_or_default()),
        Err(e) => log::debug!("GetStatus: {e}"),
    };
    fetch();
    for message in messages {
        let message = message?;
        let header = message.header();
        if message.message_type() != zbus::message::Type::Signal {
            continue;
        }
        match header.member().map(|m| m.as_str()) {
            Some("StatusChanged") => {
                if let Some(status) = status_of(&message) {
                    tray.on_status(status);
                }
            }
            Some("NameOwnerChanged") => match message.body().deserialize::<(&str, &str, &str)>() {
                Ok((DAEMON, _, "")) => tray.on_daemon_gone(),
                Ok((DAEMON, ..)) => fetch(),
                _ => {}
            },
            _ => {}
        }
    }
    Ok(())
}

fn call<B>(conn: &Connection, interface: &str, method: &str, body: &B) -> zbus::Result<zbus::Message>
where
    B: serde::Serialize + zbus::zvariant::DynamicType,
{
    let path = format!("{DAEMON_PATH}/{interface}");
    let interface = format!("{DAEMON}.{interface}");
    conn.call_method(Some(DAEMON), path.as_str(), Some(interface.as_str()), method, body)
}

fn status_of(message: &zbus::Message) -> Option<Value> {
    Value::loads(&message.body().deserialize::<String>().ok()?).ok()
}

/// When a file last changed, None while there is none.
fn changed(path: &Path) -> Option<SystemTime> {
    path.metadata().and_then(|m| m.modified()).ok()
}

impl App {
    /// Reacts to changes of the settings and of what the game presets do.
    fn follow_files(&self, tray: &Tray) {
        let lang = asm_base::assets::config_dir().join(".language");
        let looks = [vec![asm_general::path(), lang], vec![asm_gamepresets::state_file()]];
        let look = || looks.each_ref().map(|files| files.iter().map(|f| changed(f)).collect::<Vec<_>>());
        let mut seen = look();
        loop {
            std::thread::sleep(FILE_CHECK);
            let now = look();
            if now[0] != seen[0] {
                tray.update();
            }
            if now[1] != seen[1]
                && let Some(preset) = tray.on_games()
            {
                // For the Equalizer page.
                self.backend.publish("sonar_preset", dict! {"channel" => "game", "name" => preset}.into());
            }
            seen = now;
        }
    }

    /// A command from another launch.
    fn obey(self: &Arc<Self>, command: Command) {
        let app = self.clone();
        match command {
            Command::Show => mainloop::post(move |main| window::open(&app.served, main)),
            Command::Alive => {}
            Command::Url(url) => mainloop::post(move |main| app.import(&url, main)),
            Command::Restart => self.restart("asked to by the package upgrade"),
        }
    }

    /// Opens the window with an `arctis-asm://` link to import: kept for a
    /// page still loading, and announced to one that is there.
    fn import(self: &Arc<Self>, url: &str, main: MainThreadMarker) {
        self.backend.set_pending_import(url);
        window::open(&self.served, main);
        let (app, event) = (self.clone(), dict! {"url" => url});
        mainloop::later(Duration::from_millis(300), move |_| {
            std::thread::spawn(move || app.backend.publish("import_url", event.into()));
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
        log::info!("Restarting: {reason}");
        self.close();
        let e = self.program.restart(None);
        eprintln!("asm-gui: could not restart: {e}");
    }

    fn close(&self) {
        if let Some(l) = &self.listener {
            l.close();
        }
    }
}

/// The app as the tray sees it.
struct Desk(Arc<App>);

impl Host for Desk {
    fn open_window(&self) {
        self.0.obey(Command::Show);
    }
    fn exit(&self) {
        mainloop::quit();
    }
    fn apply_sonar_preset(&self, channel: &str, name: &str) -> Result<(), String> {
        apply_sonar_preset(self.0.backend.as_ref(), channel, name)
    }
    fn send_eq(&self, bands: &str) {
        let args = dict! {
            "iface" => "Settings", "method" => "SendEqCommand", "args" => vec![Value::from(bands)],
        };
        if let Err(e) = self.0.backend.call("dbus", args.into()) {
            log::error!("Error in send_eq_command: {e}");
        }
    }
    fn show(&self, title: String, tooltip: String) {
        mainloop::post(move |main| menubar::show(&title, &tooltip, main));
    }
}
