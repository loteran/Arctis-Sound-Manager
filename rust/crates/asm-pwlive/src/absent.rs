//! [`Live`] where there is no PipeWire.

use crate::Dump;
use std::sync::{Arc, Condvar, Mutex, PoisonError};
use std::time::Duration;

/// A graph without anything in it, that never changes.
#[derive(Default)]
pub struct Live(Arc<(Mutex<bool>, Condvar)>);

impl Live {
    pub fn start() -> Live {
        Live::default()
    }

    pub fn wait_connected(&self, _: Duration) -> bool {
        false
    }

    pub fn dump(&self) -> Option<Dump> {
        None
    }

    pub fn snapshot(&self) -> (u64, Dump) {
        (0, Dump::new())
    }

    /// Waits for `timeout`, or for the [`Live::waker`].
    pub fn wait_change(&self, _seen: u64, timeout: Duration) -> u64 {
        let (stop, changed) = &*self.0;
        let stop = stop.lock().unwrap_or_else(PoisonError::into_inner);
        drop(changed.wait_timeout_while(stop, timeout, |s| !*s));
        0
    }

    pub fn unlink(&self, _out_port: u32, _in_port: u32) -> bool {
        false
    }

    pub fn waker(&self) -> impl Fn() + Send + Sync + 'static {
        let shared = self.0.clone();
        move || {
            *shared.0.lock().unwrap_or_else(PoisonError::into_inner) = true;
            shared.1.notify_all();
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn is_empty_and_can_be_woken() {
        let live = Live::start();
        assert!(live.dump().is_none() && live.snapshot().1.is_empty());
        live.waker()();
        let started = std::time::Instant::now();
        live.wait_change(0, Duration::from_secs(60));
        assert!(started.elapsed().as_secs() < 10);
    }
}
