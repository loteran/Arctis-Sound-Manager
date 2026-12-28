//! Global shortcuts that switch a channel's device: the lists and keys of the
//! user, their dialog, and what a press does.

mod hyprland;
mod keymap;

use crate::cycle::{CHANNELS, resolve_devices};
use crate::{Answer, Call, Ctx, lock, store};
use asm_base::{Dict, Value, dict};
use asm_clips::{Action, Shortcuts, portal_trigger};
use hyprland::{Hyprland, Keys, Told};
use indexmap::IndexMap;
use std::collections::{BTreeMap, HashSet};
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex, OnceLock};

type Notify = Box<dyn Fn(&str) + Send + Sync>;

pub(crate) struct State {
    /// The desktop's, also the one of the clips.
    pub desktop: Arc<Shortcuts>,
    hyprland: OnceLock<Hyprland>,
    notify: OnceLock<Notify>,
    /// Channels that are being switched.
    switching: Mutex<HashSet<String>>,
    /// Keys were saved, and whether the desktop took them is still unknown.
    unconfirmed: AtomicBool,
    /// The dialog is to be opened by a page that has yet to load.
    asked: AtomicBool,
    /// One change of the keys at a time.
    applying: Mutex<()>,
}

impl Default for State {
    fn default() -> Self {
        State {
            desktop: Shortcuts::new(),
            hyprland: OnceLock::new(),
            notify: OnceLock::new(),
            switching: Mutex::default(),
            unconfirmed: AtomicBool::new(false),
            asked: AtomicBool::new(false),
            applying: Mutex::default(),
        }
    }
}

/// The devices to go through, and the key, of a channel.
#[derive(Clone, Debug, PartialEq)]
struct Entry {
    devices: Vec<String>,
    /// In Qt's portable text, "" for none.
    key: String,
    /// Bound in Hyprland rather than through the portal.
    hyprland: bool,
}

type Config = IndexMap<String, Entry>;

fn text(key: &str) -> String {
    let find = |s: &asm_i18n::Strings| s.get("ui").and_then(|ui| ui.get(key)).cloned();
    let (_, strings) = asm_i18n::load(&asm_i18n::current_lang());
    find(&strings).or_else(|| find(&asm_i18n::english())).unwrap_or_else(|| key.into())
}

fn name_of(channel: &str) -> String {
    text(if channel == "micro" { "mic" } else { channel })
}

fn action_id(channel: &str) -> String {
    format!("cycle-{channel}")
}

/// An entry as the page or the file has it, whatever its devices are.
fn parse(entry: &Value) -> Option<Entry> {
    let key = match entry.get("key") {
        Value::Null => "",
        v => v.as_str()?,
    };
    let devices = entry.get("devices").as_list()?.iter().map(|d| d.as_str().map(String::from));
    let hyprland = *entry.get("hyprland") == Value::Bool(true) && !key.is_empty();
    Some(Entry { devices: devices.collect::<Option<_>>()?, key: key.into(), hyprland })
}

/// Whether there is something to switch between. The headset is "", which the
/// microphone and the Output channel do not have.
fn is_valid(channel: &str, entry: &Entry) -> bool {
    let different: HashSet<_> = entry.devices.iter().collect();
    let named = !["micro", "output"].contains(&channel) || !entry.devices.iter().any(String::is_empty);
    CHANNELS.contains(&channel) && different.len() >= 2 && different.len() == entry.devices.len() && named
}

fn to_value(config: &Config) -> Value {
    let entry = |e: &Entry| {
        let mut d = dict! {"devices" => e.devices.clone(), "key" => &e.key};
        if e.hyprland {
            d.insert("hyprland".into(), true.into());
        }
        Value::Dict(d)
    };
    Value::Dict(config.iter().map(|(ch, e)| (ch.clone(), entry(e))).collect())
}

impl Ctx {
    fn shortcuts_file(&self) -> PathBuf {
        self.config.join("device_shortcuts.json")
    }

    fn load_shortcuts(&self) -> Config {
        let saved = store::read_dict(&self.shortcuts_file()).unwrap_or_default();
        let entries = saved.iter().filter_map(|(ch, v)| Some((ch.clone(), parse(v)?)));
        entries.filter(|(ch, e)| is_valid(ch, e)).collect()
    }

    /// Switches a channel as its list in the settings says; the new device's
    /// label.
    pub fn cycle_configured(&self, channel: &str) -> Result<String, String> {
        let config = self.load_shortcuts();
        let entry = config.get(channel);
        let entry = entry.ok_or_else(|| {
            format!("choose devices for {channel} in Settings → Device shortcuts first")
        })?;
        self.cycle_device(channel, &entry.devices)
    }

