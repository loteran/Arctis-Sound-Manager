//! `pactl` answered in-process. macOS has no PulseAudio: there every command
//! goes to the wrapped runner, which finds no `pactl`.

#[cfg(target_os = "linux")]
mod linux;
#[cfg(target_os = "linux")]
pub use linux::*;

#[cfg(not(target_os = "linux"))]
mod absent;
#[cfg(not(target_os = "linux"))]
pub use absent::*;
