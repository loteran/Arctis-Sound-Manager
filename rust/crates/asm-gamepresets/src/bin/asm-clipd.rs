//! asm-clipd: keeps a rolling capture running, so that the last seconds can
//! be saved by a signal.

use asm_base::{ExecRunner, RealClock, assets, logging, run};
use asm_clips::{Capture, CaptureError, capture_window_enabled, clip_saved, forget};
use asm_gamepresets::game_name;
use asm_pulselive::PulseRunner;
use asm_pw::Tools;
use log::LevelFilter;
use std::process::ExitCode;
use std::sync::Arc;
use std::sync::mpsc::{RecvTimeoutError, channel};
use std::time::{Duration, Instant};

const USAGE: &str = "\
usage: asm-clipd [-h] [--seconds SECONDS] [--history HISTORY] [--fps FPS]
                 [--bitrate BITRATE] [--window] [--save-after S] [--forget] [-v]

asm-clipd — keeps a rolling capture running so the last N seconds can be saved.

Run it in the background and send it SIGUSR1 — from a desktop keybinding, or
by hand — and the preceding seconds land in ~/Videos/ASM Clips as an .mkv with
one audio track per Sonar channel. (The GUI's Clips page does not need this
daemon: it runs a capture of its own and binds the portal shortcut itself.)

    asm-clipd                 # capture, save on SIGUSR1
    asm-clipd --save-after 15 # capture, save once after 15 s, exit (a self-test)
    asm-clipd --forget        # drop the saved screen choice and pick again

The screen picker appears the first time only: Wayland requires that consent
once and offers no way around it, so the choice is persisted and restored
silently on every later run.
";

#[derive(Debug, PartialEq)]
struct Options {
    /// The clip's length.
    seconds: f64,
    history: f64,
    /// None: what the encoder can take.
    fps: Option<u32>,
    bitrate: u32,
    /// None: as the settings say.
    window: Option<bool>,
    save_after: Option<Duration>,
    forget: bool,
    verbose: bool,
    help: bool,
}

/// Reads the command line: `--name value`, `--name=value`, one dash or two.
fn parse(args: impl IntoIterator<Item = String>) -> Result<Options, String> {
    let mut o = Options {
        seconds: 30.0,
        history: 90.0,
        fps: None,
        bitrate: 20000,
        window: None,
        save_after: None,
        forget: false,
        verbose: false,
        help: false,
    };
    let mut args = args.into_iter();
    while let Some(arg) = args.next() {
        let bare = arg.strip_prefix("--").or_else(|| arg.strip_prefix('-'));
        let bare = bare.ok_or_else(|| format!("unexpected argument: {arg}"))?;
        let (name, given) = match bare.split_once('=') {
            Some((n, v)) => (n, Some(v.to_string())),
            None => (bare, None),
        };
        let switch = || match given.as_deref() {
            None | Some("true" | "1") => Ok(true),
            Some("false" | "0") => Ok(false),
            Some(v) => Err(format!("invalid value \"{v}\" for --{name}")),
        };
        match name {
            "window" => o.window = Some(switch()?),
            "forget" => o.forget = switch()?,
            "v" | "verbose" => o.verbose = switch()?,
            "h" | "help" => o.help = switch()?,
            "seconds" | "history" | "fps" | "bitrate" | "save-after" => {
                let v = given.or_else(|| args.next());
                let v = v.ok_or_else(|| format!("--{name} needs a value"))?;
                let bad = || format!("invalid value \"{v}\" for --{name}");
                let length = || {
                    v.parse::<f64>().ok().filter(|n| (0.0..=86400.0).contains(n)).ok_or_else(bad)
                };
                let whole = || v.parse::<u32>().map_err(|_| bad());
                match name {
                    "seconds" => o.seconds = length()?,
                    "history" => o.history = length()?,
                    "fps" => o.fps = Some(whole()?).filter(|f| *f != 0),
                    "bitrate" => o.bitrate = whole()?,
                    _ => {
                        let s = length()?.trunc();
                        o.save_after = Some(Duration::from_secs_f64(s));
                    }
                }
            }
            _ => return Err(format!("unknown option: {arg}")),
        }
    }
    Ok(o)
}

enum Event {
    Started(Result<(), CaptureError>),
    Signal(i32),
}