    /// Takes the keys, for as long as this process runs. `notify` shows the
    /// user a text.
    pub fn start_shortcuts(self: &Arc<Self>, notify: Notify) {
        if self.mac || self.shortcuts.notify.set(notify).is_err() {
            return;
        }
        let me = Arc::downgrade(self);
        self.shortcuts.desktop.on_change(move || {
            if let Some(ctx) = me.upgrade() {
                ctx.keys_changed();
            }
        });
        if let Some(path) = hyprland::socket_path(&self.which) {
            let me = Arc::downgrade(self);
            let tell = move |told| {
                let Some(ctx) = me.upgrade() else { return };
                match told {
                    Told::Pressed(channel) => drop(std::thread::spawn(move || ctx.switch(&channel))),
                    Told::Busy(key) => ctx.notify(&text("device_cycle_hyprland_busy").replace("{0}", &key)),
                    Told::Failed => ctx.notify(&text("device_cycle_hyprland_error")),
                    Told::Changed => ctx.keys_changed(),
                }
            };
            match Hyprland::start(path, self.tools.runner.clone(), tell) {
                Ok(h) => drop(self.shortcuts.hyprland.set(h)),
                Err(e) => log::warn!("no shortcuts in Hyprland: {e}"),
            }
        }
        self.apply_shortcuts(false);
    }

    /// Gives back the keys that would outlive this process; the portal does
    /// that with its own.
    pub fn stop_shortcuts(&self) {
        if let Some(h) = self.shortcuts.hyprland.get() {
            h.apply(Keys::new(), false);
        }
    }

    fn apply_shortcuts(self: &Arc<Self>, retry: bool) {
        let _one = lock(&self.shortcuts.applying);
        let hyprland = self.shortcuts.hyprland.get();
        let (mut direct, mut actions) = (Keys::new(), Vec::new());
        for (channel, entry) in self.load_shortcuts() {
            let trigger = portal_trigger(&entry.key);
            if trigger.is_empty() {
                continue;
            }
            if entry.hyprland && hyprland.is_some() {
                direct.insert(channel, entry.key);
                continue;
            }
            let me = Arc::downgrade(self);
            actions.push(Action {
                id: action_id(&channel),
                description: text("device_cycle_action").replace("{0}", &name_of(&channel)),
                trigger,
                run: Arc::new(move || {
                    me.upgrade().inspect(|ctx| ctx.switch(&channel));
                }),
            });
        }
        if let Some(h) = hyprland {
            h.apply(direct, retry);
        }
        self.shortcuts.unconfirmed.store(retry && !actions.is_empty(), Ordering::Relaxed);
        self.shortcuts.desktop.set(actions, retry);
    }

    fn notify(&self, message: &str) {
        if let Some(show) = self.shortcuts.notify.get() {
            show(message);
        }
    }

    /// A key was pressed.
    fn switch(&self, channel: &str) {
        if !lock(&self.shortcuts.switching).insert(channel.into()) {
            return;
        }
        let message = self.cycle_configured(channel).unwrap_or_else(|e| e);
        lock(&self.shortcuts.switching).remove(channel);
        self.outputs_changed();
        self.notify(&format!("{} · {message}", name_of(channel)));
    }

    /// Channel -> the key in use, in the desktop's words.
    fn shortcut_keys(&self) -> BTreeMap<String, String> {
        let bound = |ch: &str| Some((ch.to_string(), self.shortcuts.desktop.trigger(&action_id(ch))));
        let mut keys: BTreeMap<_, _> = CHANNELS.iter().filter_map(|ch| bound(ch)).collect();
        keys.retain(|_, key| !key.is_empty());
        keys.extend(self.shortcuts.hyprland.get().map(Hyprland::active).unwrap_or_default());
        keys
    }

    fn shortcut_view(&self) -> Dict {
        let keys = self.shortcut_keys().into_iter().map(|(ch, key)| (ch, key.into()));
        dict! {"triggers" => Value::Dict(keys.collect()), "configurable" => self.shortcuts.desktop.available()}
    }

    fn keys_changed(&self) {
        self.hub.publish("shortcuts", self.shortcut_view());
        if self.shortcuts.unconfirmed.swap(false, Ordering::Relaxed) {
            let keys = self.shortcut_keys();
            let wanted = self.load_shortcuts();
            if wanted.iter().any(|(ch, e)| !e.key.is_empty() && !e.hyprland && !keys.contains_key(ch)) {
                self.notify(&text("device_cycle_fallback"));
            }
        }
    }

    /// Opens the dialog, in a page that is there or in the next one.
    pub fn ask_for_shortcuts(&self) {
        self.shortcuts.asked.store(true, Ordering::Relaxed);
        self.hub.publish("edit_shortcuts", Value::Null);
    }

