use crate::{CONFIG_FILE, Config, Output, active_output, read_json};
use asm_base::{Clock, Cmd, Runner as Commands, Value, dict, pyfmt};
use asm_pw::Tools;
use std::io;
use std::path::{Path, PathBuf};
use std::sync::Arc;

const POLL_S: f64 = 2.0;
/// How long an output has to stay before it counts.
const SETTLE_S: f64 = 3.0;
const APPLY_TIMEOUT_S: f64 = 90.0;
/// In `~/.config/arctis_manager`.
pub const STATE_FILE: &str = ".output_profile_state.json";

/// The last profile applied for an output, for the tray to tell.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Event {
    /// Counts up, so that each is told once.
    pub seq: i64,
    pub profile: String,
    /// The output's label.
    pub output: String,
}

impl Event {
    /// None when there was none yet.
    pub fn last(state_file: &Path) -> Option<Event> {
        let state = read_json(state_file);
        let event = state.get("event");
        let text = |key: &str| event.get(key).as_str().unwrap_or_default().to_string();
        Some(Event { seq: event.get("seq").as_i64()?, profile: text("profile"), output: text("output") })
    }
}

type Detect = Box<dyn FnMut() -> Option<Output> + Send>;
type Apply = Box<dyn FnMut(&str) -> bool + Send>;

/// Applies the profile of an output once that output has settled.
///
/// Only a change of the output acts. The last one is kept on disk: a change
/// while ASM was not running is caught at the start, a plain restart applies
/// nothing, and a profile picked by hand stays until the next change.
pub struct Runner {
    /// `~/.config/arctis_manager`
    dir: PathBuf,
    detect: Detect,
    apply: Apply,
    clock: Arc<dyn Clock>,
    /// Not settled yet, and since when it is there.
    candidate: Option<(Output, f64)>,
    last_output: Option<String>,
}

impl Runner {
    /// `detect` finds the active output; `apply` applies a profile and tells
    /// whether that worked.
    pub fn new(
        dir: PathBuf, clock: Arc<dyn Clock>, detect: impl FnMut() -> Option<Output> + Send + 'static,
        apply: impl FnMut(&str) -> bool + Send + 'static,
    ) -> Runner {
        let last = read_json(&dir.join(STATE_FILE));
        Runner {
            last_output: last.get("last_output").as_str().map(Into::into),
            dir,
            detect: Box::new(detect),
            apply: Box::new(apply),
            clock,
            candidate: None,
        }
    }

    /// The runner of asm-router: applies with `asm-cli profile`, whose
    /// process takes the memory that needs along.
    pub fn system(tools: Arc<Tools>) -> Runner {
        let (commands, clock) = (tools.runner.clone(), tools.clock.clone());
        let apply = move |profile: &str| apply_with_cli(&*commands, &asm_cli(), profile);
        Runner::new(tools.config_dir.clone(), clock, move || active_output(&tools), apply)
    }

    /// Runs on a thread of its own for as long as the process does.
    pub fn spawn(mut self) -> io::Result<()> {
        let run = move || {
            loop {
                self.tick();
                self.clock.sleep(POLL_S);
            }
        };
        std::thread::Builder::new().name("output-profiles".into()).spawn(run).map(drop)
    }

    /// Looks at the output once and does what is due.
    pub fn tick(&mut self) {
        let config = Config::load(&self.dir.join(CONFIG_FILE));
        let output = if config.enabled { (self.detect)() } else { None };
        let Some(output) = output else {
            self.candidate = None;
            return;
        };
        let now = self.clock.monotonic();
        let since = match &self.candidate {
            Some((o, since)) if o.key == output.key => *since,
            _ => {
                self.candidate = Some((output, now));
                return;
            }
        };
        if now - since < SETTLE_S || self.last_output.as_ref() == Some(&output.key) {
            return;
        }
        self.last_output = Some(output.key.clone());
        let mut event = Event::last(&self.dir.join(STATE_FILE));
        let active = std::fs::read_to_string(self.dir.join(".active_profile")).unwrap_or_default();
        let profile = config.profile_for(&output.key).filter(|p| *p != pyfmt::strip(&active));
        if let Some(profile) = profile.filter(|p| self.exists(p)) {
            log::info!("{} is the output now: applying the profile '{profile}'", output.label);
            if (self.apply)(profile) {
                let seq = event.map_or(0, |e| e.seq) + 1;
                event = Some(Event { seq, profile: profile.into(), output: output.label.clone() });
            }
        }
        self.save(&output, event);
    }

    fn exists(&self, profile: &str) -> bool {
        let files = std::fs::read_dir(self.dir.join("profiles")).into_iter().flatten().flatten();
        let mut files = files.map(|f| f.path()).filter(|p| p.extension().is_some_and(|e| e == "json"));
        files.any(|p| read_json(&p).get("name").as_str() == Some(profile))
    }

    fn save(&self, output: &Output, event: Option<Event>) {
        let event = event.map(|e| dict! {"seq" => e.seq, "profile" => e.profile, "output" => e.output});
        let mut state = dict! {"last_output" => &output.key, "last_label" => &output.label};
        if let Some(event) = event {
            state.insert("event".into(), event.into());
        }
        let text = Value::from(state).dumps();
        if let Err(e) = asm_general::atomic_write(&self.dir.join(STATE_FILE), text.as_bytes()) {
            log::warn!("Could not write the output profile state: {e}");
        }
    }
}

/// The asm-cli that came with this program, or the one installed.
fn asm_cli() -> String {
    let beside = std::env::current_exe().map(|e| e.with_file_name("asm-cli")).ok();
    beside.filter(|p| p.is_file()).map_or("asm-cli".into(), |p| p.to_string_lossy().into_owned())
}

pub(crate) fn apply_with_cli(commands: &dyn Commands, cli: &str, profile: &str) -> bool {
    let cmd = Cmd::new(&[cli, "profile", "--auto", "--", profile]).timeout(APPLY_TIMEOUT_S);
    let error = match commands.run(&cmd) {
        Ok(out) if out.ok() => return true,
        Ok(out) => pyfmt::strip(&out.err()).lines().last().unwrap_or("no reason given").to_string(),
        Err(e) => e.to_string(),
    };
    log::warn!("Could not apply the profile '{profile}': {error}");
    false
}
