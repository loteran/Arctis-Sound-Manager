use crate::{Hid, descriptor_uses_report_ids};
use asm_base::Clock;
use std::fs::{File, OpenOptions};
use std::io::{self, Read, Write};
use std::os::fd::{AsRawFd, RawFd};
use std::os::unix::fs::MetadataExt;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex, MutexGuard, PoisonError};

#[derive(Debug)]
pub enum HidError {
    /// Unplugged, re-enumerated or closed.
    Gone,
    Io(io::Error),
}

impl std::fmt::Display for HidError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            HidError::Gone => f.write_str("hidraw device gone"),
            HidError::Io(e) => e.fmt(f),
        }
    }
}
impl std::error::Error for HidError {}

impl From<io::Error> for HidError {
    fn from(e: io::Error) -> Self {
        match e.raw_os_error() {
            Some(libc::ENODEV | libc::EIO) => HidError::Gone,
            _ => HidError::Io(e),
        }
    }
}

/// Finds the interface's current node, after another program re-bound its
/// driver.
pub type Locate = Box<dyn Fn() -> Option<PathBuf> + Send + Sync>;

/// How commands are written.
#[derive(Clone, Copy, Debug, Default)]
pub struct Options {
    /// Commands are filled up to this length with `filler`.
    pub pad_length: usize,
    pub filler: u8,
    /// Commands go out as feature reports.
    pub feature: bool,
}

/// How long a replaced node is looked for, and how often.
const REOPEN_WAIT: f64 = 2.0;
const REOPEN_STEP: f64 = 0.1;

#[derive(Clone)]
struct Handle {
    file: Arc<File>,
    path: PathBuf,
    /// The interface numbers its reports.
    numbered: bool,
}

/// An open hidraw node.
pub struct Device {
    /// None once closed. A call works on its own clone, so the descriptor
    /// outlives a close or a reopen by another thread.
    handle: Mutex<Option<Handle>>,
    options: Options,
    locate: Locate,
    clock: Arc<dyn Clock>,
}

impl Handle {
    fn open(path: PathBuf) -> io::Result<Handle> {
        let file = OpenOptions::new().read(true).write(true).open(&path)?;
        let name = path.file_name().unwrap_or_default();
        let descriptor = Path::new("/sys/class/hidraw").join(name).join("device/report_descriptor");
        let numbered = std::fs::read(descriptor).map_or(true, |d| descriptor_uses_report_ids(&d));
        Ok(Handle { file: Arc::new(file), path, numbered })
    }

    /// The node we hold is no longer the interface's node.
    fn stale(&self) -> bool {
        match (self.file.metadata(), std::fs::metadata(&self.path)) {
            (Ok(held), Ok(now)) => held.nlink() == 0 || held.ino() != now.ino() || held.rdev() != now.rdev(),
            _ => true,
        }
    }

    fn framed(&self, data: &[u8]) -> Vec<u8> {
        if self.numbered { data.to_vec() } else { [&[0], data].concat() }
    }

    fn write(&self, data: &[u8]) -> io::Result<()> {
        // One report per write(2): what is left of a short one is no report.
        (&*self.file).write(&self.framed(data)).map(drop)
    }

    fn set_feature(&self, data: &[u8]) -> io::Result<()> {
        feature_ioctl(self.file.as_raw_fd(), HIDIOCSFEATURE, &mut self.framed(data)).map(drop)
    }

    fn get_feature(&self, report_id: u8, size: usize) -> io::Result<Vec<u8>> {
        let mut buf = vec![0; size.clamp(1, MAX_REPORT)];
        buf[0] = report_id;
        let n = feature_ioctl(self.file.as_raw_fd(), HIDIOCGFEATURE, &mut buf)?;
        if n > 0 {
            buf.truncate(n);
        }
        if !self.numbered {
            buf.remove(0);
        }
        Ok(buf)
    }

    fn read(&self, timeout: f64) -> io::Result<Option<Vec<u8>>> {
        let Some(events) = poll_in(self.file.as_raw_fd(), timeout)? else { return Ok(None) };
        if events & (libc::POLLHUP | libc::POLLERR | libc::POLLNVAL) != 0 {
            return Err(io::Error::from_raw_os_error(libc::ENODEV));
        }
        let mut buf = vec![0; MAX_REPORT];
        let n = (&*self.file).read(&mut buf)?;
        buf.truncate(n);
        Ok(Some(buf))
    }
}

impl Device {
    pub fn open(path: &Path, options: Options, locate: Locate, clock: Arc<dyn Clock>) -> io::Result<Device> {
        let handle = Mutex::new(Some(Handle::open(path.to_path_buf())?));
        Ok(Device { handle, options, locate, clock })
    }