fn main() -> ExitCode {
    let options = match parse(std::env::args().skip(1)) {
        Ok(o) => o,
        Err(e) => {
            eprintln!("{e}\n{USAGE}");
            return ExitCode::from(2);
        }
    };
    if options.help {
        eprint!("{USAGE}");
        return ExitCode::SUCCESS;
    }
    let level = if options.verbose { LevelFilter::Debug } else { LevelFilter::Info };
    logging::init(logging::Style::Bracket, level);
    if options.forget {
        forget();
        log::info!("Saved screen choice forgotten — the picker will appear next run.");
        return ExitCode::SUCCESS;
    }
    match capture(&options) {
        Ok(()) => ExitCode::SUCCESS,
        Err(CaptureError::Unavailable(m)) => {
            log::error!("Clip capture unavailable: {m}");
            ExitCode::FAILURE
        }
        Err(e) => {
            log::error!("{e}");
            ExitCode::FAILURE
        }
    }
}

/// Captures until told to stop, or has died.
fn capture(o: &Options) -> Result<(), CaptureError> {
    // Before any thread starts, GStreamer's too.
    let signals = run::block_signals(&[libc::SIGINT, libc::SIGTERM, libc::SIGUSR1]);
    let runner = Arc::new(PulseRunner::new(Arc::new(ExecRunner)));
    let tools = Arc::new(Tools::with(runner, Arc::new(RealClock), assets::config_dir()));
    let game = game_name(tools.clone());
    let window = o.window.unwrap_or_else(capture_window_enabled);
    let capture =
        Capture::new(tools.clone(), game.clone(), o.history, o.fps, o.bitrate, window, None)?;
    let capture = Arc::new(capture);

    let (tx, events) = channel();
    // The picker may stay open for long: it must not hold up a signal.
    let (starting, done) = (capture.clone(), tx.clone());
    std::thread::spawn(move || done.send(Event::Started(starting.start())));
    std::thread::spawn(move || while tx.send(Event::Signal(signals.wait())).is_ok() {});

    let save = || match capture.save_clip(o.seconds, None) {
        Some(p) => clip_saved(&*tools.runner, &p),
        None => log::warn!("Buffer still filling — {:.1}s available.", capture.ready_s()),
    };
    let mut save_at = None;
    let mut started = false;
    loop {
        let wait = save_at.map_or(Duration::from_secs(1), |t: Instant| {
            t.saturating_duration_since(Instant::now()).min(Duration::from_secs(1))
        });
        match events.recv_timeout(wait) {
            Ok(Event::Started(r)) => {
                r?;
                started = true;
                let name = game(false).map_or(String::new(), |g| format!(" ({g})"));
                log::info!("Capturing{name} — keeping {:.0}s of history.", o.history);
                if let Some(d) = o.save_after {
                    log::info!("Saving one clip in {}s…", d.as_secs());
                    save_at = Some(Instant::now() + d);
                } else {
                    let (s, pid) = (o.seconds, std::process::id());
                    log::info!("Send SIGUSR1 to save the last {s:.0}s:  kill -USR1 {pid}");
                }
            }
            Ok(Event::Signal(libc::SIGUSR1)) => save(),
            Ok(Event::Signal(_)) | Err(RecvTimeoutError::Disconnected) => break,
            Err(RecvTimeoutError::Timeout) => {
                if let Some(why) = capture.failure() {
                    return Err(CaptureError::Failed(why));
                }
                if save_at.is_some_and(|t| t <= Instant::now()) {
                    save();
                    break;
                }
            }
        }
    }
    capture.stop();
    if !started {
        // Let it take the picker down.
        let _ = events.recv_timeout(Duration::from_secs(1));
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn of(args: &str) -> Result<Options, String> {
        parse(args.split_whitespace().map(String::from))
    }

    #[test]
    fn command_line() {
        let o = of("").unwrap();
        assert_eq!((o.seconds, o.history, o.fps, o.bitrate, o.window), (30.0, 90.0, None, 20000, None));
        let o = of("--seconds 15.5 -history=60 --fps 30 --window --save-after 2.9 -v").unwrap();
        assert_eq!((o.seconds, o.history, o.fps, o.window), (15.5, 60.0, Some(30), Some(true)));
        assert_eq!((o.save_after, o.verbose), (Some(Duration::from_secs(2)), true));
        assert_eq!(of("--window=false --fps 0").unwrap().window, Some(false));
        assert!(of("--forget").unwrap().forget && of("-h").unwrap().help);
        for bad in ["--nope", "x", "--seconds", "--seconds x", "--fps -1", "--window=x", "--history nan"] {
            assert!(of(bad).is_err(), "{bad}");
        }
    }
}
