//! The tray, the OSD and the main window of Arctis Sound Manager. The pages
//! in the window, and what they do, are the [`Backend`]'s.

mod app;
mod backend;
pub mod cli;
mod i18n;
mod ipc;
mod mainloop;
mod osd;
mod rescue;
mod settings;
#[cfg(test)]
mod testutil;
mod tray;
mod unit;
mod upgrade;
mod window;

pub use backend::{Backend, Served, Shared};