    fn lock(&self) -> MutexGuard<'_, Option<Handle>> {
        self.handle.lock().unwrap_or_else(PoisonError::into_inner)
    }

    /// Runs `op`; when the node turns out to have been replaced, once more
    /// on the new one.
    fn call<T>(&self, op: impl Fn(&Handle) -> io::Result<T>) -> Result<T, HidError> {
        let handle = self.lock().clone().ok_or(HidError::Gone)?;
        match op(&handle).map_err(HidError::from) {
            Err(HidError::Gone) => Ok(op(&self.reopened(&handle).ok_or(HidError::Gone)?)?),
            other => other,
        }
    }

    /// The handle to use after `failed` lost its node; None when the device
    /// is really gone.
    fn reopened(&self, failed: &Handle) -> Option<Handle> {
        let deadline = self.clock.monotonic() + REOPEN_WAIT;
        loop {
            {
                let current = self.lock();
                let current = current.as_ref()?;
                if !Arc::ptr_eq(&current.file, &failed.file) {
                    return Some(current.clone()); // another thread was faster
                }
            }
            if !failed.stale() {
                return None;
            }
            if let Some(new) = (self.locate)().and_then(|p| Handle::open(p).ok()) {
                let mut current = self.lock();
                let current = current.as_mut()?;
                if Arc::ptr_eq(&current.file, &failed.file) {
                    *current = new;
                }
                return Some(current.clone());
            }
            if self.clock.monotonic() >= deadline {
                return None;
            }
            self.clock.sleep(REOPEN_STEP);
        }
    }
}

impl Hid for Device {
    fn write(&self, frame: &[u8]) -> Result<(), HidError> {
        let mut buf = frame.to_vec();
        buf.resize(buf.len().max(self.options.pad_length), self.options.filler);
        if self.options.feature { self.set_feature(&buf) } else { self.write_output(&buf) }
    }
    fn write_output(&self, data: &[u8]) -> Result<(), HidError> {
        self.call(|h| h.write(data))
    }
    fn set_feature(&self, data: &[u8]) -> Result<(), HidError> {
        self.call(|h| h.set_feature(data))
    }
    fn get_feature(&self, report_id: u8, size: usize) -> Result<Vec<u8>, HidError> {
        self.call(|h| h.get_feature(report_id, size))
    }
    fn read(&self, timeout: f64) -> Result<Option<Vec<u8>>, HidError> {
        self.call(|h| h.read(timeout))
    }
    fn close(&self) {
        *self.lock() = None;
    }
}

/// HID_MAX_BUFFER_SIZE before Linux 6; no headset report comes near.
const MAX_REPORT: usize = 4096;

const HIDIOCSFEATURE: libc::c_ulong = 0x06;
const HIDIOCGFEATURE: libc::c_ulong = 0x07;

/// HIDIOCSFEATURE / HIDIOCGFEATURE on `buf`: _IOC(READ|WRITE, 'H', nr, len).
fn feature_ioctl(fd: RawFd, nr: libc::c_ulong, buf: &mut [u8]) -> io::Result<usize> {
    if buf.is_empty() || buf.len() > MAX_REPORT + 1 {
        return Err(io::ErrorKind::InvalidInput.into());
    }
    let request = 3 << 30 | (buf.len() as libc::c_ulong) << 16 | libc::c_ulong::from(b'H') << 8 | nr;
    // SAFETY: the request encodes buf's length, so the kernel reads and
    // writes only within buf, which lives past the call.
    let n = unsafe { libc::ioctl(fd, request as _, buf.as_mut_ptr()) };
    usize::try_from(n).map_err(|_| io::Error::last_os_error())
}