    /// What is wrong with a new configuration: the channel, and a text.
    fn shortcuts_refusal(&self, config: &Config) -> Option<(String, String)> {
        let saved = self.load_shortcuts();
        let clip = self.shortcuts.desktop.clip_trigger();
        let mut assigned: IndexMap<String, String> = IndexMap::new();
        for (channel, entry) in config {
            let trigger = portal_trigger(&entry.key);
            let before = saved.get(channel);
            let duplicate = |of: &str| {
                text("device_cycle_duplicate").replace("{0}", &entry.key).replace("{1}", of)
            };
            // Clips may have been turned on later, and the desktop has given
            // one of the two another key: only a new conflict counts.
            let new = before.is_none_or(|b| portal_trigger(&b.key) != trigger || (entry.hyprland && !b.hyprland));
            let error = if !is_valid(channel, entry) {
                text("device_cycle_pair")
            } else if !entry.key.is_empty() && trigger.is_empty() {
                text("device_cycle_invalid")
            } else if !trigger.is_empty() && clip.as_ref() == Some(&trigger) && new {
                duplicate(&text("clips_save"))
            } else if let Some(other) = assigned.get(&trigger) {
                duplicate(other)
            } else {
                if !trigger.is_empty() {
                    assigned.insert(trigger, name_of(channel));
                }
                continue;
            };
            return Some((channel.clone(), error));
        }
        let direct = config.iter().filter(|(_, e)| e.hyprland).map(|(ch, e)| (ch.clone(), e.key.clone()));
        let direct: Keys = direct.collect();
        let (channel, busy) = self.shortcuts.hyprland.get()?.check(&direct)?;
        let error = match busy {
            true => text("device_cycle_hyprland_busy").replace("{0}", &direct[&channel]),
            false => text("device_cycle_hyprland_error"),
        };
        Some((channel, error))
    }
}

/// `{config, triggers, configurable, hyprland}`
fn get(ctx: &Arc<Ctx>, _: &Value) -> Answer {
    let mut view = ctx.shortcut_view();
    view.insert("config".into(), to_value(&ctx.load_shortcuts()));
    view.insert("hyprland".into(), ctx.shortcuts.hyprland.get().is_some().into());
    Ok(view.into())
}

/// `{channel, devices}` -> the devices there are, and the ones given by the
/// names they have now: `{available: [{id, label}], chosen}`
fn options(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let channel = a.get("channel").as_str().filter(|c| CHANNELS.contains(c)).ok_or("unknown channel")?;
    let chosen = a.get("devices").as_list().unwrap_or_default().iter();
    let chosen: Vec<String> = chosen.filter_map(|d| d.as_str().map(String::from)).collect();
    let available = ctx.cycle_options(channel)?;
    let chosen = resolve_devices(channel, &chosen, &available);
    let device = |d: &crate::outputs::Device| dict! {"id" => &d.id, "label" => &d.label};
    let available: Vec<Dict> = available.iter().map(device).collect();
    Ok(dict! {"available" => available, "chosen" => chosen}.into())
}

/// `{config}` -> `{ok}`, or `{ok: false, channel, error}`
fn save(ctx: &Arc<Ctx>, a: &Value) -> Answer {
    let mut config = Config::new();
    for (channel, entry) in a.get("config").as_dict().ok_or("no configuration")? {
        let mut entry = parse(entry).ok_or("not a list of devices and a key")?;
        // Two card profiles of the same connector are one device, also on a
        // tab that was not opened.
        if channel != "micro" {
            let available = ctx.cycle_options(channel).unwrap_or_default();
            entry.devices = resolve_devices(channel, &entry.devices, &available);
        }
        config.insert(channel.clone(), entry);
    }
    let refused = ctx.shortcuts_refusal(&config);
    if let Some((channel, error)) = refused {
        return Ok(dict! {"ok" => false, "channel" => channel, "error" => error}.into());
    }
    if let Err(e) = store::write(&ctx.shortcuts_file(), &store::dumps_indented(&to_value(&config))) {
        log::warn!("could not save the device shortcuts: {e}");
        return Ok(dict! {"ok" => false, "error" => text("device_cycle_save_error")}.into());
    }
    // Without a tray there is nobody to press them for.
    if ctx.shortcuts.notify.get().is_some() {
        ctx.apply_shortcuts(true);
    }
    Ok(dict! {"ok" => true}.into())
}

/// Opens the desktop's own dialog; false when it has none.
fn configure(ctx: &Arc<Ctx>, _: &Value) -> Answer {
    Ok(ctx.shortcuts.desktop.configure().into())
}

/// Whether the dialog was asked for; tells it once.
fn asked(ctx: &Arc<Ctx>, _: &Value) -> Answer {
    Ok(ctx.shortcuts.asked.swap(false, Ordering::Relaxed).into())
}

pub(crate) const CALLS: &[Call] = &[
    Call::plain("shortcuts.get", get),
    Call::with_args("shortcuts.options", options),
    Call::with_args("shortcuts.save", save),
    Call::plain("shortcuts.configure", configure),
    Call::plain("shortcuts.asked", asked),
];

#[cfg(test)]
mod tests;
