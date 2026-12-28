use asm_base::{Clock, Cmd, ExecRunner, Output, RealClock, RunError, Runner, Value, pyfmt};
use asm_svc::{Lookup, Which, system_which};
use std::ffi::CString;
use std::io;
use std::os::unix::ffi::OsStrExt;
use std::path::{Path, PathBuf};
use std::sync::Arc;

/// Everything a report looks at.
pub struct Machine {
    pub(crate) runner: Arc<dyn Runner>,
    pub(crate) clock: Arc<dyn Clock>,
    pub(crate) which: Which,
    pub(crate) lookup: Lookup,
    /// Turns seconds into a date.
    pub(crate) calendar: fn(i64) -> libc::tm,
    /// Put before the paths used.
    pub(crate) root: PathBuf,
    pub(crate) home: String,
    pub(crate) uid: u32,
    pub(crate) version: String,
    pub(crate) kernel: String,
    /// This program, for the package managers.
    pub(crate) program: String,
    /// A general setting.
    pub(crate) setting: Box<dyn Fn(&str) -> Value + Send + Sync>,
    /// Whether the desktop can share a window.
    pub(crate) screencast_portal: fn() -> bool,
    /// The section about ASM itself, from what the daemon says about it.
    pub(crate) behaviour: fn(Option<&Value>) -> Vec<String>,
    pub(crate) udev_rules_valid: Box<dyn Fn() -> bool + Send + Sync>,
}

impl Default for Machine {
    fn default() -> Self {
        Self::new()
    }
}

fn local(seconds: i64) -> libc::tm {
    // SAFETY: localtime_r only writes to `tm`, for which all zeroes is a
    // valid value.
    unsafe {
        let mut tm = std::mem::zeroed();
        libc::localtime_r(&seconds, &mut tm);
        tm
    }
}

fn screencast_portal() -> bool {
    let probe = || {
        let bus = zbus::blocking::connection::Builder::session()?
            .method_timeout(std::time::Duration::from_secs(2))
            .build()?;
        let portal = Some("org.freedesktop.portal.Desktop");
        let args = ("org.freedesktop.portal.ScreenCast", "version");
        let properties = Some("org.freedesktop.DBus.Properties");
        bus.call_method(portal, "/org/freedesktop/portal/desktop", properties, "Get", &args)
    };
    probe().is_ok()
}

impl Machine {
    pub fn new() -> Self {
        let kernel = std::fs::read_to_string("/proc/sys/kernel/osrelease").unwrap_or_default();
        let program = std::env::current_exe().and_then(|p| p.canonicalize()).unwrap_or_default();
        let settings = std::sync::OnceLock::new();
        Machine {
            runner: Arc::new(ExecRunner),
            clock: Arc::new(RealClock),
            which: system_which(),
            lookup: Arc::new(|k| std::env::var(k).ok()),
            calendar: local,
            root: PathBuf::new(),
            home: asm_base::assets::home().to_string_lossy().into_owned(),
            // SAFETY: getuid only returns a number.
            uid: unsafe { libc::getuid() },
            version: asm_base::VERSION.into(),
            kernel: pyfmt::strip(&kernel).into(),
            program: program.to_string_lossy().into_owned(),
            setting: Box::new(move |k| {
                settings.get_or_init(|| asm_general::Settings::load(None)).get(k)
            }),
            screencast_portal,
            behaviour: |daemon| asm_watch::behaviour_check(daemon, None),
            udev_rules_valid: Box::new(|| asm_udevcheck::status() == asm_udevcheck::Status::Ok),
        }
    }

    /// Reads the files below another root instead of "/".
    pub fn below(mut self, root: impl Into<PathBuf>) -> Self {
        self.root = root.into();
        self
    }

    pub(crate) fn has(&self, command: &str) -> bool {
        (self.which)(command).is_some()
    }

    pub(crate) fn run(&self, argv: &[&str], timeout: f64) -> Result<Output, RunError> {
        self.runner.run(&Cmd::new(argv).timeout(timeout))
    }

