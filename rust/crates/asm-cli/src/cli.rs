//! The system as asm-cli sees it, and what each command runs.

use crate::args::{Matches, Stop};
use crate::bus::{self, BusError};
use crate::help::Screen;
use crate::remote::{self, Ask};
use crate::spec;
use asm_base::value::JsonError;
use asm_base::{Clock, Cmd, ExecRunner, Output, RealClock, RunError, Runner, assets, pyfmt};
use asm_bugreport::{Machine, os_error_with_path};
use asm_svc::{Init, Lookup, Which, system_which};
use asm_udevcheck::{RULES_PATHS, UACCESS_RULES_PATHS};
use std::cell::RefCell;
use std::io::{self, IsTerminal, Write};
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::time::{Duration, Instant};

const VENDOR: i64 = 0x1038;

/// Why a command ended early.
#[derive(Debug, PartialEq, Eq)]
pub enum Halt {
    Exit(i32),
    /// What went wrong, as the last line of a traceback.
    Crash(String),
}

pub type Done<T = ()> = Result<T, Halt>;

/// Ends the command when a file operation fails.
pub trait OnFile<T> {
    fn on(self, path: &Path) -> Done<T>;
}

impl<T> OnFile<T> for io::Result<T> {
    fn on(self, path: &Path) -> Done<T> {
        self.map_err(|e| Halt::Crash(os_error_with_path(&e, &path.to_string_lossy())))
    }
}

type Interactive = Box<dyn Fn(&[String], Option<f64>) -> Result<i32, RunError>>;
type Bus = Box<dyn Fn(&str, &str, f64) -> Result<String, BusError>>;
type Asset = Box<dyn Fn(&str, &str) -> PathBuf>;
type Window = Box<dyn Fn(Ask) -> Result<asm_base::Value, String>>;
/// Whether a file may be accessed so (`libc::R_OK`, `W_OK`).
type Access = fn(&Path, libc::c_int) -> bool;
type ResetUsb = Box<dyn Fn(&str) -> io::Result<()>>;

pub struct Cli {
    pub args: Vec<String>,
    pub prog: String,
    pub version: String,
    pub out: RefCell<Box<dyn Write>>,
    pub err: RefCell<Box<dyn Write>>,
    pub lookup: Lookup,
    pub which: Which,
    pub home: PathBuf,
    pub euid: u32,
    pub stdin_is_terminal: bool,
    pub stdout_is_terminal: bool,
    /// Of the terminal, 0 without one.
    pub columns: i64,
    pub runner: Arc<dyn Runner>,
    /// Runs a command on this terminal.
    pub interactive: Interactive,
    pub bus: Bus,
    pub change_setting: fn(&str, asm_base::Value) -> Result<(), String>,
    /// What the window's code does.
    pub window: Window,
    pub may: Access,
    pub clock: Arc<dyn Clock>,
    pub init: Init,
    pub temp_dir: PathBuf,
    pub sys_usb: PathBuf,
    pub dev_usb: PathBuf,
    pub docker_marker: PathBuf,
    pub device_dirs: Vec<PathBuf>,
    pub rules_paths: Vec<String>,
    pub uaccess_rules_paths: Vec<String>,
    pub udev_rules_valid: fn() -> bool,
    /// A file that comes with ASM, "" for the directory it is in.
    pub asset: Asset,
    pub reset_usb: ResetUsb,
    pub program: String,
    pub kernel: String,
    pub hostname: String,
    pub machine: Machine,
    /// `diagnose` looks at the Mac; not in the tests, shared with Linux.
    #[cfg(target_os = "macos")]
    pub on_mac: bool,
}

fn terminal_columns() -> i64 {
    // SAFETY: the request only writes to `size`, for which all zeroes is a
    // valid value.
    unsafe {
        let mut size: libc::winsize = std::mem::zeroed();
        libc::ioctl(1, libc::TIOCGWINSZ, &mut size);
        size.ws_col.into()
    }
}

fn interactive(argv: &[String], timeout: Option<f64>) -> Result<i32, RunError> {
    use std::os::unix::process::ExitStatusExt;
    let program = argv.first().ok_or_else(|| RunError::Other("empty argv".into()))?;
    let failed = |e: io::Error| match e.kind() {
        io::ErrorKind::NotFound => RunError::NotFound(program.clone()),
        _ => RunError::Other(format!("{program}: {e}")),
    };
    let mut child = std::process::Command::new(program).args(&argv[1..]).spawn().map_err(failed)?;
    let end = timeout.map(|t| Instant::now() + Duration::from_secs_f64(t));
    let status = match end {
        None => child.wait().map_err(failed)?,
        Some(end) => loop {
            if let Some(status) = child.try_wait().map_err(failed)? {
                break status;
            }
            if Instant::now() >= end {
                // It may have ended just now.
                let _ = child.kill();
                let _ = child.wait();
                return Err(RunError::Timeout(program.clone()));
            }
            std::thread::sleep(Duration::from_millis(50));
        },
    };
    Ok(status.code().unwrap_or_else(|| -status.signal().unwrap_or(1)))
}

