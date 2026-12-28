//! The daemon on the session bus: the interfaces the GUI, the Plasma widget,
//! the GNOME extension and asm-cli talk to.
//!
//! Calls are answered here rather than by zbus' object server: that one runs
//! them one after the other, and a repair takes long enough for everybody
//! else's calls to time out. It would also show interfaces of its own.

mod api;
mod settings;
#[cfg(test)]
mod tests;

pub use api::BUS_NAME;

use api::{Failure, OBJECTS, Reply, SIGNAL_HEALTH, SIGNAL_STATUS, STATUS};
use asm_base::{Dict, Value, dict};
use asm_device::Engine;
use asm_general::Settings;
use asm_oled::GeoResult;
use std::sync::Arc;
use std::time::Duration;
use zbus::blocking::{Connection, MessageIterator};
use zbus::fdo::{RequestNameFlags, RequestNameReply};
use zbus::message::{Flags, Message, Type};

/// How often the health report is looked at for changes.
const HEALTH_INTERVAL: Duration = Duration::from_secs(1);

/// The daemon behind the interfaces. Calls come on threads of their own.
pub trait Daemon: Send + Sync {
    fn general(&self) -> &Settings;
    /// The attached headset.
    fn engine(&self) -> Option<Arc<Engine>>;
    /// Every plugged-in headset, `{id, name}`.
    fn connected(&self) -> Vec<Dict>;
    fn status_json(&self) -> String;
    /// The nodes of the headset, or of what generic mode uses: the output,
    /// Chat's, the microphone.
    fn physical_nodes(&self) -> Option<[String; 3]>;
    /// False without a display.
    fn show_splash(&self) -> bool;
    /// The entries of one of the lists of audio devices.
    fn list_options(&self, list: &str) -> Vec<Dict>;
    fn geocode(&self, city: &str) -> Option<GeoResult>;
    /// Puts a general setting that was just saved into effect.
    fn setting_changed(&self, name: &str, value: &Value);
    /// Keeps the Output channel, which follows no setting, on `device`.
    fn restore_automatic_output(&self, device: &str);

    fn reload_configs(&self);
    fn apply_channel_outputs(&self);
    fn recreate_loopbacks(&self);
    fn recreate_game_media(&self);
    fn recreate_single(&self, channel: &str);
    fn reset_filter_chain_safe_mode(&self);
    fn apply_spatial_audio(&self);
    fn regenerate_hesuvi(&self) -> bool;
    /// The ChatMix balance as JSON, "{}" while it is unknown.
    fn chat_mix_json(&self) -> String;
    /// The user is about to see [`Daemon::health_json`].
    fn health_seen(&self);
    fn health_json(&self) -> String;
    fn repair_audio(&self) -> String;
    /// What the behaviour watch knows, as JSON.
    fn watch_summary(&self) -> String;
    /// The state of the soft EQ of macOS, after taking over changed settings
    /// if `reload`.
    fn soft_eq(&self, _reload: bool) -> Dict {
        dict! {"available" => false}
    }
    /// What this process runs, for the GUI to know it from before an update.
    fn runtime(&self) -> Option<Dict> {
        None
    }
}

/// Lasts as long as the daemon is on the bus.
pub struct Service(Connection);

impl Service {
    /// Emits StatusChanged.
    pub fn status_changed(&self, payload: &str) {
        self.emit(SIGNAL_STATUS, payload);
    }

    fn emit(&self, signal: &str, payload: &str) {
        if let Err(e) = self.0.emit_signal(None::<&str>, STATUS.path, STATUS.interface, signal, &payload) {
            log::debug!("D-Bus: {signal} not sent: {e}");
        }
    }
}

/// Answers on the session bus as `name`.
pub fn serve(daemon: Arc<dyn Daemon>, name: &str) -> Result<Arc<Service>, String> {
    let bus = Connection::session().map_err(|e| format!("no session bus: {e}"))?;
    let service = serve_on(bus.clone(), daemon);
    match bus.request_name_with_flags(name, RequestNameFlags::DoNotQueue.into()) {
        Ok(RequestNameReply::PrimaryOwner) => Ok(service),
        Ok(_) | Err(zbus::Error::NameTaken) => Err(format!("bus name {name} is already taken")),
        Err(e) => Err(e.to_string()),
    }
}

fn thread(name: &str, f: impl FnOnce() + Send + 'static) {
    if let Err(e) = std::thread::Builder::new().name(name.into()).spawn(f) {
        log::error!("D-Bus: no thread for {name}: {e}");
    }
}

fn serve_on(bus: Connection, daemon: Arc<dyn Daemon>) -> Arc<Service> {
    let calls = MessageIterator::from(&bus);
    let service = Arc::new(Service(bus.clone()));
    let d = daemon.clone();
    thread("D-Bus calls", move || {
        for m in calls.map_while(Result::ok).filter(|m| m.message_type() == Type::MethodCall) {
            let (bus, d) = (bus.clone(), d.clone());
            thread("D-Bus call", move || answer(&bus, &d, &m));
        }
        log::warn!("The session bus is gone");
    });
    let s = service.clone();
    let mut last = daemon.health_json();
    thread("health", move || {
        loop {
            std::thread::sleep(HEALTH_INTERVAL);
            let now = daemon.health_json();
            if now != last {
                s.emit(SIGNAL_HEALTH, &now);
                last = now;
            }
        }
    });
    service
}

/// Answers a call if it panics, too: the caller would wait for nothing.
struct Answer<'a>(&'a Connection, &'a Message, bool);

impl Answer<'_> {
    fn send(mut self, result: Result<Reply, Failure>) {
        self.2 = true;
        let header = self.1.header();
        if header.primary().flags().contains(Flags::NoReplyExpected) {
            return;
        }
        let sent = match result {
            Ok(Reply::Text(t)) => self.0.reply(&header, &t),
            Ok(Reply::Flag(b)) => self.0.reply(&header, &b),
            Ok(Reply::Nothing) => self.0.reply(&header, &()),
            Err(Failure { name, message }) => self.0.reply_error(&header, name, &message),
        };
        if let Err(e) = sent {
            log::debug!("D-Bus: reply not sent: {e}");
        }
    }
}

impl Drop for Answer<'_> {
    fn drop(&mut self) {
        if !self.2 {
            let failed = Failure { name: "org.freedesktop.DBus.Error.Failed", message: "internal error".into() };
            Answer(self.0, self.1, true).send(Err(failed));
        }
    }
}

fn answer(bus: &Connection, daemon: &Arc<dyn Daemon>, m: &Message) {
    let answer = Answer(bus, m, false);
    answer.send(api::call(daemon, &OBJECTS, m));
}
