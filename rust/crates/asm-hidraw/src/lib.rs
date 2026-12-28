//! A headset's vendor HID interface through /dev/hidrawN, or the HID manager
//! on macOS: finding its nodes, exchanging reports, and resetting its USB
//! device.

#[cfg(target_os = "linux")]
mod hidraw;
#[cfg(target_os = "macos")]
mod macos;
#[cfg_attr(not(target_os = "linux"), allow(dead_code))]
mod sysfs;

#[cfg(target_os = "linux")]
pub use hidraw::Device;
#[cfg(target_os = "macos")]
pub use macos::{Device, find, reset_usb, scan, usb_holders, without_node};
pub use sysfs::{Holder, Node, kernel_poll_interface, kernel_polls_alone, kernel_request_answered};
#[cfg(target_os = "linux")]
pub use sysfs::{find, reset_usb, scan, usb_holders, without_node};

use std::io;
use std::path::PathBuf;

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

/// What the rest of ASM needs of an open interface; tests put a fake here.
pub trait Hid: Send + Sync {
    /// Sends one command frame, padded as the device was opened for: an
    /// output report, or a feature report for the families that want one.
    fn write(&self, frame: &[u8]) -> Result<(), HidError>;
    /// Sends `data` as one output report, unpadded.
    fn write_output(&self, data: &[u8]) -> Result<(), HidError>;
    fn set_feature(&self, data: &[u8]) -> Result<(), HidError>;
    /// Reads a feature report of `size` bytes at most.
    fn get_feature(&self, report_id: u8, size: usize) -> Result<Vec<u8>, HidError>;
    /// The next input report; None after `timeout` seconds without one.
    fn read(&self, timeout: f64) -> Result<Option<Vec<u8>>, HidError>;
    /// Every later call answers [`HidError::Gone`].
    fn close(&self);
}

/// Whether a report descriptor declares report ids: then the first byte of
/// every report is one.
pub fn descriptor_uses_report_ids(d: &[u8]) -> bool {
    let mut i = 0;
    while let Some(prefix) = d.get(i) {
        if *prefix == 0xFE {
            let Some(size) = d.get(i + 1) else { return false };
            i += 3 + usize::from(*size);
            continue;
        }
        if prefix & 0xFC == 0x84 {
            return true;
        }
        i += 1 + [0, 1, 2, 4][usize::from(prefix & 0x03)];
    }
    false
}
