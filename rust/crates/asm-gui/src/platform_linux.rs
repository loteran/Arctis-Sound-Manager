//! What comes before the main loop on Linux: the display and GTK.

use asm_base::{Cmd, ExecRunner, Runner};
use std::process::ExitCode;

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

fn has_display() -> bool {
    ["DISPLAY", "WAYLAND_DISPLAY"]
        .iter()
        .any(|v| std::env::var_os(v).is_some_and(|v| !v.is_empty()))
}

/// Call it before any thread starts. True: the window is to be opened.
pub fn prepare() -> bool {
    crate::rescue::prepare()
}

/// Connects to the display.
pub fn connect() -> Result<(), ExitCode> {
    if !has_display() {
        eprint!("{NO_DISPLAY}");
        return Err(ExitCode::from(2));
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
        return Err(ExitCode::from(4));
    }
    Ok(())
}
