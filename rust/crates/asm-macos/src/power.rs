//! Sleep and wake, which logind tells on Linux.

use objc2_core_foundation::{CFRunLoop, kCFRunLoopDefaultMode};
use objc2_io_kit::{
    IOAllowPowerChange, IONotificationPort, IONotificationPortRef, IORegisterForSystemPower, io_connect_t, io_object_t,
    io_service_t,
};
use std::cell::Cell;
use std::ffi::c_void;
use std::panic::{AssertUnwindSafe, catch_unwind};
use std::sync::mpsc;
use std::sync::Arc;
use std::time::Duration;

// iokit_common_msg() of IOMessage.h, macros the bindings leave out.
const CAN_SLEEP: u32 = 0xE000_0270;
const WILL_SLEEP: u32 = 0xE000_0280;
const WILL_NOT_SLEEP: u32 = 0xE000_0290;
const POWERED_ON: u32 = 0xE000_0300;

/// The Mac waits 30 s for an answer; the lid is closed long before.
const PREPARE: Duration = Duration::from_secs(10);

pub trait Sleeper: Send + Sync + 'static {
    fn sleep(&self);
    fn wake(&self);
}

struct Watch {
    sleeper: Arc<dyn Sleeper>,
    port: Cell<io_connect_t>,
    slept: Cell<bool>,
}

impl Watch {
    /// Whether the message waits for an answer.
    fn on(&self, message: u32) -> bool {
        match message {
            CAN_SLEEP => return true,
            WILL_SLEEP => {
                self.slept.set(true);
                // On a thread of its own, as a hanging headset may not keep
                // the Mac awake.
                let ((done, finished), sleeper) = (mpsc::channel::<()>(), self.sleeper.clone());
                std::thread::spawn(move || {
                    sleeper.sleep();
                    drop(done);
                });
                if finished.recv_timeout(PREPARE) == Err(mpsc::RecvTimeoutError::Timeout) {
                    log::warn!("The headset was not released in time; the Mac sleeps anyway");
                }
                return true;
            }
            WILL_NOT_SLEEP | POWERED_ON if self.slept.replace(false) => self.sleeper.wake(),
            _ => {}
        }
        false
    }
}

unsafe extern "C-unwind" fn on_power(watch: *mut c_void, _: io_service_t, message: u32, argument: *mut c_void) {
    // SAFETY: `run` passes a Watch it keeps, and only its thread is here.
    let watch = unsafe { &*watch.cast::<Watch>() };
    let waits = catch_unwind(AssertUnwindSafe(|| watch.on(message))).unwrap_or(message == WILL_SLEEP);
    if waits {
        // The argument is the number of the question.
        let _ = IOAllowPowerChange(watch.port.get(), argument as isize);
    }
}

/// Tells `sleeper` for as long as the process lives. Ends only when macOS
/// does not say.
pub fn run(sleeper: Arc<dyn Sleeper>) {
    let watch = Watch { sleeper, port: Cell::new(0), slept: Cell::new(false) };
    let mut port: IONotificationPortRef = std::ptr::null_mut();
    let mut notifier: io_object_t = 0;
    // SAFETY: the out parameters are ours. `watch` lives as long as this
    // thread, and calls come only from its run loop below.
    let connection = unsafe {
        IORegisterForSystemPower(std::ptr::from_ref(&watch).cast_mut().cast(), &mut port, Some(on_power), &mut notifier)
    };
    if connection == 0 {
        return log::warn!("macOS does not tell when it sleeps: the headset may need a replug after a wake");
    }
    watch.port.set(connection);
    // SAFETY: the port was just made.
    let source = unsafe { IONotificationPort::run_loop_source(port) };
    if let (Some(run_loop), Some(source)) = (CFRunLoop::current(), source) {
        // SAFETY: a constant of the system.
        run_loop.add_source(Some(&source), unsafe { kCFRunLoopDefaultMode });
        CFRunLoop::run();
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::Mutex;

    #[derive(Default)]
    struct Log(Mutex<Vec<&'static str>>);
    impl Sleeper for Log {
        fn sleep(&self) {
            self.0.lock().unwrap().push("sleep");
        }
        fn wake(&self) {
            self.0.lock().unwrap().push("wake");
        }
    }

    #[test]
    fn each_sleep_has_one_wake() {
        let log = Arc::new(Log::default());
        let watch = Watch { sleeper: log.clone(), port: Cell::new(0), slept: Cell::new(false) };
        let answered: Vec<u32> = [CAN_SLEEP, POWERED_ON, WILL_SLEEP, 0xE000_0320, POWERED_ON, POWERED_ON, WILL_SLEEP, WILL_NOT_SLEEP]
            .into_iter()
            .filter(|m| watch.on(*m))
            .collect();
        assert_eq!(answered, [CAN_SLEEP, WILL_SLEEP, WILL_SLEEP]);
        assert_eq!(*log.0.lock().unwrap(), ["sleep", "wake", "sleep", "wake"]);
    }
}
