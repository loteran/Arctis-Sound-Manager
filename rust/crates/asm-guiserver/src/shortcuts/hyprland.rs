//! Shortcuts bound in Hyprland itself, for those who ask for it: its Lua
//! interface, no change of its configuration and no program per key press.

use super::keymap;
use crate::cycle::CHANNELS;
use crate::lock;
use asm_base::{Cmd, Runner, Value};
use asm_clips::portal_trigger;
use indexmap::IndexMap;
use std::collections::{BTreeSet, HashSet};
use std::fs::File;
use std::io::{BufRead, BufReader};
use std::os::unix::net::UnixStream;
use std::path::{Path, PathBuf};
use std::sync::mpsc::{Receiver, RecvTimeoutError, Sender, channel};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

const DESCRIPTION: &str = "Arctis Sound Manager / cycle-";
const EVENT: &str = "asm-cycle-";
const DISPATCHER: &str = "HL.Dispatcher(event)";
const MODIFIERS: [(&str, i64); 4] = [("SHIFT", 1), ("CTRL", 4), ("ALT", 8), ("LOGO", 64)];
const MAX_RETRIES: u32 = 5;

/// Channel -> key, in Qt's portable text.
pub(super) type Keys = IndexMap<String, String>;

/// Hyprland's event socket.
pub(super) fn socket_path(which: &asm_svc::Which) -> Option<PathBuf> {
    let var = |name| std::env::var(name).ok().filter(|v| !v.is_empty());
    let instance = var("HYPRLAND_INSTANCE_SIGNATURE")?;
    let plain = instance.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'_' || b == b'-');
    let path = Path::new(&var("XDG_RUNTIME_DIR")?).join("hypr").join(&instance).join(".socket2.sock");
    use std::os::unix::fs::FileTypeExt;
    let socket = path.metadata().is_ok_and(|m| m.file_type().is_socket());
    (plain && socket && which("hyprctl").is_some()).then_some(path)
}

/// The code of a key of the function row, which `F16` and `XF86Launch7` can
/// both name.
fn code_of(symbol: &str) -> Option<u32> {
    let number = |prefix| symbol.strip_prefix(prefix).and_then(|n: &str| n.parse::<u32>().ok());
    Some(match (number("f"), number("xf86launch"), symbol) {
        (Some(n @ 1..=10), ..) => 66 + n,
        (Some(11), ..) => 95,
        (Some(12), ..) => 96,
        (Some(n @ 13..=24), ..) => 178 + n,
        (_, Some(n @ 5..=9), _) => 187 + n,
        (.., "xf86tools") => 191,
        (.., "xf86audiomicmute") => 198,
        (.., "xf86touchpadtoggle") => 199,
        (.., "xf86touchpadon") => 200,
        (.., "xf86touchpadoff") => 201,
        _ => return None,
    })
}

struct Chord {
    /// As Hyprland's Lua has it.
    text: String,
    modifiers: i64,
    /// In lower case.
    symbol: String,
}

impl Chord {
    /// Only what [`portal_trigger`] makes ever gets into Lua code.
    fn new(key: &str) -> Result<Chord, String> {
        let trigger = portal_trigger(key);
        let mut parts: Vec<&str> = trigger.split('+').collect();
        let symbol = parts.pop().filter(|s| !s.is_empty()).ok_or("invalid shortcut")?;
        let mask = |m: &&str| MODIFIERS.iter().find(|(name, _)| name == m).map(|(_, bit)| *bit);
        let modifiers = parts.iter().map(mask).sum::<Option<i64>>().ok_or("invalid modifier")?;
        let lower = symbol.to_lowercase();
        let native = match code_of(&lower) {
            Some(code) if code >= 191 && symbol.starts_with('F') => format!("code:{code}"),
            _ => symbol.into(),
        };
        let names = parts.iter().map(|m| if *m == "LOGO" { "SUPER" } else { m });
        let text = names.chain([native.as_str()]).collect::<Vec<_>>().join(" + ");
        Ok(Chord { text, modifiers, symbol: lower })
    }
}

