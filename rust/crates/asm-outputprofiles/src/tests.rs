use super::*;
use crate::runner::apply_with_cli;
use asm_base::{Clock, Cmd, Output as Ran, RunError, Runner as Commands};
use std::sync::{Arc, Mutex};

fn hdmi() -> Output {
    Output { key: "alsa_output.hdmi".into(), label: "TV".into() }
}

fn headset() -> Output {
    Output { key: "alsa_output.usb-SteelSeries".into(), label: "Arctis Nova Pro Wireless".into() }
}

#[derive(Default)]
struct Time(Mutex<f64>);

impl Clock for Time {
    fn monotonic(&self) -> f64 {
        *self.0.lock().unwrap()
    }
    fn sleep(&self, seconds: f64) {
        *self.0.lock().unwrap() += seconds;
    }
    fn wall(&self) -> f64 {
        self.monotonic()
    }
}

/// A configuration with the profiles Speakers, Headset and Default.
struct World {
    dir: tempfile::TempDir,
    time: Arc<Time>,
    output: Arc<Mutex<Option<Output>>>,
    applied: Arc<Mutex<Vec<String>>>,
}

impl World {
    fn new(change: impl FnOnce(&mut Config)) -> World {
        let w = World {
            dir: tempfile::tempdir().unwrap(),
            time: Arc::default(),
            output: Arc::default(),
            applied: Arc::default(),
        };
        std::fs::create_dir(w.dir.path().join("profiles")).unwrap();
        for name in ["Speakers", "Headset", "Default"] {
            w.write(&format!("profiles/{name}.json"), &format!(r#"{{"name": "{name}"}}"#));
        }
        let mut config = Config { enabled: true, ..Default::default() };
        config.tie(&hdmi(), Some("Speakers"));
        change(&mut config);
        config.save(&w.dir.path().join(CONFIG_FILE)).unwrap();
        w
    }

    fn write(&self, name: &str, text: &str) {
        std::fs::write(self.dir.path().join(name), text).unwrap();
    }

    fn runner(&self) -> Runner {
        let (output, applied) = (self.output.clone(), self.applied.clone());
        let active = self.dir.path().join(".active_profile");
        let apply = move |profile: &str| {
            applied.lock().unwrap().push(profile.into());
            std::fs::write(&active, profile).unwrap();
            true
        };
        let detect = move || output.lock().unwrap().clone();
        Runner::new(self.dir.path().into(), self.time.clone(), detect, apply)
    }

    /// Plays there for some seconds, with a look every one.
    fn play(&self, r: &mut Runner, output: Output, seconds: usize) {
        *self.output.lock().unwrap() = Some(output);
        for _ in 0..=seconds {
            r.tick();
            self.time.sleep(1.0);
        }
    }

    fn applied(&self) -> Vec<String> {
        self.applied.lock().unwrap().clone()
    }

    fn state(&self) -> String {
        std::fs::read_to_string(self.dir.path().join(".output_profile_state.json")).unwrap_or_default()
    }
}

#[test]
fn applies_once_settled() {
    let w = World::new(|c| c.tie(&headset(), Some("Headset")));
    let mut r = w.runner();
    w.play(&mut r, hdmi(), 2);
    assert!(w.applied().is_empty());
    w.play(&mut r, hdmi(), 1);
    assert_eq!(w.applied(), ["Speakers"]);
    // The format the Python version reads and writes.
    assert_eq!(
        w.state(),
        r#"{"last_output": "alsa_output.hdmi", "last_label": "TV", "event": {"seq": 1, "profile": "Speakers", "output": "TV"}}"#
    );
    w.play(&mut r, headset(), 4);
    assert_eq!(w.applied(), ["Speakers", "Headset"]);
    assert_eq!(Event::last(&w.dir.path().join(".output_profile_state.json")).unwrap().seq, 2);
}

#[test]
fn off_by_default() {
    let w = World::new(|c| c.enabled = Config::default().enabled);
    w.play(&mut w.runner(), hdmi(), 5);
    assert!(w.applied().is_empty());
    assert_eq!(w.state(), "");
}

#[test]
fn a_flap_does_nothing() {
    let w = World::new(|c| c.tie(&headset(), Some("Headset")));
    w.write(".active_profile", "Headset\n");
    let mut r = w.runner();
    w.play(&mut r, headset(), 5);
    w.play(&mut r, hdmi(), 1);
    w.play(&mut r, headset(), 5);
    assert!(w.applied().is_empty());
}

#[test]
fn a_manual_choice_stays() {
    let w = World::new(|_| {});
    let mut r = w.runner();
    w.play(&mut r, hdmi(), 5);
    w.write(".active_profile", "Headset");
    w.play(&mut r, hdmi(), 20);
    // Neither does a restart undo it.
    w.play(&mut w.runner(), hdmi(), 5);
    assert_eq!(w.applied(), ["Speakers"]);
}

#[test]
fn other_outputs_get_the_fallback() {
    let w = World::new(|_| {});
    w.play(&mut w.runner(), headset(), 5);
    assert!(w.applied().is_empty());
    let w = World::new(|c| c.fallback = Some("Default".into()));
    w.play(&mut w.runner(), headset(), 5);
    assert_eq!(w.applied(), ["Default"]);
}

#[test]
fn a_deleted_profile_is_not_applied() {
    let w = World::new(|c| c.tie(&hdmi(), Some("Gone")));
    w.play(&mut w.runner(), hdmi(), 5);
    assert!(w.applied().is_empty());
}

#[test]
fn config_file_format() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("output_profiles.json");
    for broken in ["{nope", "[]", ""] {
        std::fs::write(&path, broken).unwrap();
        assert_eq!(Config::load(&path), Config::default());
    }
    let old = r#"{"enabled": true, "outputs": {"x": "bad", "y": {"label": "Y", "profile": "P"}}, "fallback": 3}"#;
    std::fs::write(&path, old).unwrap();
    let mut c = Config::load(&path);
    assert_eq!((c.profile_for("x"), c.profile_for("y")), (None, Some("P")));
    c.tie(&hdmi(), Some("Speakers"));
    c.tie(&Output { key: "y".into(), label: "Y".into() }, None);
    c.save(&path).unwrap();
    let want = r#"{
  "enabled": true,
  "include_volumes": true,
  "fallback": null,
  "outputs": {
    "alsa_output.hdmi": {
      "label": "TV",
      "profile": "Speakers"
    }
  }
}"#;
    assert_eq!(std::fs::read_to_string(&path).unwrap(), want);
    assert_eq!(Config::load(&path), c);
}

