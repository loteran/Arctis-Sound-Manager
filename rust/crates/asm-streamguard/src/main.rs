//! asm-stream-guard: keeps audio that is not on an allowed Arctis channel
//! out of Discord's screen share. Takes no arguments (any given are
//! ignored); configured by ~/.config/arctis_manager/stream_guard.json.

use asm_base::{assets, logging, singleton};
use asm_pwlive::Live;
use asm_streamguard::{config_file, pid_file, service::Guard};
use std::path::Path;
use std::process::ExitCode;
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};

const EXE: &str = "asm-stream-guard";

fn main() -> ExitCode {
    // Before any thread exists, so all of them inherit the mask.
    let signals = asm_base::run::block_signals(&[libc::SIGINT, libc::SIGTERM]);
    logging::init(logging::Style::Bracket, logging::env_level(20));
    let home = assets::home();
    let pid = pid_file(&home);
    match singleton::acquire(&pid, &[EXE], Path::new("/proc"), std::process::id().into()) {
        Ok(true) => {}
        Ok(false) => return ExitCode::SUCCESS,
        Err(e) => {
            log::error!("{}: {e}", pid.display());
            return ExitCode::FAILURE;
        }
    }

    let live = Live::start();
    let stop = Arc::new(AtomicBool::new(false));
    std::thread::spawn({
        let (stop, wake) = (stop.clone(), live.waker());
        move || {
            signals.wait();
            stop.store(true, Ordering::Relaxed);
            wake();
        }
    });
    asm_watch::start("guard");
    Guard::new(live, config_file(&home)).run(&stop);
    singleton::release(&pid);
    ExitCode::SUCCESS
}
