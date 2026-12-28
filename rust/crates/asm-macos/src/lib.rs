//! What macOS has in place of PipeWire, logind and systemd. Empty elsewhere.
#![cfg(target_os = "macos")]
// The 0.7071 of the Linux filters, to the digit.
#![allow(clippy::approx_constant)]

pub mod appearance;
pub mod bus;
pub mod commands;
pub mod coreaudio;
pub mod dsp;
#[cfg(any(test, feature = "fake"))]
pub mod fake;
pub mod notify;
pub mod power;
pub mod presence;
mod privacy;
pub mod processes;
pub mod routing;
pub mod service;
pub mod softeq;
pub mod system;
