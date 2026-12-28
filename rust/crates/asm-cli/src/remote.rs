//! ASM without its window: the Sonar presets, the profiles, where
//! applications play, and the repair of the audio. The Decky plugin reads what these print.

use crate::cli::{Cli, Done, Halt};
use asm_base::logging::{self, Style};
use asm_base::{Dict, RealClock, Value, assets, dict, pyfmt};
use asm_loopback::DEFAULT_SINKS;
use asm_pw::{Live, SinkInput, Tools, app_override_key, parse_sink_inputs};
use std::path::{Path, PathBuf};
use std::sync::Arc;

/// The channels with an equalizer, as the mixer shows them.
const PRESET_CHANNELS: [&str; 6] = ["game", "chat", "media", "aux", "micro", "output"];
const REPAIR_TIMEOUT_S: f64 = 40.0;

/// What only the window's code can do.
#[derive(Clone, Copy, Debug)]
pub enum Ask<'a> {
    /// Put a preset on a channel.
    Preset { channel: &'a str, name: &'a str },
    /// Switch a channel to the next device of its list; the device's name.
    Cycle { channel: &'a str },
    /// List the profiles, the output and what is tied to outputs.
    Profiles,
    /// `auto`: as a change of the output applies it.
    Profile { name: &'a str, auto: bool },
}

/// Does it in this process, to its end.
pub fn ask_window(what: Ask) -> Result<Value, String> {
    logging::init(Style::Bracket, logging::env_level(30));
    let env: asm_svc::Lookup = Arc::new(|k| std::env::var(k).ok());
    let in_container = asm_svc::container_env(&env, Path::new("/.dockerenv")).is_some();
    #[cfg(target_os = "macos")]
    let runner = Arc::new(asm_macos::commands::OwnCommands);
    #[cfg(not(target_os = "macos"))]
    let runner = Arc::new(asm_pulselive::PulseRunner::new(Arc::new(asm_base::ExecRunner)));
    let mut tools = Tools::with(runner, Arc::new(RealClock), assets::config_dir())
        .with_live(Arc::new(Live::start()));
    tools.host_exec = asm_svc::host_exec(in_container, &asm_svc::system_which()).unwrap_or_default();
    tools.pipewire_config_name = std::env::var("PIPEWIRE_CONFIG_NAME").unwrap_or_default();
    let tools = Arc::new(tools);

    let mut services = asm_svc::Controller::new();
    let t = tools.clone();
    services.begin_reconfig = Some(Box::new(move || {
        let marker = asm_pw::reconfig_marker_path();
        t.reconfig_begin(&marker, asm_pw::DEFAULT_RECONFIG_WINDOW_S).map_err(|e| e.to_string())
    }));
    let t = tools.clone();
    services.quiesce_filter_chain = Some(Box::new(move || {
        t.quiesce_filter_chain();
        Ok(())
    }));

    let server = asm_guiserver::Server::new(tools, Arc::new(services), Arc::new(|_| None));
    match what {
        Ask::Preset { channel, name } => {
            let args = dict! {"channel" => channel, "name" => name};
            let answer = server.call("equalizer.apply_preset", args.into());
            server.finish(); // it tells the daemon in the background
            let answer = answer?;
            match answer.get("ok").truthy() {
                true => Ok(Value::Null),
                false => Err(pyfmt::str(answer.get("error"))),
            }
        }
        Ask::Cycle { channel } => server.cycle(channel).map(Value::from),
        Ask::Profiles => {
            let all = server.call("home.profiles", Value::Null)?;
            let mut auto = server.call("home.profile_outputs", Value::Null)?;
            let output = auto.as_dict_mut().and_then(|a| a.shift_remove("output"));
            Ok(dict! {
                "active" => all.get("active").clone(),
                "profiles" => all.get("profiles").clone(),
                "output" => output,
                "auto" => auto,
            }
            .into())
        }
        Ask::Profile { name, auto } => server.apply_profile(name, auto).map(|()| Value::Null),
    }
}

/// ASM's own streams, which nobody routes.
fn is_own(si: &SinkInput) -> bool {
    let (app, node) = (si.prop("application.name"), si.prop("node.name"));
    ["", "pw-loopback", "Arctis Sound Manager"].contains(&app)
        || ["Arctis_", "effect_", "asm"].iter().any(|own| node.starts_with(own))
}

fn key(si: &SinkInput) -> String {
    app_override_key(si.prop("application.name"), si.prop("application.process.binary"))
}

fn channel_of(sink: Option<&str>) -> Value {
    DEFAULT_SINKS.iter().find(|s| Some(s.capture_name) == sink).map(|s| s.channel).into()
}

impl Cli {
    fn config(&self, name: &str) -> PathBuf {
        self.home.join(".config/arctis_manager").join(name)
    }

    fn config_line(&self, name: &str) -> Option<String> {
        let text = std::fs::read(self.config(name)).ok()?;
        Some(pyfmt::strip(&String::from_utf8_lossy(&text)).to_string())
    }

    fn config_json(&self, name: &str) -> Value {
        let text = std::fs::read_to_string(self.config(name)).unwrap_or_default();
        Value::loads(&text).unwrap_or_default()
    }

    fn eq_mode(&self) -> String {
        self.config_line(".eq_mode").filter(|m| !m.is_empty()).unwrap_or_else(|| "custom".into())
    }

    fn refuse(&self, command: &str, why: &str) -> Done<i32> {
        self.complain(format!("asm-cli {command}: {why}"));
        Ok(2)
    }

    fn unknown_channel(&self, command: &str, channel: &str, known: &[&str]) -> Done<i32> {
        let (channel, known) = (pyfmt::repr_str(channel), known.join(", "));
        self.refuse(command, &format!("unknown channel {channel} — pick one of: {known}"))
    }

    // ── presets ─────────────────────────────────────────────────────────────

    pub fn preset(&self, channel: Option<&str>, name: Option<&str>, json: bool) -> Done<i32> {
        let Some(channel) = channel else {
            self.list_presets(json);
            return Ok(0);
        };
        let Some(name) = name else {
            return self.refuse("preset", "give the preset name after the channel");
        };
        if !PRESET_CHANNELS.contains(&channel) {
            return self.unknown_channel("preset", channel, &PRESET_CHANNELS);
        }
        if self.eq_mode() != "sonar" {
            return self.refuse("preset", "the equalizer is not in Sonar mode — switch it in ASM first");
        }
        let applied = (self.window)(Ask::Preset { channel, name });
        let (quoted, on) = (pyfmt::repr_str(name), pyfmt::repr_str(channel));
        match applied {
            Ok(_) => {
                self.say(format!("{channel}: {name}"));
                Ok(0)
            }
            Err(e) if e == "preset not found" => {
                self.refuse("preset", &format!("no preset named {quoted} for channel {on}"))
            }
            Err(e) => self.refuse("preset", &format!("preset {quoted} could not be applied on {on} ({e})")),
        }
    }

    /// The active preset and the favourites of each channel.
    fn list_presets(&self, json: bool) {
        let mode = self.eq_mode();
        let channels = PRESET_CHANNELS.map(|channel| {
            let active = self.config_line(&format!(".sonar_preset_{channel}")).unwrap_or("Flat".into());
            let saved = self.config_json(&format!(".sonar_favorites_{channel}.json"));
            let favorites = saved.as_list().unwrap_or_default().iter().filter(|n| n.truthy()).cloned();
            (channel, active, favorites.collect::<Vec<_>>())
        });
        if json {
            let channels = channels.into_iter().map(|(channel, active, favorites)| {
                (channel.to_string(), dict! {"active" => active, "favorites" => favorites}.into())
            });
            self.say(Value::from(dict! {"mode" => mode, "channels" => channels.collect::<Dict>()}).dumps());
            return;
        }
        self.say(format!("EQ mode: {mode}"));
        for (channel, active, favorites) in channels {
            let names = favorites.iter().map(pyfmt::str).collect::<Vec<_>>().join(", ");
            let names = if names.is_empty() { "-" } else { &names };
            self.say(format!("{channel}: {active}  (favorites: {names})"));
        }
    }

    // ── routes ──────────────────────────────────────────────────────────────

    /// The streams of applications.
    fn streams(&self) -> Done<Vec<SinkInput>> {
        let list = self.pactl(&["--format=json", "list", "sink-inputs"])?;
        let mut streams = parse_sink_inputs(&list).map_err(|_| crate::volume::Unreachable)?;
        streams.retain(|si| !is_own(si));
        Ok(streams)
    }

    /// The router's pins as they are, so that saving keeps what is not
    /// understood here.
    fn pins(&self) -> Dict {
        self.config_json("routing_overrides.json").as_dict().cloned().unwrap_or_default()
    }

    pub fn route(&self, app: Option<&str>, channel: Option<&str>, json: bool) -> Done<i32> {
        let Some(app) = app else {
            return self.list_streams(json).map(|()| 0);
        };
        let Some(channel) = channel else {
            return self.refuse("route", "give the channel after the app");
        };
        let Some(node) = DEFAULT_SINKS.iter().find(|s| s.channel == channel).map(|s| s.capture_name) else {
            return self.unknown_channel("route", channel, &DEFAULT_SINKS.map(|s| s.channel));
        };
        let sink = self.pulse_nodes("sinks")?.into_iter().find(|s| s.name == node).map(|s| s.index);
        let (mut moved, mut pinned) = (0, app.to_string());
        for si in self.streams()? {
            let key = key(&si);
            if app != si.prop("application.name") && app != key {
                continue;
            }
            pinned = key;
            if let Some(sink) = sink.filter(|sink| Some(*sink) != si.sink) {
                self.pactl(&["move-sink-input", &si.index.to_string(), &sink.to_string()])
                    .map_err(|_| Halt::Crash(format!("could not move {app} to {channel}")))?;
                moved += 1;
            }
        }
        let mut pins = self.pins();
        pins.insert(pinned, node.into());
        let path = self.config("routing_overrides.json");
        asm_general::atomic_write(&path, Value::from(pins).dumps_indent2().as_bytes())
            .map_err(|e| Halt::Crash(asm_bugreport::os_error_with_path(&e, &path.to_string_lossy())))?;
        self.say(format!("{app} -> {channel} (saved; {moved} stream(s) moved now)"));
        Ok(0)
    }

    /// The applications that play now, one entry for each.
    fn list_streams(&self, json: bool) -> Done {
        let (sinks, pins) = (self.pulse_nodes("sinks")?, self.pins());
        let mut all: Vec<Dict> = Vec::new();
        for si in self.streams()? {
            let (app, key) = (si.prop("application.name"), key(&si));
            if all.iter().any(|s| s["key"].as_str() == Some(&key)) {
                continue;
            }
            let sink = sinks.iter().find(|s| Some(s.index) == si.sink).map(|s| s.name.as_str());
            let pin = pins.get(&key).or_else(|| pins.get(app)).and_then(Value::as_str);
            all.push(dict! {
                "app" => app, "key" => key, "channel" => channel_of(sink), "saved" => channel_of(pin),
            });
        }
        if json {
            self.say(Value::from(all).dumps());
            return Ok(());
        }
        for stream in &all {
            let text = |key: &str| stream[key].as_str();
            let saved = text("saved").map(|s| format!(" (saved: {s})")).unwrap_or_default();
            let (app, channel) = (text("app").unwrap_or_default(), text("channel").unwrap_or("elsewhere"));
            self.say(format!("{app}: {channel}{saved}"));
        }
        Ok(())
    }

    // ── devices ─────────────────────────────────────────────────────────────

    pub fn cycle(&self, channel: &str) -> Done<i32> {
        match (self.window)(Ask::Cycle { channel }) {
            Ok(device) => {
                self.say(format!("{channel}: {}", pyfmt::str(&device)));
                Ok(0)
            }
            Err(e) => self.refuse("cycle", &e),
        }
    }

    // ── profiles ────────────────────────────────────────────────────────────

    pub fn profile(&self, name: Option<&str>, auto: bool, json: bool) -> Done<i32> {
        let Some(name) = name else {
            let state = (self.window)(Ask::Profiles).map_err(Halt::Crash)?;
            if json {
                self.say(state.dumps());
                return Ok(0);
            }
            let or_none = |v: &Value| if v.truthy() { pyfmt::str(v) } else { "-".into() };
            self.say(format!("active: {}", or_none(state.get("active"))));
            self.say(format!("output: {}", or_none(state.get("output").get("label"))));
            for name in state.get("profiles").as_list().unwrap_or_default() {
                self.say(format!("  {}", pyfmt::str(name)));
            }
            return Ok(0);
        };
        match (self.window)(Ask::Profile { name, auto }) {
            Ok(_) => {
                self.say(format!("profile: {name}"));
                Ok(0)
            }
            Err(e) if e == format!("no profile {}", Value::from(name).dumps_js()) => {
                self.refuse("profile", &format!("no profile named {}", pyfmt::repr_str(name)))
            }
            Err(e) => self.refuse("profile", &e),
        }
    }

    // ── repair ──────────────────────────────────────────────────────────────

    /// Has the daemon restart filter-chain and WirePlumber.
    pub fn repair(&self) -> i32 {
        let reply = (self.bus)("Status", "RepairAudio", REPAIR_TIMEOUT_S).ok();
        let result = reply.and_then(|r| Value::loads(&r).ok()).filter(|v| v.as_dict().is_some());
        let result = result.unwrap_or_else(|| {
            let error = "the ASM daemon is not answering";
            dict! {"ok" => false, "steps" => Vec::<Value>::new(), "error" => error}.into()
        });
        if !result.get("ok").truthy() {
            self.say(result.dumps());
            return 1;
        }
        // The Python fails here: it takes the steps for texts.
        let steps = result.get("steps").as_list().unwrap_or_default().iter();
        let steps = steps.map(|step| pyfmt::str(step.get("what")));
        self.say(format!("audio repaired: {}", steps.collect::<Vec<_>>().join(", ")));
        0
    }
}
