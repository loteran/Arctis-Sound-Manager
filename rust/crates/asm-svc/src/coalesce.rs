//! Several processes may ask for a filter-chain restart at once; a lock and a
//! time stamp in the runtime directory merge them into one (#233).

use asm_base::{Clock, pyfmt};
use std::fs::{File, TryLockError};
use std::path::Path;

pub const LOCK: &str = "asm-filter-chain-restart.lock";
pub const STAMP: &str = "asm-filter-chain-restart.stamp";
pub const WINDOW: f64 = 0.3;
const MIN_INTERVAL: f64 = 2.0;

/// False when a restart is being decided elsewhere or has just happened.
/// Waits `WINDOW` so that the configurations of one burst are all written.
pub fn should_restart(dir: &Path, clock: &dyn Clock) -> bool {
    let lock = std::fs::create_dir_all(dir)
        .and_then(|()| File::options().create(true).write(true).truncate(false).open(dir.join(LOCK)));
    let lock = match lock {
        Ok(f) => f,
        Err(e) => {
            log::warn!("service_control: could not open filter-chain coalescing lock: {e}");
            return true;
        }
    };
    // Released when the file is closed.
    match lock.try_lock() {
        Ok(()) => {}
        Err(TryLockError::WouldBlock) => return false,
        Err(TryLockError::Error(e)) => {
            log::warn!("service_control: could not take filter-chain coalescing lock: {e}");
            return true;
        }
    }
    let stamp = dir.join(STAMP);
    let last = std::fs::read_to_string(&stamp).ok().and_then(|s| pyfmt::parse_float(&s));
    // A stamp in the future (the clock was set back) is no recent restart.
    if last.is_some_and(|t| (0.0..MIN_INTERVAL).contains(&(clock.wall() - t))) {
        return false;
    }
    clock.sleep(WINDOW);
    if let Err(e) = std::fs::write(&stamp, pyfmt::float(clock.wall())) {
        log::debug!("service_control: could not update filter-chain restart stamp: {e}");
    }
    true
}
