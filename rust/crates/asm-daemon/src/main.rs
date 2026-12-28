//! asm-daemon: drives the headset, carries its channels, and answers the GUI
//! on the session bus.

#[cfg(not(target_os = "macos"))]
#[path = "start_linux.rs"]
mod platform;
#[cfg(target_os = "macos")]
#[path = "start_macos.rs"]
mod platform;
mod verify;

use asm_base::{VERSION, assets, logging, run};
use asm_devstate::State as DeviceState;
use asm_profile::Profile;
use std::process::ExitCode;
use std::sync::{Arc, LazyLock};

/// Which nodes the headset plays through, for the whole process.
static DEVICE: LazyLock<DeviceState> = LazyLock::new(DeviceState::default);

const USAGE: &str = "\
Usage: asm-daemon [options]
  --verify-setup      run preflight checks and exit
  --version           print the version and exit
  --bus-name <name>   D-Bus name to claim";

struct Options {
    verify: bool,
    bus_name: String,
}

fn options(args: impl Iterator<Item = String>) -> Result<Options, ExitCode> {
    let mut out = Options { verify: false, bus_name: asm_dbussvc::BUS_NAME.into() };
    let mut args = args.skip(1);
    while let Some(arg) = args.next() {
        let name = arg.strip_prefix("--").or(arg.strip_prefix('-')).unwrap_or_default();
        let (name, value) = name.split_once('=').map_or((name, None), |(n, v)| (n, Some(v.to_string())));
        match name {
            "verify-setup" => out.verify = true,
            "version" => {
                println!("{VERSION}");
                return Err(ExitCode::SUCCESS);
            }
            "h" | "help" => {
                println!("{USAGE}");
                return Err(ExitCode::SUCCESS);
            }
            "bus-name" => match value.or_else(|| args.next()) {
                Some(v) => out.bus_name = v,
                None => {
                    eprintln!("--bus-name needs a name\n{USAGE}");
                    return Err(ExitCode::from(2));
                }
            },
            _ => {
                eprintln!("unknown argument: {arg}\n{USAGE}");
                return Err(ExitCode::from(2));
            }
        }
    }
    Ok(out)
}

fn load_profiles() -> Vec<Arc<Profile>> {
    let (profiles, errors) = asm_profile::load_all(&asm_profile::default_dirs(assets::devices()));
    for e in errors {
        log::error!("skipping invalid device YAML: {e}");
    }
    profiles
}

fn main() -> ExitCode {
    let options = match options(std::env::args()) {
        Ok(o) => o,
        Err(code) => return code,
    };
    logging::init(logging::Style::Text, logging::env_level(20));
    if options.verify {
        return verify::run();
    }
    // Before any thread exists, so all of them inherit the mask.
    let signals = run::block_signals(&[libc::SIGINT, libc::SIGTERM]);
    #[allow(clippy::let_unit_value)] // a Mac has none
    let config_name = platform::prepare();
    std::panic::set_hook(Box::new(|p| {
        let report = format!("{p}\n\n{}", std::backtrace::Backtrace::force_capture());
        log::error!("{report}");
        // The daemon outlives any other thread.
        if std::thread::current().name() == Some("main") {
            asm_bugreport::Machine::new().write_crash_report(&report, "daemon");
        }
    }));
    log::info!("-------------------------------");
    log::info!("- Arctis Sound Manager is starting. -");
    log::info!("-{:>27}  -", VERSION);
    log::info!("-------------------------------");
    platform::serve(options, signals, config_name)
}