#[derive(Default)]
struct Pactl {
    default: &'static str,
    code: i32,
    ran: Mutex<Vec<Vec<String>>>,
}

impl Commands for Pactl {
    fn run(&self, cmd: &Cmd) -> Result<Ran, RunError> {
        self.ran.lock().unwrap().push(cmd.argv.clone());
        let stdout = match cmd.argv.last().map(String::as_str) {
            Some("info") => format!(r#"{{"default_sink_name": "{}"}}"#, self.default),
            Some("sinks") => r#"[{"index": 1, "name": "Arctis_Game", "description": "Game"},
                {"index": 2, "name": "alsa_output.hdmi", "description": "TV"},
                {"index": 3, "name": "alsa_output.usb-SteelSeries", "description": "Arctis Nova Pro Wireless",
                 "properties": {"device.vendor.id": "0x1038"}}]"#.into(),
            _ => String::new(),
        };
        Ok(Ran { code: self.code, stdout: stdout.into(), stderr: b"no such profile\n".into() })
    }
}

#[test]
fn the_active_output() {
    let dir = tempfile::tempdir().unwrap();
    let active = |default| {
        let pactl = Pactl { default, ..Default::default() };
        active_output(&Tools::with(Arc::new(pactl), Arc::new(Time::default()), dir.path()))
    };
    assert_eq!(active("alsa_output.hdmi"), Some(hdmi()));
    assert_eq!(active("gone"), None);
    // Through ASM's channel: to the headset, or where the user sends it.
    assert_eq!(active("Arctis_Game"), Some(headset()));
    std::fs::write(dir.path().join("channel_output_devices.json"), r#"{"game": "alsa_output.hdmi"}"#).unwrap();
    assert_eq!(active("effect_input.sonar-game-eq"), Some(hdmi()));
}

#[test]
fn through_asm_cli() {
    let cli = Pactl::default();
    assert!(apply_with_cli(&cli, "/x/asm-cli", "-TV"));
    assert_eq!(cli.ran.lock().unwrap()[0], ["/x/asm-cli", "profile", "--auto", "--", "-TV"]);
    assert!(!apply_with_cli(&Pactl { code: 2, ..Default::default() }, "asm-cli", "x"));
}
