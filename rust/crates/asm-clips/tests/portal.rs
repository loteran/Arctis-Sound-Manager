//! The portal clients against a stand-in portal: what they ask for, how
//! often, and what they make of the answers; then a whole capture of a
//! PipeWire stream. Only runs in the sandbox, never on somebody's desktop:
//!
//!     tools/sandbox.sh dbus-run-session \
//!         --config-file=$PWD/crates/asm-clips/tests/fake_portal/bus.conf \
//!         -- <the test binary> --nocapture

#![cfg(target_os = "linux")]

mod fake_portal;

use asm_base::ExecRunner;
use asm_clips::{Action, Capture, CaptureError, Shortcuts, forget, gst_init, load_token, pick_folder};
use asm_pw::Tools;
use fake_portal::{Playing, Portal, in_sandbox, output, test_screen};
use std::collections::HashMap;
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::sync::mpsc::channel;
use std::time::{Duration, Instant};
use zbus::zvariant::{ObjectPath, Value};

fn capture(window: bool) -> Capture {
    let tools = Arc::new(Tools::new("/nonexistent"));
    Capture::new(tools, Arc::new(|_| None), 90.0, Some(30), 2000, window, Some("A".into())).unwrap()
}

fn unavailable(r: Result<(), CaptureError>) -> String {
    match r {
        Err(CaptureError::Unavailable(m)) => m,
        other => panic!("{other:?}"),
    }
}

#[track_caller]
fn until(what: &str, f: impl Fn() -> bool) {
    let t = Instant::now();
    while !f() {
        assert!(t.elapsed() < Duration::from_secs(20), "waited in vain for {what}");
        std::thread::sleep(Duration::from_millis(10));
    }
}

/// One test, as the bus is the whole process's.
#[test]
fn portals() {
    if !in_sandbox() {
        eprintln!("skipped: only runs in tools/sandbox.sh, see the top of this file");
        return;
    }
    asm_base::logging::init(asm_base::logging::Style::Text, log::LevelFilter::Debug);
    assert!(gst_init());
    // No portal: never the whole screen instead.
    for window in [true, false] {
        let m = unavailable(capture(window).start());
        assert!(m.starts_with("This desktop's ScreenCast portal is not available ("), "{m}");
    }
    let portal = Portal::start();
    refused_picker(&portal);
    stopped_picker(&portal);
    broken_pipeline(&portal);
    shortcut(&portal);
    folder(&portal);
    whole_capture(&portal);
}

fn refused_picker(p: &Portal) {
    p.script.lock().unwrap().answer = Some(1);
    let c = capture(true);
    assert_eq!(unavailable(c.start()), "Start: portal returned 1 (cancelled)");
    p.wait_call("Session.Close");
    let sources = "ScreenCast.SelectSources cursor_mode=2 multiple=false persist_mode=2 types=2";
    assert_eq!(
        p.calls(),
        ["Properties.Get", "ScreenCast.CreateSession", sources, "ScreenCast.Start", "Session.Close"]
    );
    assert_eq!(load_token(true, None), None);
}

/// Stopping while the picker is open neither waits for it nor leaves it.
fn stopped_picker(p: &Portal) {
    p.script.lock().unwrap().answer = None;
    let c = Arc::new(capture(false));
    let starting = std::thread::spawn({
        let c = c.clone();
        move || c.start()
    });
    p.wait_call("ScreenCast.Start");
    let t = Instant::now();
    assert!(c.save_clip(30.0, None).is_none());
    c.set_window(true);
    c.stop();
    assert_eq!(starting.join().unwrap(), Err(CaptureError::Superseded));
    assert!(t.elapsed() < Duration::from_secs(1), "took {:?}", t.elapsed());
    p.wait_call("Session.Close");
    let calls = p.calls();
    assert!(calls.contains(&"Request.Close".to_string()), "{calls:?}");
    let sources = "ScreenCast.SelectSources cursor_mode=2 multiple=false persist_mode=2 types=3";
    assert!(calls.iter().any(|c| c == sources), "{calls:?}");
    p.script.lock().unwrap().answer = Some(0);
}

