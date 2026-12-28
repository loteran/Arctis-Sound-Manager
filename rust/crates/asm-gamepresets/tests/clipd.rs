//! asm-clipd as a program. Only runs in the sandbox, like (and as described
//! in) asm-clips' tests/portal.rs.

#[allow(dead_code)]
#[path = "../../asm-clips/tests/fake_portal/mod.rs"]
mod fake_portal;

use fake_portal::{Portal, in_sandbox, output, test_screen};
use std::io::{BufRead, BufReader};
use std::path::PathBuf;
use std::process::{Child, Command, Stdio};
use std::sync::mpsc::{Receiver, channel};
use std::time::{Duration, Instant};

struct Clipd {
    child: Child,
    lines: Receiver<String>,
}

impl Clipd {
    fn start(args: &[&str]) -> Clipd {
        let mut child = Command::new(env!("CARGO_BIN_EXE_asm-clipd"))
            .args(args)
            .stderr(Stdio::piped())
            .spawn()
            .unwrap();
        let (tx, lines) = channel();
        let err = BufReader::new(child.stderr.take().unwrap());
        std::thread::spawn(move || {
            for l in err.lines().map_while(Result::ok) {
                eprintln!("  {l}");
                let _ = tx.send(l);
            }
        });
        Clipd { child, lines }
    }
    fn wait_line(&self, part: &str) {
        let t = Instant::now();
        loop {
            let l = self.lines.recv_timeout(Duration::from_secs(15)).expect(part);
            assert!(t.elapsed() < Duration::from_secs(15), "no {part:?}");
            if l.contains(part) {
                return;
            }
        }
    }
    fn signal(&self, name: &str) {
        output("kill", &[name, &self.child.id().to_string()]);
    }
    /// The exit code, which has to come soon.
    fn end(mut self) -> i32 {
        let t = Instant::now();
        loop {
            if let Some(s) = self.child.try_wait().unwrap() {
                return s.code().unwrap_or(-1);
            }
            if t.elapsed() > Duration::from_secs(10) {
                let _ = self.child.kill();
                panic!("it did not end");
            }
            std::thread::sleep(Duration::from_millis(10));
        }
    }
}

fn clips() -> Vec<PathBuf> {
    let dir = PathBuf::from(std::env::var("HOME").unwrap()).join("Videos/ASM Clips");
    std::fs::read_dir(dir).into_iter().flatten().map(|e| e.unwrap().path()).collect()
}

#[test]
fn clipd() {
    if !in_sandbox() {
        eprintln!("skipped: only runs in tools/sandbox.sh, see asm-clips' tests/portal.rs");
        return;
    }
    assert_eq!(Clipd::start(&["--nope"]).end(), 2);
    assert_eq!(Clipd::start(&["-h"]).end(), 0);
    assert_eq!(Clipd::start(&["--window"]).end(), 1, "no portal");

    let portal = Portal::start();
    let (_screen, node) = test_screen();
    portal.script.lock().unwrap().node = node;
    let c = Clipd::start(&["--seconds", "2", "--fps", "30", "--window"]);
    c.wait_line("Send SIGUSR1");
    std::thread::sleep(Duration::from_secs(4));
    c.signal("-USR1");
    c.wait_line("clip saved");
    c.signal("-TERM");
    assert_eq!(c.end(), 0);
    let saved = clips();
    assert_eq!(saved.len(), 1, "{saved:?}");
    let path = saved[0].to_str().unwrap();
    let args = ["-v", "error", "-show_entries", "stream=codec_name", "-of", "csv=p=0", path];
    assert_eq!(output("ffprobe", &args), "h264\nopus\n");

    // The self-test, on the choice remembered.
    portal.calls();
    let c = Clipd::start(&["--save-after", "3", "--seconds", "2"]);
    c.wait_line("Saving one clip in 3s");
    assert_eq!(c.end(), 0);
    assert_eq!(clips().len(), 2);

    // Told to end while the picker is open.
    portal.script.lock().unwrap().answer = None;
    portal.calls();
    let c = Clipd::start(&["--window"]);
    portal.wait_call("ScreenCast.Start");
    c.signal("-INT");
    assert_eq!(c.end(), 0);
    portal.wait_call("Request.Close");
}
