//! asm-gui's command line, and what comes before the main loop.

use crate::app::{self, Launch};
use crate::backend::{Backend, Shared};
use crate::ipc::{self, Command};
use asm_base::{Cmd, ExecRunner, Runner, VERSION, logging};
use std::process::ExitCode;
use std::sync::Arc;

const USAGE: &str = "\
Usage: asm-gui [options] [arctis-asm://URL]
  --systray             start in the tray without opening the window (autostart)
  --page NAME           page to open first (home, equalizer, headset, dac, clips, settings, help)
  --serve-only          print the URL and serve without opening a window
  --no-enforce-systemd  do not enforce the daemon's systemd unit
  --restart             ask the running GUI to restart on the code now on disk
                        (used by package upgrades); starts nothing if none is running
  -v, --verbose         more log messages (up to -vvvv)
  --version             print the version and exit
";

const NO_DISPLAY: &str = "\
asm-gui: cannot start — no graphical session is active.

Neither $DISPLAY (X11 / XLibre / Xorg) nor $WAYLAND_DISPLAY (Wayland)
is set in this shell. asm-gui needs a running desktop session.

Common causes:
  1. Launched from a TTY or SSH without display forwarding.
     Open a terminal inside your desktop session, or use ssh -X.
  2. Autostart fired before the compositor was ready (typical on
     minimal WMs like i3/openbox/XLibre on Artix + dinit).
     Re-login, or run `asm-gui --systray &` once the WM is up.
  3. asm-setup has not been run yet — run it from your desktop
     session to configure autostart and PipeWire configs.
";

const NO_GTK: &str = "asm-gui: GTK failed to initialize — check that GDK_BACKEND matches your \
                      session (WAYLAND_DISPLAY → wayland, DISPLAY → x11).\n";

#[derive(Debug, Default, PartialEq)]
struct Args {
    systray: bool,
    page: String,
    serve_only: bool,
    no_enforce_systemd: bool,
    restart: bool,
    version: bool,
    help: bool,
    verbose: i64,
    url: String,
}

/// Options have one dash or two; the first other argument is the URL.
fn parse(args: impl IntoIterator<Item = String>) -> Result<Args, String> {
    let mut a = Args::default();
    let mut args = args.into_iter();
    while let Some(arg) = args.next() {
        let name = arg.strip_prefix("--").or_else(|| arg.strip_prefix('-')).unwrap_or_default();
        let (name, value) = match name.split_once('=') {
            Some((n, v)) => (n, Some(v.to_string())),
            None => (name, None),
        };
        match name {
            "page" => {
                let value = value.or_else(|| args.next());
                a.page = value.ok_or("--page needs the name of a page")?;
                continue;
            }
            "" => {
                a.url = if arg == "--" { args.next().unwrap_or_default() } else { arg };
                break;
            }
            _ if value.is_some() => return Err(format!("{arg}: no value expected")),
            "systray" => a.systray = true,
            "serve-only" => a.serve_only = true,
            "no-enforce-systemd" => a.no_enforce_systemd = true,
            "restart" => a.restart = true,
            "version" => a.version = true,
            "h" | "help" => a.help = true,
            "verbose" => a.verbose += 1,
            vs if vs.bytes().all(|b| b == b'v') => a.verbose += vs.len() as i64,
            _ => return Err(format!("unknown option {arg}")),
        }
    }
    Ok(a)
}

fn has_display() -> bool {
    ["DISPLAY", "WAYLAND_DISPLAY"]
        .iter()
        .any(|v| std::env::var_os(v).is_some_and(|v| !v.is_empty()))
}