fn proc_kernel(name: &str) -> String {
    let text = std::fs::read_to_string(format!("/proc/sys/kernel/{name}")).unwrap_or_default();
    pyfmt::strip(&text).into()
}

/// Whoever reads the output may stop doing so.
fn printed(result: io::Result<()>) -> Done<i32> {
    let result = result.or_else(|e| if e.kind() == io::ErrorKind::BrokenPipe { Ok(()) } else { Err(e) });
    result.on(Path::new("<stdout>")).map(|()| 0)
}

/// `JSONDecodeError('Expecting value: line 1 column 1 (char 0)')`
pub fn json_error(text: &str, e: &JsonError) -> String {
    let before = text.get(..e.pos).unwrap_or(text);
    let line = before.matches('\n').count() + 1;
    let column = before.rsplit('\n').next().unwrap_or("").chars().count() + 1;
    let message = format!("{}: line {line} column {column} (char {})", e.msg, before.chars().count());
    format!("JSONDecodeError({})", pyfmt::repr_str(&message))
}

impl Cli {
    pub fn real() -> Self {
        let mut args = std::env::args_os().map(|a| a.to_string_lossy().into_owned());
        let prog = args.next().unwrap_or_default();
        let lookup: Lookup = Arc::new(|k| std::env::var(k).ok());
        let which = system_which();
        let home = assets::home();
        // SAFETY: geteuid only returns a number.
        let euid = unsafe { libc::geteuid() };
        let user_dirs = asm_bugreport::user_device_dirs(&home.to_string_lossy(), euid, &lookup);
        let program = std::env::current_exe().and_then(|p| p.canonicalize()).unwrap_or_default();
        Cli {
            args: args.collect(),
            prog: prog.rsplit('/').next().unwrap_or("asm-cli").into(),
            version: asm_base::VERSION.into(),
            out: RefCell::new(Box::new(io::stdout())),
            err: RefCell::new(Box::new(io::stderr())),
            init: asm_svc::detect_init(&which),
            lookup,
            which,
            home,
            euid,
            stdin_is_terminal: io::stdin().is_terminal(),
            stdout_is_terminal: io::stdout().is_terminal(),
            columns: terminal_columns(),
            runner: Arc::new(ExecRunner),
            interactive: Box::new(interactive),
            bus: Box::new(bus::call),
            change_setting: crate::watch::change_setting,
            window: Box::new(remote::ask_window),
            may: crate::udev::access,
            clock: Arc::new(RealClock),
            temp_dir: std::env::temp_dir(),
            sys_usb: "/sys/bus/usb/devices".into(),
            dev_usb: "/dev/bus/usb".into(),
            docker_marker: "/.dockerenv".into(),
            device_dirs: user_dirs.into_iter().map(PathBuf::from).chain([assets::devices()]).collect(),
            rules_paths: RULES_PATHS.map(String::from).into(),
            uaccess_rules_paths: UACCESS_RULES_PATHS.map(String::from).into(),
            udev_rules_valid: || asm_udevcheck::status() == asm_udevcheck::Status::Ok,
            asset: Box::new(|dir, name| assets::dir("", dir).join(name)),
            reset_usb: Box::new(asm_hidraw::reset_usb),
            program: program.to_string_lossy().into_owned(),
            kernel: proc_kernel("osrelease"),
            hostname: proc_kernel("hostname"),
            machine: Machine::new(),
            #[cfg(target_os = "macos")]
            on_mac: true,
        }
    }

    /// Prints a line. Nobody has to read it: a closed pipe is no error.
    pub fn say(&self, line: impl AsRef<str>) {
        let _ = writeln!(self.out.borrow_mut(), "{}", line.as_ref());
    }

    pub fn complain(&self, line: impl AsRef<str>) {
        let _ = writeln!(self.err.borrow_mut(), "{}", line.as_ref());
    }

    pub fn env(&self, name: &str) -> String {
        (self.lookup)(name).unwrap_or_default()
    }

    pub fn has(&self, command: &str) -> bool {
        (self.which)(command).is_some()
    }

    /// Runs a command and keeps what it prints.
    pub fn capture(&self, argv: &[&str], timeout: Option<f64>) -> Result<Output, RunError> {
        let cmd = Cmd::new(argv);
        self.runner.run(&if let Some(t) = timeout { cmd.timeout(t) } else { cmd })
    }