/// The channels whose key Hyprland, or another channel, may use already.
fn conflicts(
    keys: &Keys, binds: &[Value], keyboards: impl FnOnce() -> Result<Value, String>,
) -> Result<Vec<String>, String> {
    let ours = |b: &&Value| {
        let channel = b.get("description").as_str().and_then(|d| d.strip_prefix(DESCRIPTION));
        channel.is_some_and(|c| CHANNELS.contains(&c)) && b.get("dispatcher").as_str() == Some(DISPATCHER)
    };
    let binds: Vec<&Value> = binds.iter().filter(|b| !ours(b)).collect();
    let code = |b: &Value| b.get("keycode").as_i64().and_then(|c| u32::try_from(c).ok()).filter(|c| *c != 0);
    let chords: Vec<_> = keys.iter().map(|(ch, key)| Ok((ch, Chord::new(key)?))).collect::<Result<_, String>>()?;
    let codes: BTreeSet<u32> = binds.iter().filter_map(|b| code(b)).collect();
    let function_row = |c: &Chord| c.symbol.starts_with('f') && code_of(&c.symbol).is_some();
    let symbols = if !codes.is_empty() && !chords.iter().all(|(_, c)| function_row(c)) {
        // What a code such as 29 types depends on the layout.
        keymap::symbols(&codes, &keyboards()?)?
    } else {
        HashSet::new()
    };

    /// A key by its code, else by its name.
    #[derive(PartialEq, Eq, Hash)]
    enum Key {
        Code(u32),
        Symbol(String),
    }
    let by_symbol = |s: &str| code_of(s).map_or_else(|| Key::Symbol(s.into()), Key::Code);
    let taken = |chord: &Chord, bind: &Value| {
        let same = match code(bind) {
            Some(c) => by_symbol(&chord.symbol) == Key::Code(c) || symbols.contains(&(c, chord.symbol.clone())),
            None => {
                let name = bind.get("key").as_str().filter(|k| !k.is_empty());
                name.is_some_and(|k| by_symbol(&chord.symbol) == by_symbol(&keymap::canonical(k)))
            }
        };
        // Hyprland 0.57 does not list ignore_mods, with which the binding
        // takes the key with any modifier.
        let ignores = match bind.get("ignoreMods") {
            Value::Null => bind.get("ignore_mods"),
            v => v,
        };
        same && (bind.get("modmask").as_i64() == Some(chord.modifiers) || *ignores != Value::Bool(false))
    };
    let mut seen = HashSet::new();
    let mut out = Vec::new();
    for (channel, chord) in &chords {
        let new = seen.insert((chord.modifiers, by_symbol(&chord.symbol)));
        if !new || binds.iter().any(|b| taken(chord, b)) {
            out.push(channel.to_string());
        }
    }
    Ok(out)
}

fn is_bind(b: &Value) -> bool {
    b.get("modmask").as_i64().is_some()
        && b.get("key").as_str().is_some()
        && b.get("keycode").as_i64().is_some()
        && (b.get("description").is_null() || b.get("description").as_str().is_some())
}

/// `hyprctl`
#[derive(Clone)]
struct Ctl(Arc<dyn Runner>);

impl Ctl {
    fn run(&self, args: &[&str]) -> Result<String, String> {
        let argv: Vec<&str> = std::iter::once("hyprctl").chain(args.iter().copied()).collect();
        let out = self.0.run(&Cmd::new(&argv).timeout(1.5)).map_err(|e| format!("hyprctl: {e:?}"))?;
        if out.code != 0 {
            return Err(format!("hyprctl ended with {}", out.code));
        }
        Ok(String::from_utf8_lossy(&out.stdout).trim().to_string())
    }

    fn json(&self, what: &str) -> Result<Value, String> {
        Value::loads(&self.run(&["-j", what])?).map_err(|e| format!("hyprctl {what}: {e}"))
    }

    fn binds(&self) -> Result<Vec<Value>, String> {
        let all = self.json("binds")?;
        let all = all.as_list().filter(|b| b.iter().all(is_bind));
        all.map(|b| b.to_vec()).ok_or_else(|| "cannot check the existing bindings".into())
    }

    fn conflicts(&self, keys: &Keys) -> Result<Vec<String>, String> {
        conflicts(keys, &self.binds()?, || Ok(self.json("devices")?.get("keyboards").clone()))
    }

    /// Replaces ASM's bindings, each by its handle: `hl.unbind` would remove
    /// the user's for the same key too.
    fn replace(&self, keys: &Keys) -> Result<(), String> {
        let mut code = vec![
            "for _,v in pairs(_G.__asm_cycles or {}) do pcall(function() v:remove() end) end".to_string(),
            "_G.__asm_cycles = {}".into(),
        ];
        for (channel, key) in keys {
            if !CHANNELS.contains(&channel.as_str()) {
                return Err("invalid channel".into());
            }
            let chord = Chord::new(key)?.text;
            code.push(format!(
                "_G.__asm_cycles.{channel} = hl.bind(\"{chord}\", hl.dsp.event(\"{EVENT}{channel}\"), \
                 {{description=\"{DESCRIPTION}{channel}\"}})"
            ));
        }
        match self.run(&["eval", &code.join("; ")])?.as_str() {
            "ok" => Ok(()),
            _ => Err("Hyprland did not accept the Lua bindings".into()),
        }
    }
}