/// A stream that cannot be read is reported, and the user asked once only.
fn broken_pipeline(p: &Portal) {
    let c = capture(true);
    c.start().unwrap();
    until("the failure", || c.failure().is_some());
    p.wait_call("Session.Close");
    let calls = p.calls();
    let count = |n: &str| calls.iter().filter(|c| c.starts_with(n)).count();
    assert_eq!((count("ScreenCast.CreateSession"), count("ScreenCast.Start")), (1, 1), "{calls:?}");

    // The choice was kept, and is what the next start asks for.
    assert_eq!(load_token(true, Some("A")).as_deref(), Some("tok"));
    p.script.lock().unwrap().restore_token = "tok2";
    c.start().unwrap();
    let asked = p.calls().into_iter().find(|c| c.contains("SelectSources")).unwrap();
    assert!(asked.contains("restore_token=tok "), "{asked}");
    assert_eq!(load_token(true, Some("A")).as_deref(), Some("tok2"));
    drop(c);
    p.wait_call("Session.Close");
    forget();
    assert_eq!(load_token(true, Some("A")), None);
    p.calls();
}

fn shortcut(p: &Portal) {
    let (pressed, presses) = channel();
    let (changed, changes) = channel();
    let wait = Duration::from_secs(2);
    let action = |id: &str, trigger: &str| {
        let (pressed, name) = (pressed.clone(), id.to_string());
        let run = Arc::new(move || pressed.send(name.clone()).unwrap_or(()));
        Action { id: id.into(), description: "Switch".into(), trigger: trigger.into(), run }
    };
    let s = Shortcuts::new();
    s.on_change(move || changed.send(()).unwrap_or(()));
    assert!(!s.configure());
    s.set(vec![action("cycle-game", "F9")], false);
    changes.recv_timeout(wait).unwrap();
    assert!(s.available());
    assert_eq!((s.trigger("cycle-game"), s.clip_trigger()), ("F9".into(), None));
    let ours = p.script.lock().unwrap().shortcut_session.clone();
    let activate = |session: &str, id: &str| {
        let session = ObjectPath::try_from(session).unwrap();
        p.signal("Activated", &(session, id, 7u64, HashMap::<&str, Value>::new()));
    };
    activate("/another/session", "cycle-game");
    activate(&ours, "another");
    activate(&ours, "cycle-game");
    assert_eq!(presses.recv_timeout(wait).unwrap(), "cycle-game");
    let about = HashMap::from([("trigger_description", Value::from("Meta+C"))]);
    let now = vec![("cycle-game", about)];
    p.signal("ShortcutsChanged", &(ObjectPath::try_from(&*ours).unwrap(), now));
    changes.recv_timeout(wait).unwrap();
    assert_eq!(s.trigger("cycle-game"), "Meta+C");
    assert!(presses.try_recv().is_err(), "somebody else's shortcut");
    assert!(s.configure());

    // Nothing new to ask for.
    p.calls();
    s.set(vec![action("cycle-game", "F9")], false);
    assert!(changes.recv_timeout(Duration::from_millis(200)).is_err());
    assert_eq!(p.calls(), Vec::<String>::new());

    // One more, refused: the one there was stays.
    p.script.lock().unwrap().answer = Some(1);
    s.set(vec![action("cycle-game", "F9"), action("cycle-chat", "F10")], false);
    changes.recv_timeout(wait).unwrap();
    assert_eq!((s.trigger("cycle-game"), s.trigger("cycle-chat")), ("Meta+C".into(), String::new()));
    activate(&ours, "cycle-game");
    presses.recv_timeout(wait).unwrap();
    // Asked again, both are bound, in place of the first session.
    p.script.lock().unwrap().answer = Some(0);
    p.calls();
    s.set(vec![action("cycle-game", "F9"), action("cycle-chat", "F10")], true);
    changes.recv_timeout(wait).unwrap();
    p.wait_call("Session.Close");
    assert_eq!(p.script.lock().unwrap().shortcuts, ["cycle-game=F9", "cycle-chat=F10"]);
    assert_eq!(s.trigger("cycle-chat"), "F9");
    activate(&ours, "cycle-game");
    assert!(presses.recv_timeout(Duration::from_millis(200)).is_err(), "still bound");

    // None is left.
    p.calls();
    s.set(vec![], false);
    changes.recv_timeout(wait).unwrap();
    p.wait_call("Session.Close");
    assert!(!s.available());

    // Closed while the desktop is still asking the user.
    p.calls();
    p.script.lock().unwrap().answer = None;
    s.set(vec![action("cycle-game", "F9")], false);
    p.wait_call("GlobalShortcuts.BindShortcuts");
    s.close();
    p.wait_call("Request.Close");
    assert!(!s.available());
    p.script.lock().unwrap().answer = Some(0);
}

