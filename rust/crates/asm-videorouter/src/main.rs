//! asm-video-router (installed as asm-router): the media router service.
//! Also gives games their presets (asm-gamepresets) and outputs their
//! profiles (asm-outputprofiles).
//! Takes no arguments (any given are ignored); works from
//! ~/.config/arctis_manager.

use asm_base::{ExecRunner, Runner, assets, logging, singleton};
use asm_gamepresets::Runner as GamePresets;
use asm_outputprofiles::Runner as OutputProfiles;
use asm_pulselive::PulseRunner;
use asm_pw::{Live, Tools, reconfig_marker_path};
use asm_session::DBusCaller;
use asm_videorouter::{LiveEvents, Router, ask_daemon, pid_file};
use std::path::Path;
use std::process::ExitCode;
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};

const EXE: &str = "asm-router";

fn main() -> ExitCode {
    // Before any thread exists, so all of them inherit the mask.
    let signals = asm_base::run::block_signals(&[libc::SIGINT, libc::SIGTERM]);
    logging::init(logging::Style::Bracket, logging::env_level(20));
    let pid = pid_file(&assets::home());
    // It may be installed under another name.
    let me = std::env::args().next().unwrap_or_default();
    let me = Path::new(&me).file_name().and_then(|n| n.to_str()).unwrap_or(EXE);
    match singleton::acquire(&pid, &[EXE, me], Path::new("/proc"), std::process::id().into()) {
        Ok(true) => {}
        Ok(false) => return ExitCode::SUCCESS,
        Err(e) => {
            log::error!("{}: {e}", pid.display());
            return ExitCode::FAILURE;
        }
    }

    let live = Arc::new(Live::start());
    let stop = Arc::new(AtomicBool::new(false));
    std::thread::spawn({
        let (stop, wake) = (stop.clone(), live.waker());
        move || {
            signals.wait();
            stop.store(true, Ordering::Relaxed);
            wake();
        }
    });
    let runner: Arc<dyn Runner> = Arc::new(PulseRunner::new(Arc::new(ExecRunner)));
    let tools = || {
        let mut tools = Tools::new(assets::config_dir()).with_live(live.clone());
        tools.runner = runner.clone();
        tools
    };
    // Here and not only in the tray, which the Steam Deck's Game Mode has
    // none of (#325).
    if let Err(e) = GamePresets::system(Arc::new(tools())).spawn() {
        log::warn!("Automatic game presets unavailable: {e}");
    }
    if let Err(e) = OutputProfiles::system(Arc::new(tools())).spawn() {
        log::warn!("Automatic profile per output unavailable: {e}");
    }
    asm_watch::start("router");
    let bus = DBusCaller::default();
    let mut router = Router::new(tools(), move || ask_daemon(&bus), "/proc".into(), reconfig_marker_path());
    router.run(&mut LiveEvents::new(live, stop));
    singleton::release(&pid);
    ExitCode::SUCCESS
}
