//! Handing work to the main thread, the only one that touches AppKit.

use dispatch2::DispatchQueue;
use objc2::MainThreadMarker;
use objc2_app_kit::NSApplication;
use std::time::Duration;

/// Runs `f` on the main thread, soon; from any thread.
pub fn post(f: impl FnOnce(MainThreadMarker) + Send + 'static) {
    DispatchQueue::main().exec_async(move || match MainThreadMarker::new() {
        Some(main) => f(main),
        None => log::error!("the main queue left the main thread"),
    });
}

/// The same after a while.
pub fn later(delay: Duration, f: impl FnOnce(MainThreadMarker) + Send + 'static) {
    std::thread::spawn(move || {
        std::thread::sleep(delay);
        post(f);
    });
}

/// Ends the process, as "Quit" does.
pub fn quit() {
    post(|main| NSApplication::sharedApplication(main).terminate(None));
}