fn folder(p: &Portal) {
    let pick = || pick_folder("Clips", Path::new("/tmp"));
    assert_eq!(pick(), Ok(Some(PathBuf::from("/tmp/a b"))));
    assert_eq!(p.calls().last().unwrap(), "FileChooser.OpenFile directory=true modal=true");
    p.script.lock().unwrap().answer = Some(1);
    assert_eq!(pick(), Ok(None));
    p.script.lock().unwrap().answer = Some(0);
}

/// From the portal's stream and the Sonar channels to a file.
fn whole_capture(p: &Portal) {
    let load = |sink: &str| {
        output("pactl", &["load-module", "module-null-sink", &format!("sink_name={sink}")])
    };
    let game = load("Arctis_Game");
    load("Arctis_Chat");
    let (_screen, node) = test_screen();
    let _tone = Playing::launch("audiotestsrc is-live=true ! pulsesink device=Arctis_Chat");
    p.script.lock().unwrap().node = node;
    p.calls();
    let c = capture(true);
    c.start().unwrap();
    until("4 s of capture", || {
        assert_eq!(c.failure(), None);
        c.ready_s() >= 4.0
    });
    assert!(!c.stream_lost() && !c.audio_sources_changed() && !c.recording_without_sonar());
    let sources: Vec<String> = c.audio_tracks().into_iter().map(|t| t.source).collect();
    assert_eq!(sources[..2], ["Arctis_Game.monitor", "Arctis_Chat.monitor"], "{sources:?}");

    // The recording's own identity towards PulseAudio.
    let streams = output("pactl", &["list", "source-outputs"]);
    assert!(streams.contains("node.name = \"asm-clip-chat\""), "{streams}");

    let path = Path::new("/tmp/clip.mkv");
    assert!(c.save_clip(3.0, Some(path)).is_some());
    let run = &ExecRunner;
    let titles = asm_clips::probe_tracks(run, path);
    assert_eq!(titles[..2], ["Game", "Chat"], "{titles:?}");
    let silent = asm_clips::silent_tracks(run, path, 2);
    assert_eq!(silent, [true, false], "the tone plays on Chat");
    let seconds = asm_clips::duration_s(run, path);
    assert!((3.0..5.5).contains(&seconds), "{seconds}s");
    let show = ["-v", "error", "-show_entries", "stream=codec_name,width,height,channels,avg_frame_rate:stream_tags=title:stream_disposition=default", "-of", "compact", "/tmp/clip.mkv"];
    eprintln!("{}", output("ffprobe", &show));

    // A channel made again is another source under the same name.
    output("pactl", &["unload-module", game.trim()]);
    load("Arctis_Game");
    until("the new channel", || c.audio_sources_changed());
    c.stop();
    p.wait_call("Session.Close");
    assert_eq!(p.calls().iter().filter(|c| c.starts_with("ScreenCast.Start")).count(), 1);
}
