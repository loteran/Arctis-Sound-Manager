//! Which running program is the game, from what plays audio and what `/proc`
//! says about it.

use crate::feedback::STREAM;
use asm_base::{Dict, Runner, Value, pyfmt};
use asm_pw::Tools;
use std::collections::HashMap;
use std::path::PathBuf;
use std::sync::Arc;

/// Names that are never the game: single words match a word of the name,
/// the others a part of it.
const NOT_A_GAME: [&str; 49] = [
    "firefox", "chromium", "chrome", "brave", "vivaldi", "librewolf", "epiphany", "discord",
    "vesktop", "armcord", "spotify", "vlc", "mpv", "telegram", "speech-dispatcher", "obs", "asm-gui",
    "plasmashell", "kdeconnect", "zapzap", "haruna", "celluloid", "totem", "smplayer", "dragon",
    "dragonplayer", "elisa", "audacious", "strawberry", "clementine", "rhythmbox", "steam",
    "steamwebhelper", "rustdesk", "anydesk", "teamviewer", "remmina", "krdc", "webrtc voiceengine",
    "asm", "arctis", "notification", "notifications", "canberra", "libcanberra", "kded", "kded6",
    "kwin", "xdg-desktop-portal",
];

const GAME_SINKS: [&str; 2] = ["Arctis_Game", "effect_input.sonar-game-eq"];

const RUNTIME_HINTS: [&str; 10] = [
    "steamapps", "proton", "wine", "lutris", "heroic", "bottles", "/steam/", "gamescope", "vkd3d",
    "dxvk",
];

/// Whether a process's command line and environment (lower case) show a
/// game runtime: Proton, Wine, a Steam library, a launcher…
pub fn has_game_runtime_hint(haystack: &str) -> bool {
    RUNTIME_HINTS.iter().any(|h| haystack.contains(h))
}

/// Whether a program of this name is known not to be a game.
pub fn is_not_a_game(name: &str) -> bool {
    if name == STREAM {
        return true;
    }
    let spaced = |s: &str| -> String {
        s.chars().map(|c| if c.is_alphanumeric() { c } else { ' ' }).collect()
    };
    let name = spaced(&name.to_lowercase());
    let words: Vec<&str> = name.split_whitespace().collect();
    let normalised = words.join(" ");
    words.is_empty()
        || NOT_A_GAME.iter().any(|blocked| match blocked.contains([' ', '-']) {
            true => normalised.contains(&blocked.replace('-', " ")),
            false => words.contains(blocked),
        })
}

/// A program playing or able to play audio.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Program {
    pub name: String,
    pub pid: Option<i64>,
}

fn text<'a>(props: &'a Dict, key: &str) -> &'a str {
    props.get(key).and_then(Value::as_str).unwrap_or_default()
}

/// The name an audio stream or client goes by, "" without one.
pub(crate) fn label(props: &Dict) -> &str {
    let name = match text(props, "application.name") {
        "" => text(props, "application.process.binary"),
        n => n,
    };
    pyfmt::strip(name.strip_suffix(".exe").unwrap_or(name))
}

fn pid(props: &Dict) -> Option<i64> {
    match props.get("application.process.id") {
        Some(Value::Str(s)) => pyfmt::int(s),
        Some(Value::Int(i)) => Some(*i),
        _ => None,
    }
}

/// An index as pactl prints it (some are strings), None for "none".
pub(crate) fn index(v: &Value) -> Option<i64> {
    let i = match v {
        Value::Str(s) => pyfmt::int(s),
        _ => v.as_i64(),
    };
    i.filter(|i| (0..0xffff_ffff).contains(i))
}

/// `pactl list <kind>` as JSON objects.
pub(crate) fn list(run: &dyn Runner, kind: &str) -> Option<Vec<Value>> {
    let cmd = asm_base::Cmd::new(&["pactl", "--format=json", "list", kind]).timeout(10.0);
    let r = run.run(&cmd).map_err(|e| e.to_string()).and_then(|r| {
        if !r.ok() {
            return Err(format!("exit {}", r.code));
        }
        Value::loads(&r.out()).map_err(|e| e.to_string())
    });
    match r {
        Ok(Value::List(l)) => Some(l),
        Ok(_) => None,
        Err(e) => {
            log::debug!("pactl list {kind}: {e}");
            None
        }
    }
}