/// What the shortcuts are told.
pub(super) enum Told {
    Pressed(String),
    /// These keys are in use, for channels that wanted them.
    Busy(String),
    Failed,
    /// The keys in use changed.
    Changed,
}

enum Order {
    Apply { keys: Keys, again: bool, done: Sender<()> },
    /// From the connection of this number.
    Line(u64, String),
    Lost(u64),
}

/// The bindings, kept up by a thread.
pub(super) struct Hyprland {
    ctl: Ctl,
    orders: Mutex<Sender<Order>>,
    active: Arc<Mutex<Keys>>,
}

impl Hyprland {
    pub fn start(
        path: PathBuf, runner: Arc<dyn Runner>, tell: impl Fn(Told) + Send + 'static,
    ) -> std::io::Result<Hyprland> {
        let (orders, received) = channel();
        let active = Arc::<Mutex<Keys>>::default();
        let ctl = Ctl(runner);
        let keeper = Keeper {
            ctl: ctl.clone(),
            marker: path.with_file_name("asm-device-shortcuts.lock"),
            path,
            tell: Box::new(tell),
            orders: orders.clone(),
            active: active.clone(),
            wanted: Keys::new(),
            owned: None,
            socket: None,
            connections: 0,
            failures: 0,
            retry: None,
        };
        std::thread::Builder::new().name("hyprland".into()).spawn(move || keeper.run(received))?;
        Ok(Hyprland { ctl, orders: Mutex::new(orders), active })
    }

    /// Binds these keys, and no others; returns when that was tried.
    pub fn apply(&self, keys: Keys, again: bool) {
        let (done, wait) = channel();
        let _ = lock(&self.orders).send(Order::Apply { keys, again, done });
        let _ = wait.recv();
    }

    /// Channel -> key, of the bindings there are.
    pub fn active(&self) -> Keys {
        lock(&self.active).clone()
    }

    /// The first of these keys that cannot be had: its channel, and whether
    /// that is because something else has it.
    pub fn check(&self, keys: &Keys) -> Option<(String, bool)> {
        let (first, _) = keys.first()?;
        let conflict = self.ctl.conflicts(keys).and_then(|c| match c.into_iter().next() {
            Some(channel) => Ok(Some(channel)),
            None if self.ctl.run(&["eval", "assert(hl.bind and hl.dsp.event)"])? == "ok" => Ok(None),
            None => Err("no Lua interface".into()),
        });
        match conflict {
            Ok(channel) => channel.map(|c| (c, true)),
            Err(e) => {
                log::warn!("Hyprland shortcuts: {e}");
                Some((first.clone(), false))
            }
        }
    }
}

/// The thread's state.
struct Keeper {
    ctl: Ctl,
    path: PathBuf,
    /// Locked by the ASM that has bindings. It is there until they are
    /// removed, for the next ASM to do that after a crash.
    marker: PathBuf,
    tell: Box<dyn Fn(Told) + Send>,
    orders: Sender<Order>,
    active: Arc<Mutex<Keys>>,
    wanted: Keys,
    owned: Option<File>,
    socket: Option<UnixStream>,
    connections: u64,
    failures: u32,
    retry: Option<Instant>,
}

impl Keeper {
    fn run(mut self, orders: Receiver<Order>) {
        loop {
            // It is never the last: this thread has a sender too.
            let wait = self.retry.map_or(Duration::from_secs(3600), |t| t.saturating_duration_since(Instant::now()));
            match orders.recv_timeout(wait) {
                Ok(Order::Apply { keys, again, done }) => {
                    self.apply(keys, again);
                    let _ = done.send(());
                }
                Ok(Order::Line(n, line)) if n == self.connections => self.on_event(&line),
                Ok(Order::Lost(n)) if n == self.connections => self.lost(),
                Ok(_) => {}
                Err(RecvTimeoutError::Timeout) if self.retry.is_some_and(|t| t <= Instant::now()) => self.restore(),
                Err(RecvTimeoutError::Timeout) => {}
                Err(RecvTimeoutError::Disconnected) => return,
            }
        }
    }

    fn apply(&mut self, keys: Keys, again: bool) {
        if keys.is_empty() {
            if self.owned.is_none() && self.marker.exists() {
                let _ = self.own();
            }
            return self.stop();
        }
        if self.wanted == keys && !again && self.failures == 0 {
            return;
        }
        self.wanted = keys;
        self.failures = 0;
        self.restore();
    }

