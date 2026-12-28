//! Handing work to the GTK main thread, the only one that touches GTK.

use gtk::glib;
use std::sync::mpsc;

/// Runs `f` on the main loop, soon; from any thread.
pub fn post(f: impl FnOnce() + Send + 'static) {
    glib::idle_add_once(f);
}

/// Runs `f` on the main loop and waits for its result; None when the loop
/// has ended. Never call it from the main thread.
pub fn ask<T: Send + 'static>(f: impl FnOnce() -> T + Send + 'static) -> Option<T> {
    let (tx, rx) = mpsc::channel();
    post(move || {
        let _ = tx.send(f());
    });
    rx.recv().ok()
}

pub fn quit() {
    post(|| {
        if gtk::main_level() > 0 {
            gtk::main_quit();
        }
    });
}

/// Whether one of ASM's windows has the focus. Main thread only.
pub fn window_active() -> bool {
    use gtk::prelude::*;
    gtk::Window::list_toplevels()
        .iter()
        .filter_map(|w| w.downcast_ref::<gtk::Window>())
        .any(|w| w.is_active())
}