fn props(v: &Value) -> Dict {
    v.get("properties").as_dict().cloned().unwrap_or_default()
}

/// Game detection over the audio server and a `/proc`.
#[derive(Clone)]
pub struct Detector {
    pub tools: Arc<Tools>,
    pub proc_root: PathBuf,
}

impl Detector {
    pub fn new(tools: Arc<Tools>) -> Self {
        Detector { tools, proc_root: "/proc".into() }
    }

    fn read(&self, pid: i64, file: &str) -> String {
        let b = std::fs::read(self.proc_root.join(pid.to_string()).join(file)).unwrap_or_default();
        String::from_utf8_lossy(&b).into_owned()
    }

    /// The process's arguments.
    pub fn cmdline(&self, pid: i64) -> Vec<String> {
        self.read(pid, "cmdline").split_terminator('\0').map(str::to_string).collect()
    }

    /// The process's environment, empty when it cannot be read.
    pub fn environ(&self, pid: i64) -> HashMap<String, String> {
        self.read(pid, "environ")
            .split('\0')
            .filter_map(|kv| kv.split_once('='))
            .filter(|(k, _)| !k.is_empty())
            .map(|(k, v)| (k.to_string(), v.to_string()))
            .collect()
    }

    /// Whether the process runs under a game runtime.
    pub fn runs_under_game_runtime(&self, pid: i64) -> bool {
        let of = |file| self.read(pid, file).replace('\0', "\n").to_lowercase();
        has_game_runtime_hint(&of("cmdline")) || has_game_runtime_hint(&of("environ"))
    }

    /// The programs connected to the audio server, playing or not.
    pub fn clients(&self) -> Vec<Program> {
        let clients = list(&*self.tools.runner, "clients").unwrap_or_default();
        clients
            .iter()
            .map(props)
            .map(|p| Program { name: label(&p).to_string(), pid: pid(&p) })
            .collect()
    }

    /// The program a clip is most likely about: one playing on the Game
    /// channel, else one under a game runtime, else (unless `strict`) any
    /// that is not known to be something else.
    pub fn detect_game_process(&self, strict: bool) -> Option<Program> {
        let run = &*self.tools.runner;
        let streams: Vec<Value> = list(run, "sink-inputs")?
            .into_iter()
            .filter(|s| !s.get("corked").truthy() && index(s.get("sink")).is_some())
            .collect();
        if streams.is_empty() {
            return None;
        }
        let game_sinks: Vec<i64> = self
            .tools
            .pulse_sinks()
            .inspect_err(|e| log::debug!("game detection failed: {e}"))
            .ok()?
            .iter()
            .filter(|s| {
                let node = s.prop("node.name");
                GAME_SINKS.contains(&if node.is_empty() { s.name.as_str() } else { node })
            })
            .map(|s| s.index)
            .collect();
        // A stream may leave the process to its client; asked for only then.
        let mut clients: Option<HashMap<i64, Dict>> = None;
        let mut pid_of = |s: &Value, own: &Dict| {
            pid(own).or_else(|| {
                let all = clients.get_or_insert_with(|| {
                    let l = list(run, "clients").unwrap_or_default();
                    l.iter().filter_map(|c| Some((index(c.get("index"))?, props(c)))).collect()
                });
                pid(all.get(&index(s.get("client"))?)?)
            })
        };

        let named: Vec<(&Value, Dict)> = streams
            .iter()
            .map(|s| (s, props(s)))
            .filter(|(_, p)| !is_not_a_game(label(p)))
            .collect();
        let on_game = |s: &Value| index(s.get("sink")).is_some_and(|i| game_sinks.contains(&i));
        if let Some((s, p)) = named.iter().find(|(s, _)| on_game(s)) {
            return Some(Program { name: label(p).into(), pid: pid_of(s, p) });
        }
        for (s, p) in &named {
            if let Some(pid) = pid_of(s, p).filter(|pid| self.runs_under_game_runtime(*pid)) {
                return Some(Program { name: label(p).into(), pid: Some(pid) });
            }
        }
        let (s, p) = named.first().filter(|_| !strict)?;
        Some(Program { name: label(p).into(), pid: pid_of(s, p) })
    }
}