/// Runs asm-gui with these arguments (without the program's name).
/// `backend` is only made when there is something to serve.
pub fn run(
    args: impl IntoIterator<Item = String>, backend: impl FnOnce(&Shared) -> Arc<dyn Backend>,
) -> ExitCode {
    let args = match parse(args) {
        Ok(a) => a,
        Err(e) => {
            eprint!("asm-gui: {e}\n{USAGE}");
            return ExitCode::from(2);
        }
    };
    if args.help {
        print!("{USAGE}");
        return ExitCode::SUCCESS;
    }
    if args.version {
        println!("{VERSION}");
        return ExitCode::SUCCESS;
    }
    // Before any display is touched: package scripts call this.
    if args.restart {
        let found = ipc::send(&ipc::socket_path(), &Command::Restart);
        return if found { ExitCode::SUCCESS } else { ExitCode::FAILURE };
    }
    let reopen = crate::rescue::prepare();
    logging::init(logging::Style::Text, logging::env_level((50 - 10 * args.verbose).max(10)));
    let start = || {
        let shared = Shared::new();
        let backend = backend(&shared);
        if !args.page.is_empty() {
            backend.set_start_page(&args.page);
        }
        backend.start().map(|served| (shared, backend, served))
    };

    if args.serve_only {
        return match start() {
            // Kept: what they hold serves the pages.
            Ok((_shared, _backend, served)) => {
                println!("{}", served.url);
                loop {
                    std::thread::park();
                }
            }
            Err(e) => fail(&e),
        };
    }
    if !has_display() {
        eprint!("{NO_DISPLAY}");
        return ExitCode::from(2);
    }
    // The desktop entry's name: the portals and the compositor know the
    // window, and the clip shortcut, by it.
    gtk::glib::set_prgname(Some("ArctisManager"));
    gtk::glib::set_application_name(crate::tray::APP_NAME);
    if gtk::init().is_err() {
        eprint!("{NO_GTK}");
        let notify = [
            "notify-send", "--urgency=critical", "--app-name=asm-gui",
            "Arctis Sound Manager cannot start", NO_GTK,
        ];
        let _ = ExecRunner.run(&Cmd::new(&notify).timeout(5.0));
        return ExitCode::from(4);
    }

    let command = Command::from_launch(args.systray, &args.url);
    let listener = match ipc::claim(&ipc::socket_path(), &command) {
        Ok(Some(l)) => Some(Arc::new(l)),
        Ok(None) => return ExitCode::SUCCESS,
        Err(e) => {
            log::warn!(
                "Could not listen on the single-instance socket ({e}) — a later launch will not \
                 be able to reach this window."
            );
            None
        }
    };
    let (shared, backend, served) = match start() {
        Ok(s) => s,
        Err(e) => {
            if let Some(l) = listener {
                l.close();
            }
            return fail(&e);
        }
    };
    app::run(Launch {
        systray: args.systray && !reopen,
        url: args.url,
        enforce_systemd: !args.no_enforce_systemd,
        shared,
        backend,
        served,
        listener,
    });
    // Other threads still run; the exit handlers of the libraries they use
    // must not.
    // SAFETY: ends the process at once, nothing of ours is left to flush.
    unsafe { libc::_exit(0) }
}

fn fail(e: &std::io::Error) -> ExitCode {
    eprintln!("asm-gui: {e}");
    ExitCode::FAILURE
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn arguments() {
        let parse = |l: &str| super::parse(l.split_whitespace().map(String::from));
        assert_eq!(parse(""), Ok(Args::default()));
        let a = parse("--systray -vv --verbose -no-enforce-systemd --page dac arctis-asm://x -z");
        let want = Args {
            systray: true, verbose: 3, no_enforce_systemd: true, page: "dac".into(),
            url: "arctis-asm://x".into(), ..Args::default()
        };
        assert_eq!(a, Ok(want));
        assert_eq!(parse("--page=clips --serve-only").unwrap().page, "clips");
        assert_eq!(parse("-- --x").unwrap().url, "--x");
        assert!(parse("--restart").unwrap().restart && parse("--version").unwrap().version);
        for bad in ["--page", "--nonsense", "--systray=1", "-vx"] {
            assert!(parse(bad).is_err(), "{bad}");
        }
    }
}
