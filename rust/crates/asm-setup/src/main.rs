//! asm-setup: run by each user after installing ASM. It takes no options.

use log::{LevelFilter, Log, Metadata, Record};
use std::process::ExitCode;

/// Warnings go between the lines of the setup, without a time or a level.
struct Warnings;

impl Log for Warnings {
    fn enabled(&self, m: &Metadata) -> bool {
        m.level() <= log::Level::Warn
    }
    fn log(&self, r: &Record) {
        if self.enabled(r.metadata()) {
            eprintln!("{}", r.args());
        }
    }
    fn flush(&self) {}
}

fn main() -> ExitCode {
    if log::set_logger(&Warnings).is_ok() {
        log::set_max_level(LevelFilter::Warn);
    }
    match asm_setup::System::real().set_up(&mut std::io::stdout()) {
        Ok(()) => ExitCode::SUCCESS,
        Err(e) => {
            let message = e.to_string();
            if !message.is_empty() {
                eprintln!("{message}");
            }
            ExitCode::from(e.exit_code())
        }
    }
}
