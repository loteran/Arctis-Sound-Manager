//! The volumes of the channels, for a key in the desktop's settings.

use crate::cli::{Cli, Done, Halt, json_error};
use asm_base::{Dict, Value, pyfmt};
use asm_bugreport::os_error;
use asm_loopback::{DEFAULT_SINKS, is_optional};
use asm_pw::{Sink, parse_sinks, volume_flat};
use std::path::{Path, PathBuf};

/// Pulse volumes stop at 153 %.
const MAX_RAW: i64 = 99957;

pub struct Unreachable;

impl From<Unreachable> for Halt {
    fn from(_: Unreachable) -> Self {
        Halt::Crash("pulsectl.pulsectl.PulseError: Failed to connect to pulseaudio server".into())
    }
}

/// A channel of the headset as it is now.
pub struct Channel {
    sink: Sink,
    pub muted: bool,
}

impl Channel {
    pub fn percent(&self) -> i64 {
        pyfmt::round_even(volume_flat(&self.sink.volume) * 100.0) as i64
    }
}

fn find<'a>(channels: &'a [Channel], node: &str) -> Option<&'a Channel> {
    channels.iter().find(|c| c.sink.prop("node.name") == node)
}

/// What to do to a channel.
enum Action {
    Mute,
    Unmute,
    Toggle,
    By(i64),
    To(i64),
}

impl Action {
    fn parse(text: &str) -> Option<Action> {
        let number = |t: &str| {
            let digits = (1..=3).contains(&t.len()) && t.bytes().all(|b| b.is_ascii_digit());
            t.parse().ok().filter(|_| digits)
        };
        match text {
            "mute" => Some(Action::Mute),
            "unmute" => Some(Action::Unmute),
            "toggle" => Some(Action::Toggle),
            _ => match text.as_bytes().first()? {
                b'+' => number(&text[1..]).map(Action::By),
                b'-' => number(&text[1..]).map(|n: i64| Action::By(-n)),
                _ => number(text).map(Action::To),
            },
        }
    }
}

impl Cli {
    pub fn pactl(&self, args: &[&str]) -> Result<String, Unreachable> {
        let out = self.capture(&[&["pactl"], args].concat(), Some(10.0));
        out.ok().filter(|o| o.ok()).map(|o| o.out()).ok_or(Unreachable)
    }

    /// The sinks or sources.
    pub fn pulse_nodes(&self, kind: &str) -> Result<Vec<Sink>, Unreachable> {
        parse_sinks(&self.pactl(&["--format=json", "list", kind])?).map_err(|_| Unreachable)
    }

    fn channels(&self) -> Result<Vec<Channel>, Unreachable> {
        let json = self.pactl(&["--format=json", "list", "sinks"])?;
        let sinks = parse_sinks(&json).map_err(|_| Unreachable)?;
        let raw = Value::loads(&json).map_err(|_| Unreachable)?;
        let muted = |index| {
            let sink = raw.as_list()?.iter().find(|s| s.get("index").as_i64() == Some(index))?;
            sink.get("mute").as_bool()
        };
        Ok(sinks.into_iter().map(|sink| Channel { muted: muted(sink.index).unwrap_or(false), sink }).collect())
    }

    /// Every channel by name; None for one that is not there but should be.
    pub fn channels_by_name(&self) -> Result<Vec<(&'static str, Option<Channel>)>, Unreachable> {
        let mut all = self.channels()?;
        let named = DEFAULT_SINKS.iter().map(|s| {
            let at = all.iter().position(|c| c.sink.prop("node.name") == s.capture_name);
            (s.channel, at.map(|at| all.remove(at)))
        });
        Ok(named.filter(|(name, channel)| channel.is_some() || !is_optional(name)).collect())
    }

    fn volumes_file(&self) -> PathBuf {
        self.home.join(".config/arctis_manager/channel_volumes.json")
    }

    /// The volumes the daemon gives the channels when it makes them.
    fn saved_volumes(&self) -> Dict {
        let path = self.volumes_file();
        let bad = |why: String| {
            self.complain(format!("Could not read {}: {why}", path.display()));
            Dict::new()
        };
        if !path.exists() {
            return Dict::new();
        }
        let text = match std::fs::read(&path) {
            Ok(bytes) => String::from_utf8_lossy(&bytes).into_owned(),
            Err(e) => return bad(os_error(&e)),
        };
        let saved = match Value::loads(&text) {
            Ok(Value::Dict(saved)) => saved,
            Ok(_) => return Dict::new(),
            Err(e) => return bad(json_error(&text, &e)),
        };
        let percent = |v: Value| match v {
            Value::Int(_) | Value::Bool(_) => pyfmt::int_of(&v),
            Value::Float(f) if f.is_finite() => Some(f as i64),
            _ => None,
        };
        let known = saved.into_iter().filter_map(|(k, v)| Some((k, percent(v)?.clamp(0, 100).into())));
        known.collect()
    }

