//! The tray, the OSD and the main window of Arctis Sound Manager. The pages
//! in the window, and what they do, are the [`Backend`]'s.
//!
//! On Linux these are GTK's and StatusNotifierItem's, on macOS AppKit's.

mod backend;
pub mod cli;
mod i18n;
mod ipc;
mod launch;
mod settings;
#[cfg(test)]
mod testutil;
mod upgrade;

#[cfg(target_os = "linux")]
mod app;
#[cfg(target_os = "linux")]
mod mainloop;
#[cfg(target_os = "linux")]
mod osd;
#[cfg(target_os = "linux")]
#[path = "platform_linux.rs"]
mod platform;
#[cfg(target_os = "linux")]
mod rescue;
#[cfg(target_os = "linux")]
mod tray;
#[cfg(target_os = "linux")]
mod unit;
#[cfg(target_os = "linux")]
mod window;

#[cfg(target_os = "macos")]
#[path = "macos/app.rs"]
mod app;
#[cfg(target_os = "macos")]
#[path = "macos/mainloop.rs"]
mod mainloop;
#[cfg(target_os = "macos")]
#[path = "macos/menubar.rs"]
mod menubar;
/// No bar floats over the screen here; the tray's texts know of a mix.
#[cfg(target_os = "macos")]
#[path = "osd/style.rs"]
#[allow(dead_code)]
mod osd;
#[cfg(target_os = "macos")]
#[path = "macos/platform.rs"]
mod platform;
#[cfg(target_os = "macos")]
#[path = "macos/tray.rs"]
mod tray;
#[cfg(target_os = "macos")]
#[path = "macos/window.rs"]
mod window;

pub use backend::{Backend, Served, Shared};
