//! The headset on the USB bus, read from sysfs: listing its interfaces,
//! resetting it, and plugging it in again without touching it.

use crate::cli::{Cli, Done, Halt};
use crate::udev::may_write;
use asm_base::pyfmt;
use asm_bugreport::os_error;
use std::ffi::CString;
use std::io::{self, Write};
use std::os::unix::ffi::OsStrExt;
use std::path::{Path, PathBuf};

const HID: u8 = 3;

struct Endpoint {
    address: u8,
    attributes: u8,
    max_packet: u16,
}

struct Interface {
    number: u8,
    alternate: u8,
    class: u8,
    endpoints: Vec<Endpoint>,
}

struct Configuration {
    value: u8,
    interfaces: Vec<Interface>,
}

pub struct UsbDevice {
    /// In sysfs: "6-5.4".
    name: String,
    dir: PathBuf,
    pub bus: u32,
    pub address: u32,
    pub vendor: u16,
    pub product: u16,
    configurations: Vec<Configuration>,
}

fn word(bytes: &[u8], at: usize) -> Option<u16> {
    Some(u16::from_le_bytes([*bytes.get(at)?, *bytes.get(at + 1)?]))
}

/// Reads what the kernel keeps in `descriptors`: the device, then each
/// configuration with its interfaces and endpoints.
fn parse_configurations(mut rest: &[u8]) -> Vec<Configuration> {
    let mut out = Vec::new();
    while let ([length, 2, _, _, _, value, ..], Some(total)) = (rest, word(rest, 2)) {
        let total = usize::from(total);
        if total < 9 || *length < 9 {
            break;
        }
        let (own, others) = rest.split_at(total.min(rest.len()));
        let mut interfaces: Vec<Interface> = Vec::new();
        let mut parts = own.get(usize::from(*length)..).unwrap_or_default();
        while let [length, kind, ..] = *parts
            && length >= 2
        {
            let Some((part, next)) = parts.split_at_checked(length.into()) else { break };
            match (kind, part) {
                (4, [_, _, number, alternate, _, class, _, _, _, ..]) => interfaces.push(Interface {
                    number: *number,
                    alternate: *alternate,
                    class: *class,
                    endpoints: Vec::new(),
                }),
                (5, [_, _, address, attributes, low, high, _, ..]) => {
                    if let Some(interface) = interfaces.last_mut() {
                        let max_packet = u16::from_le_bytes([*low, *high]);
                        interface.endpoints.push(Endpoint {
                            address: *address,
                            attributes: *attributes,
                            max_packet,
                        });
                    }
                }
                _ => {}
            }
            parts = next;
        }
        out.push(Configuration { value: *value, interfaces });
        rest = others;
    }
    out
}

fn read_device(dir: PathBuf, name: String) -> Option<UsbDevice> {
    let raw = std::fs::read(dir.join("descriptors")).ok()?;
    let number = |name| {
        let text = std::fs::read_to_string(dir.join(name)).unwrap_or_default();
        text.trim().parse().unwrap_or(0)
    };
    let (bus, address) = (number("busnum"), number("devnum"));
    let configurations = parse_configurations(raw.get(18..)?);
    let (vendor, product) = (word(&raw, 8)?, word(&raw, 10)?);
    Some(UsbDevice { name, dir, bus, address, vendor, product, configurations })
}

/// What libusb says to the error of a reset.
fn usb_error(e: &io::Error) -> String {
    let (code, text) = match e.raw_os_error().unwrap_or(0) {
        libc::EACCES | libc::EPERM => (13, "Access denied (insufficient permissions)"),
        libc::ENODEV | libc::ESHUTDOWN => (19, "No such device (it may have been disconnected)"),
        libc::ENOENT => (2, "Entity not found"),
        libc::EBUSY => (16, "Resource busy"),
        libc::EIO => (5, "Input/Output Error"),
        libc::EINVAL => (22, "Invalid parameter"),
        libc::ETIMEDOUT => (110, "Operation timed out"),
        libc::ENOMEM => (12, "Insufficient memory"),
        _ => return "USBError(None, 'Other error')".into(),
    };
    format!("USBError({code}, {})", pyfmt::repr_str(text))
}

fn may_read_and_write(path: &Path) -> bool {
    let Ok(path) = CString::new(path.as_os_str().as_bytes()) else { return false };
    // SAFETY: the path is a valid C string that outlives the call.
    unsafe { libc::access(path.as_ptr(), libc::R_OK | libc::W_OK) == 0 }
}

/// `f"{n:04x}"`
fn hex4(n: i64) -> String {
    format!("{}{:04x}", if n < 0 { "-" } else { "" }, n.unsigned_abs())
}

