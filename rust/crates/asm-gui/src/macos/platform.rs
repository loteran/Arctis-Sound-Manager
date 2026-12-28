//! What comes before the main loop on macOS: the session bus.

use crate::backend::Shared;
use asm_base::{RealClock, assets};
use asm_macos::commands::OwnCommands;
use asm_macos::bus;
use std::process::ExitCode;
use std::sync::Arc;

/// Call it before any thread starts. True: the window is to be opened.
pub fn prepare() -> bool {
    // SAFETY: the caller's word, no other thread reads the environment.
    unsafe { bus::prepare() };
    false
}

/// A Mac's GUI needs nothing else.
pub fn connect() -> Result<(), ExitCode> {
    Ok(())
}

impl Shared {
    pub(crate) fn new() -> Shared {
        let tools = asm_pw::Tools::with(Arc::new(OwnCommands), Arc::new(RealClock), assets::config_dir());
        Shared { tools: Arc::new(tools), services: Arc::new(asm_svc::Controller::new()) }
    }
}
