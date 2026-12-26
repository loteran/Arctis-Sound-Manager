//! Drives one connected headset: init sequence, settings and their readback,
//! status, on-device equaliser, diagnostics.

mod attach;
mod engine;
mod eq;
mod probe;
mod store;

pub use asm_general::{atomic_write, settings_dir};
pub use attach::{AttachError, attach, connected};
pub use engine::{Engine, Parts};
pub use eq::{eq_bands_file, sanitise_eq_bands};
pub use store::Store;

use std::sync::{Mutex, MutexGuard, PoisonError};

fn lock<T>(m: &Mutex<T>) -> MutexGuard<'_, T> {
    m.lock().unwrap_or_else(PoisonError::into_inner)
}

/// "06 20 0a".
fn hexed(b: &[u8]) -> String {
    b.iter().map(|x| format!("{x:02x}")).collect::<Vec<_>>().join(" ")
}

#[cfg(test)]
mod tests;