    fn save_volume(&self, node: &str, percent: i64) {
        let mut volumes = self.saved_volumes();
        volumes.insert(node.into(), percent.into());
        let path = self.volumes_file();
        let temporary = path.with_extension("tmp");
        let write = || {
            std::fs::create_dir_all(path.parent().unwrap_or(Path::new("/")))?;
            std::fs::write(&temporary, Value::Dict(volumes).dumps())?;
            std::fs::rename(&temporary, &path)
        };
        if let Err(e) = write() {
            self.complain(format!("Could not persist volume for {node}: {}", os_error(&e)));
        }
    }

    pub fn list_volumes(&self) -> Done {
        let saved = self.saved_volumes();
        for (name, channel) in self.channels_by_name()? {
            self.say(match channel {
                Some(c) => {
                    format!("{name:6} {:>3}%{}", c.percent(), if c.muted { "  muted" } else { "" })
                }
                None => {
                    let node = DEFAULT_SINKS.iter().find(|s| s.channel == name).map(|s| s.capture_name);
                    let last = node.and_then(|n| saved.get(n)).and_then(Value::as_i64);
                    let last = last.map(|v| format!(" (remembered: {v}%)"));
                    format!("{name:6} absent{}", last.unwrap_or_default())
                }
            });
        }
        Ok(())
    }

    /// Runs pairs of a channel and an action.
    pub fn change_volumes(&self, args: &[String]) -> Done<i32> {
        let (pairs, odd) = args.as_chunks::<2>();
        if pairs.is_empty() || !odd.is_empty() {
            self.complain(
                "asm-cli volume: expected pairs of CHANNEL ACTION, e.g. 'game +5' or 'game +5 chat -5'",
            );
            return Ok(2);
        }
        let mut lines = Vec::new();
        for [channel, action] in pairs {
            let problem = |why| format!("{channel}: {why}");
            lines.push(self.change_volume(&channel.to_lowercase(), action)?.unwrap_or_else(problem));
        }
        self.say(lines.join("\n"));
        Ok(0)
    }

    /// What was done, or why that is not possible.
    fn change_volume(&self, name: &str, action: &str) -> Done<Result<String, String>> {
        let Some(node) = DEFAULT_SINKS.iter().find(|s| s.channel == name).map(|s| s.capture_name) else {
            let mut names = DEFAULT_SINKS.map(|s| s.channel);
            names.sort();
            let (name, names) = (pyfmt::repr_str(name), names.join(", "));
            return Ok(Err(format!("unknown channel {name} — pick one of: {names}")));
        };
        let channels = self.channels()?;
        let Some(channel) = find(&channels, node) else {
            let name = pyfmt::repr_str(name);
            return Ok(Err(format!(
                "channel {name} is not there right now (no sink named {node}) — is ASM running?"
            )));
        };
        let current = channel.percent();
        let index = channel.sink.index.to_string();
        let target = match Action::parse(action) {
            None => {
                let action = pyfmt::repr_str(action);
                return Ok(Err(format!(
                    "unknown action {action} — expected +N, -N, a number, mute, unmute or toggle"
                )));
            }
            Some(change @ (Action::Mute | Action::Unmute | Action::Toggle)) => {
                let mute = match change {
                    Action::Toggle => !channel.muted,
                    other => matches!(other, Action::Mute),
                };
                self.pactl(&["set-sink-mute", &index, if mute { "1" } else { "0" }])?;
                return Ok(Ok(format!("{name}: {}", if mute { "muted" } else { "unmuted" })));
            }
            Some(Action::By(step)) => (current + step).clamp(0, 100),
            Some(Action::To(percent)) => percent.clamp(0, 100),
        };
        let raw = pyfmt::round_even(target as f64 / 100.0 * 65536.0) as i64;
        let raw = raw.min(MAX_RAW).to_string();
        let mut args = vec!["set-sink-volume", &index];
        args.extend(channel.sink.volume.iter().map(|_| raw.as_str()));
        self.pactl(&args)?;
        self.save_volume(node, target);
        Ok(Ok(format!("{name}: {current}% → {target}%")))
    }
}