    fn own(&mut self) -> Result<(), String> {
        if self.owned.is_none() {
            let file = File::create(&self.marker).map_err(|e| format!("{}: {e}", self.marker.display()))?;
            file.try_lock().map_err(|_| "another ASM has the shortcuts")?;
            self.owned = Some(file);
        }
        Ok(())
    }

    /// Removes the bindings; those that stay are left to the next ASM.
    fn release(&mut self) {
        let Some(_lock) = self.owned.take() else { return };
        let tries = if self.wanted.is_empty() { 2 } else { 1 };
        for _ in 0..tries {
            match self.ctl.replace(&Keys::new()) {
                Ok(()) => return drop(std::fs::remove_file(&self.marker)),
                Err(e) => log::warn!("could not release the Hyprland shortcuts: {e}"),
            }
        }
    }

    fn connect(&mut self) -> Result<(), String> {
        if self.socket.is_some() {
            return Ok(());
        }
        let failed = |e| format!("cannot listen for shortcuts: {e}");
        let socket = UnixStream::connect(&self.path).map_err(failed)?;
        let reader = BufReader::new(socket.try_clone().map_err(failed)?);
        self.connections += 1;
        let (n, orders) = (self.connections, self.orders.clone());
        std::thread::spawn(move || {
            for line in reader.split(b'\n').map_while(Result::ok) {
                let line = String::from_utf8_lossy(&line).trim_end().to_string();
                if orders.send(Order::Line(n, line)).is_err() {
                    return;
                }
            }
            let _ = orders.send(Order::Lost(n));
        });
        self.socket = Some(socket);
        Ok(())
    }

    fn disconnect(&mut self) {
        self.connections += 1; // what still comes from it is of no interest
        if let Some(s) = self.socket.take() {
            let _ = s.shutdown(std::net::Shutdown::Both);
        }
    }

    /// Binds what can be bound; the conflicts.
    fn bind(&mut self) -> Result<Vec<String>, String> {
        self.own()?;
        self.connect()?;
        let conflicts = self.ctl.conflicts(&self.wanted)?;
        let mut keys = self.wanted.clone();
        keys.retain(|channel, _| !conflicts.contains(channel));
        self.ctl.replace(&keys)?;
        let there = self.ctl.binds()?;
        let bound = |channel: &String| {
            let description = format!("{DESCRIPTION}{channel}");
            there.iter().any(|b| {
                b.get("description").as_str() == Some(&description) && b.get("dispatcher").as_str() == Some(DISPATCHER)
            })
        };
        if !keys.keys().all(bound) {
            return Err("the shortcuts are not among the bindings".into());
        }
        *lock(&self.active) = keys;
        Ok(conflicts)
    }

    fn restore(&mut self) {
        self.retry = None;
        if self.wanted.is_empty() {
            return;
        }
        match self.bind() {
            Ok(conflicts) => {
                self.failures = 0;
                for channel in conflicts {
                    (self.tell)(Told::Busy(self.wanted[&channel].clone()));
                }
            }
            Err(e) => {
                lock(&self.active).clear();
                self.release();
                if self.failures == 0 {
                    log::warn!("Hyprland shortcuts: {e}");
                    (self.tell)(Told::Failed);
                }
                self.schedule_retry();
            }
        }
        (self.tell)(Told::Changed);
    }

    fn schedule_retry(&mut self) {
        if !self.wanted.is_empty() && self.failures < MAX_RETRIES {
            self.retry = Some(Instant::now() + Duration::from_millis(500 << self.failures));
            self.failures += 1;
        }
    }

    fn on_event(&mut self, line: &str) {
        if line == "configreloaded>>" {
            // The bindings went with the old configuration.
            self.failures = 0;
            self.retry = Some(Instant::now() + Duration::from_millis(150));
        } else if let Some(channel) = line.strip_prefix("custom>>").and_then(|e| e.strip_prefix(EVENT))
            && lock(&self.active).contains_key(channel)
        {
            (self.tell)(Told::Pressed(channel.into()));
        }
    }

    fn lost(&mut self) {
        self.disconnect();
        lock(&self.active).clear();
        if !self.wanted.is_empty() {
            self.release();
            (self.tell)(Told::Changed);
            self.schedule_retry();
        }
    }

    fn stop(&mut self) {
        self.retry = None;
        self.wanted.clear();
        self.release();
        self.disconnect();
        if !std::mem::take(&mut *lock(&self.active)).is_empty() {
            (self.tell)(Told::Changed);
        }
    }
}

#[cfg(test)]
#[path = "hyprland_tests.rs"]
mod tests;
