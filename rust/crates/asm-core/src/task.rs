//! Background work whose failure stays its own.

use std::any::Any;
use std::panic::{AssertUnwindSafe, catch_unwind};
use std::time::Duration;

const RESTART_AFTER: Duration = Duration::from_secs(5);

fn message(panic: &(dyn Any + Send)) -> &str {
    let text = panic.downcast_ref::<&str>().copied();
    text.or_else(|| panic.downcast_ref::<String>().map(String::as_str)).unwrap_or("unknown reason")
}

/// Runs `f`; a panic in it is logged and gives None.
pub fn guarded<T>(name: &str, f: impl FnOnce() -> T) -> Option<T> {
    catch_unwind(AssertUnwindSafe(f))
        .inspect_err(|p| log::error!("{name} failed unexpectedly: {}", message(p.as_ref())))
        .ok()
}

/// Runs `f` once on a thread of its own.
pub fn spawn(name: &'static str, f: impl FnOnce() + Send + 'static) {
    let thread = std::thread::Builder::new().name(name.into());
    if let Err(e) = thread.spawn(move || guarded(name, f)) {
        log::error!("{name}: no thread for it: {e}");
    }
}

/// Runs the loop `f` on a thread of its own, and again when it panics.
pub fn supervise(name: &'static str, f: impl Fn() + Send + 'static) {
    spawn(name, move || {
        while guarded(name, &f).is_none() {
            std::thread::sleep(RESTART_AFTER);
            log::warn!("{name}: starting it again");
        }
    });
}