    pub fn container(&self) -> Option<String> {
        asm_svc::container_env(&self.lookup, &self.docker_marker)
    }

    fn screen(&self) -> Screen {
        let columns = pyfmt::int(&self.env("COLUMNS")).filter(|c| *c > 0);
        let terminal = if self.columns > 0 { self.columns } else { 80 };
        let color = match self.env("PYTHON_COLORS").as_str() {
            "0" => false,
            "1" => true,
            _ if !self.env("NO_COLOR").is_empty() => false,
            _ if !self.env("FORCE_COLOR").is_empty() => true,
            _ => self.env("TERM") != "dumb" && self.stdout_is_terminal,
        };
        let about = format!("Arctis Sound Manager CLI v {}", self.version);
        Screen { about, width: columns.unwrap_or(terminal) - 2, color }
    }

    pub fn parse(&self) -> Done<Matches> {
        spec::ROOT.parse(&self.prog, &self.args, &self.screen()).map_err(|stop| match stop {
            Stop::Help(text) => {
                let _ = write!(self.out.borrow_mut(), "{text}");
                Halt::Exit(0)
            }
            Stop::Usage(text) => {
                let _ = write!(self.err.borrow_mut(), "{text}");
                Halt::Exit(2)
            }
        })
    }

    /// The exit code.
    pub fn run(&self) -> i32 {
        let code = self.parse().and_then(|m| self.dispatch(&m)).unwrap_or_else(|halt| match halt {
            Halt::Exit(code) => code,
            Halt::Crash(line) => {
                self.complain(format!("Traceback (most recent call last):\n{line}"));
                1
            }
        });
        let _ = self.out.borrow_mut().flush();
        code
    }

    fn dispatch(&self, m: &Matches) -> Done<i32> {
        let vendor = m.int("vendor_id").unwrap_or(VENDOR);
        match m.commands[..] {
            ["udev", "write-rules"] => {
                let given = m.text("rules_path").map(String::from);
                let known = || {
                    let there = |p: &&String| Path::new(p).parent().is_some_and(Path::is_dir);
                    self.rules_paths.iter().find(there).cloned()
                };
                let Some(path) = given.or_else(known) else {
                    self.say("No valid rules path found. Please specify one with --rules-path.");
                    return Ok(1);
                };
                self.write_rules(&path, m.flag("create_directories"), m.flag("force"), m.flag("reload"))
            }
            ["udev", "dump-rules"] => {
                let given = m.text("devices_dir").map(|d| vec![PathBuf::from(d)]);
                let dirs = given.as_ref().unwrap_or(&self.device_dirs);
                let text = self.rules(dirs, m.flag("uaccess"))?;
                printed(self.out.borrow_mut().write_all(text.as_bytes()))
            }
            ["udev", _] => self.reload_rules(),
            ["desktop", "write"] => self.write_desktop_entries().map(|()| 0),
            ["desktop", _] => self.remove_desktop_entries().map(|()| 0),
            ["tools", "arctis-devices"] => self.list_devices(vendor).map(|()| 0),
            ["tools", "read-hardware-eq"] => Ok(self.read_hardware_eq(m.flag("json"))),
            ["tools", _] => {
                let default = self.home.join("asm-probe.json");
                self.probe(m.text("output").map_or(&default, Path::new))
            }
            ["volume"] if m.flag("list") => self.list_volumes().map(|()| 0),
            ["volume"] => self.change_volumes(m.words("args")),
            ["status"] => Ok(self.status(m.flag("json"))),
            ["cycle"] => self.cycle(m.text("channel").unwrap_or_default()),
            ["preset"] => self.preset(m.text("channel"), m.text("name"), m.flag("json")),
            ["route"] => self.route(m.text("app"), m.text("channel"), m.flag("json")),
            ["profile"] => self.profile(m.text("name"), m.flag("auto"), m.flag("json")),
            ["watch", action] => Ok(self.watch(action, m.number("duration"))),
            ["repair"] => Ok(self.repair()),
            ["usb", "reset"] => Ok(self.usb_reset(vendor)),
            ["usb", _] => Ok(self.usb_reenumerate(vendor)),
            _ => {
                let Some(path) = m.text("output") else {
                    return printed(self.diagnose(&mut *self.out.borrow_mut()));
                };
                let file = Path::new(path);
                let mut out = std::fs::File::create(file).on(file)?;
                self.diagnose(&mut out).on(file)?;
                self.say(format!("Diagnostic written to {path}"));
                Ok(0)
            }
        }
    }
}