/// Waits for input; None after `timeout` seconds or a signal.
fn poll_in(fd: RawFd, timeout: f64) -> io::Result<Option<libc::c_short>> {
    let mut p = libc::pollfd { fd, events: libc::POLLIN, revents: 0 };
    // SAFETY: p is one valid pollfd, and the count says one.
    match unsafe { libc::poll(&mut p, 1, (timeout * 1000.0) as libc::c_int) } {
        0 => Ok(None),
        n if n > 0 => Ok(Some(p.revents)),
        _ => match io::Error::last_os_error() {
            e if e.kind() == io::ErrorKind::Interrupted => Ok(None),
            e => Err(e),
        },
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use asm_base::RealClock;
    use std::os::fd::OwnedFd;
    use std::os::unix::net::UnixStream;

    /// A device on one end of a socket: nothing here opens a real node.
    fn device(numbered: bool, options: Options, locate: Locate) -> (Device, UnixStream) {
        let (ours, theirs) = UnixStream::pair().unwrap();
        let file = Arc::new(File::from(OwnedFd::from(ours)));
        let handle = Mutex::new(Some(Handle { file, path: "/nonexistent/hidraw0".into(), numbered }));
        (Device { handle, options, locate, clock: Arc::new(RealClock) }, theirs)
    }

    fn received(s: &mut UnixStream) -> Vec<u8> {
        let mut b = [0; 100];
        let n = s.read(&mut b).unwrap();
        b[..n].to_vec()
    }

    fn fifo(path: &Path) {
        let c = std::ffi::CString::new(path.to_str().unwrap()).unwrap();
        // SAFETY: c is a valid C string.
        assert_eq!(unsafe { libc::mkfifo(c.as_ptr(), 0o600) }, 0);
    }

    fn gone<T: std::fmt::Debug>(r: Result<T, HidError>) {
        assert!(matches!(r, Err(HidError::Gone)), "{r:?}");
    }

    #[test]
    fn frames_are_padded_and_prefixed() {
        let options = Options { pad_length: 4, filler: 0xee, feature: false };
        let (d, mut s) = device(true, options, Box::new(|| None));
        d.write(&[1, 2]).unwrap();
        assert_eq!(received(&mut s), [1, 2, 0xee, 0xee]);
        d.write(&[1, 2, 3, 4, 5]).unwrap();
        assert_eq!(received(&mut s), [1, 2, 3, 4, 5]);
        d.write_output(&[7]).unwrap();
        assert_eq!(received(&mut s), [7]);
        let (d, mut s) = device(false, options, Box::new(|| None));
        d.write(&[1]).unwrap();
        assert_eq!(received(&mut s), [0, 1, 0xee, 0xee, 0xee]);
    }

    #[test]
    fn reads_reports_or_times_out() {
        let (d, mut s) = device(true, Options::default(), Box::new(|| None));
        assert_eq!(d.read(0.001).unwrap(), None);
        s.write_all(&[1, 2, 3]).unwrap();
        assert_eq!(d.read(1.0).unwrap().unwrap(), [1, 2, 3]);
    }

    /// The ioctls reach the kernel, which knows no feature report here.
    #[test]
    fn feature_reports_fail_as_io_errors() {
        let options = Options { feature: true, ..Default::default() };
        let (d, _s) = device(true, options, Box::new(|| None));
        assert!(matches!(d.write(&[1]), Err(HidError::Io(_))));
        assert!(matches!(d.get_feature(1, 0), Err(HidError::Io(_))));
        assert!(matches!(d.set_feature(&[]), Err(HidError::Io(_))));
    }

    #[test]
    fn a_closed_device_is_gone() {
        let (d, _s) = device(true, Options::default(), Box::new(|| None));
        d.close();
        gone(d.read(0.001));
        gone(d.write(&[1]));
        gone(d.get_feature(1, 8));
    }

    #[test]
    fn close_does_not_wait_for_a_reader() {
        let (d, _s) = device(true, Options::default(), Box::new(|| None));
        std::thread::scope(|t| {
            let reader = t.spawn(|| d.read(0.3));
            std::thread::sleep(std::time::Duration::from_millis(50));
            let at = std::time::Instant::now();
            d.close();
            assert!(at.elapsed().as_millis() < 100);
            assert_eq!(reader.join().unwrap().unwrap(), None);
        });
        gone(d.read(0.001));
    }

    #[test]
    fn an_unplugged_device_is_gone() {
        struct Fast(Mutex<f64>);
        impl Clock for Fast {
            fn monotonic(&self) -> f64 {
                *self.0.lock().unwrap()
            }
            fn sleep(&self, s: f64) {
                *self.0.lock().unwrap() += s;
            }
            fn wall(&self) -> f64 {
                0.0
            }
        }
        let clock = Arc::new(Fast(Mutex::new(0.0)));
        let (mut d, s) = device(true, Options::default(), Box::new(|| None));
        d.clock = clock.clone();
        drop(s);
        gone(d.read(1.0));
        assert!((2.0..2.2).contains(&clock.monotonic()), "looked for a new node for two seconds");
    }

    #[test]
    fn a_replaced_node_is_reopened() {
        let dir = tempfile::tempdir().unwrap();
        let node = dir.path().join("no-such-hidraw");
        fifo(&node);
        let found = node.clone();
        let (d, s) = device(false, Options::default(), Box::new(move || Some(found.clone())));
        drop(s);
        assert_eq!(d.read(0.001).unwrap(), None);
        d.write(&[5]).unwrap();
        // No descriptor in sysfs for the new node: its reports count as numbered.
        assert_eq!(d.read(1.0).unwrap().unwrap(), [5]);
    }

    #[test]
    fn stale_nodes() {
        let dir = tempfile::tempdir().unwrap();
        let node = dir.path().join("no-such-hidraw");
        fifo(&node);
        let h = Handle::open(node.clone()).unwrap();
        assert!(!h.stale());
        std::fs::remove_file(&node).unwrap();
        assert!(h.stale());
        fifo(&node);
        assert!(h.stale());
    }
}