impl Cli {
    /// The devices of a vendor, in the order libusb has them.
    pub fn usb_devices(&self, vendor: i64) -> Vec<UsbDevice> {
        let entries = std::fs::read_dir(&self.sys_usb).into_iter().flatten().flatten();
        let mut found: Vec<_> = entries
            .map(|e| (e.path(), e.file_name().to_string_lossy().into_owned()))
            .filter(|(_, name)| !name.contains(':'))
            .filter_map(|(dir, name)| {
                let real = dir.canonicalize().unwrap_or(dir.clone());
                Some((real, read_device(dir, name)?))
            })
            .filter(|(_, d)| i64::from(d.vendor) == vendor)
            .collect();
        found.sort_by(|a, b| b.0.as_os_str().cmp(a.0.as_os_str()));
        found.into_iter().map(|(_, d)| d).collect()
    }

    /// The names a device gives itself, None when its node is closed to us.
    fn names(&self, d: &UsbDevice) -> Option<[String; 2]> {
        let node = self.dev_usb.join(format!("{:03}/{:03}", d.bus, d.address));
        may_read_and_write(&node).then(|| {
            ["manufacturer", "product"].map(|name| {
                let text = std::fs::read(d.dir.join(name));
                text.map_or("None".into(), |t| String::from_utf8_lossy(&t).trim_end_matches('\n').into())
            })
        })
    }

    pub fn list_devices(&self, vendor: i64) -> Done {
        let devices = self.usb_devices(vendor);
        if devices.is_empty() {
            let vendor = hex4(vendor);
            return Err(Halt::Crash(format!("ValueError: No devices found with vendor ID {vendor}")));
        }
        for d in &devices {
            let names = self.names(d).unwrap_or_else(|| {
                ["(no permission)", "(name unreadable — see 'USB device access' below)"].map(String::from)
            });
            self.say(format!("{} ({:04x}:{:04x})", names.join(" "), d.vendor, d.product));
            for c in &d.configurations {
                self.say(format!("\tConfiguration: {}", c.value));
                for i in c.interfaces.iter().filter(|i| i.class == HID) {
                    self.say(format!("\t\tHID interface (num : alt): {} : {}", i.number, i.alternate));
                    for e in &i.endpoints {
                        let kind = ["Control", "Isochronous", "Bulk", "Interrupt"][usize::from(e.attributes & 3)];
                        self.say(format!(
                            "\t\t\tEndpoint: {:02x} Dir={} Type={kind} MaxPacketSize={} ",
                            e.address,
                            if e.address & 0x80 == 0 { "OUT" } else { "IN" },
                            e.max_packet
                        ));
                    }
                }
            }
        }
        Ok(())
    }

    fn first_device(&self, vendor: i64) -> Option<UsbDevice> {
        let device = self.usb_devices(vendor).into_iter().next();
        if device.is_none() {
            self.say(format!("No device found with vendor ID {}.", hex4(vendor)));
        }
        device
    }

    fn say_restart(&self) {
        self.say("The daemon may need a restart to pick the device back up:");
        self.say("  systemctl --user restart arctis-manager");
    }

    pub fn usb_reset(&self, vendor: i64) -> i32 {
        let Some(device) = self.first_device(vendor) else { return 1 };
        if let Err(e) = (self.reset_usb)(&device.name) {
            self.complain(format!("usb_reenumerate: reset failed: {} — not escalating", usb_error(&e)));
            self.say("USB reset failed — see the warning above for the reason.");
            return 1;
        }
        self.say("USB reset sent successfully.");
        self.say_restart();
        0
    }

    pub fn usb_reenumerate(&self, vendor: i64) -> i32 {
        let Some(device) = self.first_device(vendor) else { return 1 };
        // A root hub has no port.
        if !device.name.contains('-') {
            self.say("Could not resolve the device sysfs path (no bus/port info).");
            return 1;
        }
        let authorized = device.dir.join("authorized");
        if !may_write(&authorized) {
            self.say(format!("{} is not writable by this user.", authorized.display()));
            self.say("This needs root. Run:\n  sudo asm-cli usb reenumerate");
            return 1;
        }
        let write = |value: &[u8]| {
            std::fs::OpenOptions::new().write(true).truncate(true).open(&authorized)?.write_all(value)
        };
        let cycle = || {
            write(b"0")?;
            self.clock.sleep(2.0);
            write(b"1")
        };
        if let Err(e) = cycle() {
            self.complain(format!(
                "usb_reenumerate: authorized is not writable (root required); see docs ({})",
                os_error(&e)
            ));
            self.say("Re-enumeration failed — see the warning above for the reason.");
            return 1;
        }
        self.say("Device re-enumerated successfully.");
        self.say_restart();
        0
    }
}