    /// What a command printed, whatever its exit code; "" when it is not
    /// installed or did not finish.
    pub(crate) fn output(&self, argv: &[&str], timeout: f64) -> String {
        if !self.has(argv[0]) {
            return String::new();
        }
        self.run(argv, timeout).map_or(String::new(), |o| pyfmt::strip(&o.out()).into())
    }

    /// The same, but only when it succeeded.
    pub(crate) fn output_if_ok(&self, argv: &[&str], timeout: f64) -> Option<String> {
        let out = self.run(argv, timeout).ok().filter(|o| o.ok())?;
        Some(pyfmt::strip(&out.out()).into())
    }

    pub(crate) fn env(&self, name: &str) -> String {
        (self.lookup)(name).unwrap_or_default()
    }

    pub(crate) fn env_or_unset(&self, name: &str) -> String {
        (self.lookup)(name).unwrap_or("<unset>".into())
    }

    /// A date from `time`, as `[year, month, day, hour, minute, second]`.
    pub(crate) fn date(&self, time: f64) -> [i32; 6] {
        let tm = (self.calendar)(time.floor() as i64);
        [tm.tm_year + 1900, tm.tm_mon + 1, tm.tm_mday, tm.tm_hour, tm.tm_min, tm.tm_sec]
    }

    pub(crate) fn date_text(&self, time: f64) -> String {
        let [y, mo, d, h, mi, s] = self.date(time);
        format!("{y:04}-{mo:02}-{d:02} {h:02}:{mi:02}:{s:02}")
    }

    pub(crate) fn path(&self, path: &str) -> PathBuf {
        if self.root.as_os_str().is_empty() {
            return path.into();
        }
        self.root.join(path.trim_start_matches('/'))
    }

    pub(crate) fn read(&self, path: &str) -> io::Result<String> {
        std::fs::read(self.path(path)).map(|b| String::from_utf8_lossy(&b).into_owned())
    }

    /// One line of sysfs.
    pub(crate) fn read_line(&self, path: &str) -> io::Result<String> {
        self.read(path).map(|t| pyfmt::strip(&t).into())
    }

    pub(crate) fn exists(&self, path: &str) -> bool {
        self.path(path).exists()
    }

    pub(crate) fn is_dir(&self, path: &str) -> bool {
        self.path(path).is_dir()
    }

    /// Everything in a directory, sorted.
    pub(crate) fn list(&self, dir: &str) -> io::Result<Vec<String>> {
        let entries = std::fs::read_dir(self.path(dir))?.flatten();
        let mut paths: Vec<_> = entries.map(|e| format!("{dir}/{}", e.file_name().to_string_lossy())).collect();
        paths.sort();
        Ok(paths)
    }

    /// Everything in some directories whose name passes a test.
    pub(crate) fn find(&self, dirs: Vec<String>, test: impl Fn(&str) -> bool) -> Vec<String> {
        let all = dirs.iter().flat_map(|d| self.list(d).unwrap_or_default());
        all.filter(|p| test(file_name(p))).collect()
    }

    /// Whether this process may use a file (`libc::R_OK`, `libc::W_OK`).
    pub(crate) fn may(&self, path: &str, mode: i32) -> bool {
        may(&self.path(path), mode)
    }
}

fn may(path: &Path, mode: i32) -> bool {
    let Ok(path) = CString::new(path.as_os_str().as_bytes()) else { return false };
    // SAFETY: the path is a valid C string that outlives the call.
    unsafe { libc::access(path.as_ptr(), mode) == 0 }
}

pub(crate) fn file_name(path: &str) -> &str {
    path.rsplit('/').next().unwrap_or(path)
}

/// The last lines of a text.
pub(crate) fn last_lines(lines: &[&str], n: usize) -> String {
    lines[lines.len().saturating_sub(n)..].join("\n")
}

/// `text`, or `other` when it is empty.
pub(crate) fn or(text: String, other: &str) -> String {
    if text.is_empty() { other.into() } else { text }
}
