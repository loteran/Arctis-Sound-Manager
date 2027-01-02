//! A headset's vendor HID interface through /dev/hidrawN: finding its nodes,
//! exchanging reports, and resetting its USB device.

mod device;
mod sysfs;

pub use device::{Device, HidError, Locate, Options};
pub use sysfs::{
    Holder, Node, find, kernel_poll_interface, kernel_polls_alone, kernel_request_answered, pop_answered, reset_usb, scan,
    usb_holders, without_node,
};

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
