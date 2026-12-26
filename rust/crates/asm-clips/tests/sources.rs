//! What a capture chooses to record, from what `pactl` lists.

use asm_base::{Cmd, Output, RealClock, RunError, Runner};
use asm_clips::{Detector, resolve_audio_sources};
use asm_pw::Tools;
use std::sync::{Arc, Mutex};

#[derive(Default)]
struct Pactl(Mutex<[String; 5]>);

const KINDS: [&str; 5] = ["sinks", "sources", "sink-inputs", "clients", "info"];

impl Runner for Pactl {
    fn run(&self, cmd: &Cmd) -> Result<Output, RunError> {
        let kind = cmd.argv.last().unwrap();
        let i = KINDS.iter().position(|k| k == kind);
        let i = i.ok_or_else(|| RunError::Other(format!("unexpected {:?}", cmd.argv)))?;
        let stdout = self.0.lock().unwrap()[i].clone().into_bytes();
        Ok(Output { code: i32::from(stdout.is_empty()), stdout, stderr: Vec::new() })
    }
}

fn devices(names: &[&str]) -> String {
    let one = |(i, n): (usize, &&str)| {
        format!(r#"{{"index": {i}, "name": "{n}", "state": "RUNNING", "properties": {{"node.name": "{n}"}}}}"#)
    };
    format!("[{}]", names.iter().enumerate().map(one).collect::<Vec<_>>().join(","))
}

fn streams(apps: &[(&str, u32)]) -> String {
    let one = |(app, sink): &(&str, u32)| {
        format!(r#"{{"index": 1, "sink": {sink}, "properties": {{"application.name": "{app}"}}}}"#)
    };
    format!("[{}]", apps.iter().map(one).collect::<Vec<_>>().join(","))
}

/// One test, as the settings are the whole process's.
#[test]
fn chosen_sources() {
    let home = tempfile::tempdir().unwrap();
    // SAFETY: this binary's only test; no other thread is running yet.
    unsafe {
        std::env::set_var("HOME", home.path());
        std::env::remove_var("XDG_CONFIG_HOME");
    }
    let pactl = Arc::new(Pactl::default());
    let tools = Arc::new(Tools::with(pactl.clone(), Arc::new(RealClock), home.path()));
    let resolved = |sinks: &[&str], inputs: &[(&str, u32)], sources: &[&str], default: &str| {
        let info = format!(r#"{{"default_source_name": "{default}"}}"#);
        *pactl.0.lock().unwrap() =
            [devices(sinks), devices(sources), streams(inputs), "[]".into(), info];
        let tracks = resolve_audio_sources(&tools).into_iter();
        tracks.map(|t| format!("{}={}", t.name, t.source)).collect::<Vec<_>>()
    };

    // Nothing to ask: still some sound.
    assert_eq!(resolve_audio_sources(&tools).len(), 1);
    assert_eq!(resolved(&["hw"], &[], &["hw.monitor"], "hw.monitor"), ["game=@DEFAULT_MONITOR@"]);

    // The Sonar channels; then other sinks in use, each by its application;
    // a second stream on a sink adds no track.
    let sinks = ["Arctis_Chat", "hw", "Arctis_Game", "usb x"];
    let inputs = [("Zen", 1), ("Firefox", 1), ("Counter-Strike 2", 2), ("Zen", 3)];
    assert_eq!(
        resolved(&sinks, &inputs, &["mic_a", "hw.monitor", "mic_b"], "mic_b"),
        ["game=Arctis_Game.monitor", "chat=Arctis_Chat.monitor", "firefox=hw.monitor",
         "zen=usb x.monitor", "mic=mic_b"]
    );

    // The shutter of a clip just saved is no reason to record a sink, nor is
    // it what the next clip is about.
    let shutter = [("ASM clip shutter", 1)];
    assert_eq!(resolved(&["Arctis_Game", "hw"], &shutter, &[], ""), ["game=Arctis_Game.monitor"]);

    // A Bluetooth microphone would take the headset off A2DP.
    let mic = |sources: &[&str], default: &str| {
        let t = resolved(&["Arctis_Game"], &[], sources, default);
        t.get(1).cloned()
    };
    assert_eq!(mic(&["bluez_input.x"], "bluez_input.x"), None);
    assert_eq!(mic(&["bluez_input.x", "mic_a"], "bluez_input.x").as_deref(), Some("mic=mic_a"));

    // Who is playing, whatever the runtime: no launcher, no browser.
    let detector = Detector { tools: tools.clone(), proc_root: home.path().join("proc") };
    let playing = |app| {
        resolved(&["hw"], &[(app, 0)], &[], "");
        detector.detect_game_process(false).map(|p| p.name)
    };
    assert_eq!(playing("Firefox"), None);
    assert_eq!(playing("ASM clip shutter"), None);
    assert_eq!(playing("Counter-Strike 2").as_deref(), Some("Counter-Strike 2"));
    assert!(detector.detect_game_process(true).is_none(), "nothing proves it is a game");
}
