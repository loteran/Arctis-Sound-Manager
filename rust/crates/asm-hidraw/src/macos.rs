//! The same interfaces through hidapi. macOS keeps every HID interface for
//! its own HID manager, which shares it with us as hidraw does on Linux.

use crate::{Hid, HidError, Holder, Locate, Node, Options, descriptor_uses_report_ids};
use asm_base::Clock;
use hidapi::{HidApi, HidDevice, HidResult};
use objc2_core_foundation::{CFNumber, CFString};
use objc2_io_kit::{
    IORegistryEntryIDMatching, IORegistryEntrySearchCFProperty, IOServiceGetMatchingService, IOObjectRelease,
    kIORegistryIterateParents, kIORegistryIterateRecursively,
};
use std::collections::BTreeMap;
use std::ffi::CString;
use std::io;
use std::os::unix::ffi::OsStrExt;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex, MutexGuard, PoisonError};

/// The pages SteelSeries uses for its command interfaces start here.
const VENDOR_USAGE_PAGE: u16 = 0xFF00;
/// No headset report comes near.
const MAX_REPORT: usize = 4096;

fn failed(e: hidapi::HidError) -> io::Error {
    io::Error::other(e.to_string())
}

/// Runs `f` on the process's only hidapi context, its device list fresh.
fn with_api<T>(f: impl FnOnce(&HidApi) -> io::Result<T>) -> io::Result<T> {
    static API: Mutex<Option<HidApi>> = Mutex::new(None);
    let mut api = API.lock().unwrap_or_else(PoisonError::into_inner);
    let api = match &mut *api {
        Some(api) => api,
        none => none.insert(HidApi::new().map_err(failed)?),
    };
    api.reset_devices().and_then(|()| api.add_devices(0x1038, 0)).map_err(failed)?;
    f(api)
}

/// Every HID interface of a SteelSeries device, by path.
pub fn scan() -> io::Result<Vec<Node>> {
    let entries: Vec<_> = with_api(|api| {
        Ok(api
            .device_list()
            .map(|d| Entry {
                path: Path::new(std::ffi::OsStr::from_bytes(d.path().to_bytes())).into(),
                vendor_id: d.vendor_id().into(),
                product_id: d.product_id().into(),
                interface: d.interface_number().into(),
                usage_page: d.usage_page(),
            })
            .collect())
    })?;
    Ok(nodes(entries, |path| usb_path(path).unwrap_or_default()))
}

struct Entry {
    path: PathBuf,
    vendor_id: i64,
    product_id: i64,
    interface: i64,
    usage_page: u16,
}

/// One node per interface. hidapi lists one entry per top-level collection;
/// one on a vendor page wins over the standard ones.
fn nodes(entries: Vec<Entry>, usb_path: impl Fn(&Path) -> String) -> Vec<Node> {
    let mut best: BTreeMap<_, (bool, Node)> = BTreeMap::new();
    for e in entries.into_iter().filter(|e| e.interface >= 0) {
        let vendor = e.usage_page >= VENDOR_USAGE_PAGE;
        let node = Node {
            usb_path: usb_path(&e.path),
            path: e.path,
            vendor_id: e.vendor_id,
            product_id: e.product_id,
            interface: e.interface,
        };
        let key = (node.vendor_id, node.product_id, node.usb_path.clone(), node.interface);
        match best.get(&key) {
            Some((was_vendor, _)) if *was_vendor || !vendor => {}
            _ => drop(best.insert(key, (vendor, node))),
        }
    }
    let mut nodes: Vec<_> = best.into_values().map(|(_, n)| n).collect();
    nodes.sort_by(|a, b| a.path.cmp(&b.path));
    nodes
}

/// Where the device of a hidapi path ("DevSrvsID:<registry id>") is plugged.
fn usb_path(path: &Path) -> Option<String> {
    let id = path.to_str()?.strip_prefix("DevSrvsID:")?.parse().ok()?;
    let key = CFString::from_static_str("locationID");
    let plane = c"IOService".as_ptr().cast_mut().cast();
    // SAFETY: the matching dictionary is consumed by the lookup; `service` is
    // checked, used while held and released once; `plane` is a C string.
    let location = unsafe {
        let matching = IORegistryEntryIDMatching(id)?;
        let service = IOServiceGetMatchingService(0, Some(matching.downcast().ok()?));
        if service == 0 {
            return None;
        }
        let found = IORegistryEntrySearchCFProperty(
            service, plane, Some(&key), None, kIORegistryIterateParents | kIORegistryIterateRecursively,
        );
        IOObjectRelease(service);
        found?
    };
    Some(port_name(location.downcast_ref::<CFNumber>()?.as_i64()? as u32))
}

/// A location id as Linux names a port, "<bus>-<port>.<port>": the bus in
/// the high byte, then a port per digit.
fn port_name(location: u32) -> String {
    let ports: Vec<String> =
        (0..6).rev().map(|i| location >> (4 * i) & 0xF).take_while(|p| *p != 0).map(|p| p.to_string()).collect();
    format!("{}-{}", location >> 24, ports.join("."))
}

/// The node of vid:pid's interface `interface`.
pub fn find(vid: i64, pid: i64, interface: i64) -> Option<Node> {
    let mut nodes = scan().ok()?.into_iter();
    nodes.find(|n| (n.vendor_id, n.product_id, n.interface) == (vid, pid, interface))
}

/// Every interface has its node here.
pub fn without_node(_: impl Fn(i64, i64) -> Option<i64>) -> Option<String> {
    None
}

/// macOS does not say.
pub fn usb_holders(_usb_path: &str) -> Vec<Holder> {
    Vec::new()
}

/// Only an app Apple entitled may.
pub fn reset_usb(_usb_path: &str) -> io::Result<()> {
    Err(io::ErrorKind::Unsupported.into())
}

/// One opening of an interface. Reads have one of their own, as they wait.
#[derive(Clone)]
struct Handle {
    commands: Arc<Mutex<HidDevice>>,
    reports: Arc<Mutex<HidDevice>>,
    path: PathBuf,
    numbered: bool,
}

fn lock<T>(m: &Mutex<T>) -> MutexGuard<'_, T> {
    m.lock().unwrap_or_else(PoisonError::into_inner)
}

impl Handle {
    fn open(path: &Path) -> io::Result<Handle> {
        let name = CString::new(path.as_os_str().as_bytes())?;
        let (commands, reports) = with_api(|api| {
            Ok((api.open_path(&name).map_err(failed)?, api.open_path(&name).map_err(failed)?))
        })?;
        let mut d = vec![0; MAX_REPORT];
        let numbered = match commands.get_report_descriptor(&mut d) {
            Ok(n) => descriptor_uses_report_ids(&d[..n.min(MAX_REPORT)]),
            Err(e) => {
                log::warn!("cannot read the report descriptor of {}: {e}", path.display());
                true
            }
        };
        let (commands, reports) = (Arc::new(Mutex::new(commands)), Arc::new(Mutex::new(reports)));
        Ok(Handle { commands, reports, path: path.to_path_buf(), numbered })
    }

    fn present(&self) -> bool {
        scan().is_ok_and(|nodes| nodes.iter().any(|n| n.path == self.path))
    }
}

/// `data` with the report number hidapi expects in front.
fn framed(numbered: bool, data: &[u8]) -> Vec<u8> {
    if numbered { data.to_vec() } else { [&[0], data].concat() }
}

/// An open interface.
pub struct Device {
    /// None once closed. A call works on its own clone.
    handle: Mutex<Option<Handle>>,
    options: Options,
}

impl Device {
    /// A node never outlives its device here, so there is none to locate.
    pub fn open(path: &Path, options: Options, _: Locate, _: Arc<dyn Clock>) -> io::Result<Device> {
        Ok(Device { handle: Mutex::new(Some(Handle::open(path)?)), options })
    }

    /// hidapi's errors carry no code: whether the device left is looked up.
    fn call<T>(&self, op: impl FnOnce(&Handle) -> HidResult<T>) -> Result<T, HidError> {
        let handle = lock(&self.handle).clone().ok_or(HidError::Gone)?;
        op(&handle).map_err(|e| if handle.present() { HidError::Io(failed(e)) } else { HidError::Gone })
    }
}

impl Hid for Device {
    fn write(&self, frame: &[u8]) -> Result<(), HidError> {
        let mut buf = frame.to_vec();
        buf.resize(buf.len().max(self.options.pad_length), self.options.filler);
        if self.options.feature { self.set_feature(&buf) } else { self.write_output(&buf) }
    }
    fn write_output(&self, data: &[u8]) -> Result<(), HidError> {
        self.call(|h| lock(&h.commands).write(&framed(h.numbered, data)).map(drop))
    }
    fn set_feature(&self, data: &[u8]) -> Result<(), HidError> {
        self.call(|h| lock(&h.commands).send_feature_report(&framed(h.numbered, data)))
    }
    fn get_feature(&self, report_id: u8, size: usize) -> Result<Vec<u8>, HidError> {
        self.call(|h| {
            let mut buf = vec![0; size.clamp(1, MAX_REPORT)];
            buf[0] = report_id;
            let n = lock(&h.commands).get_feature_report(&mut buf)?;
            if n > 0 {
                buf.truncate(n);
            }
            if !h.numbered {
                buf.remove(0);
            }
            Ok(buf)
        })
    }
    fn read(&self, timeout: f64) -> Result<Option<Vec<u8>>, HidError> {
        self.call(|h| {
            let mut buf = vec![0; MAX_REPORT];
            let n = lock(&h.reports).read_timeout(&mut buf, (timeout * 1000.0) as i32)?;
            buf.truncate(n);
            Ok((n > 0).then_some(buf))
        })
    }
    fn close(&self) {
        *lock(&self.handle) = None;
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn entry(path: &str, interface: i64, usage_page: u16) -> Entry {
        Entry { path: path.into(), vendor_id: 0x1038, product_id: 0x12e0, interface, usage_page }
    }

    #[test]
    fn a_vendor_collection_stands_for_its_interface() {
        let entries = || {
            vec![entry("a", 4, 0x000C), entry("b", 4, 0xFFC0), entry("c", 4, 0xFF00), entry("d", 3, 0x000C),
                entry("e", -1, 0xFF00)]
        };
        let found = nodes(entries(), |_| "1-2".into());
        let brief: Vec<_> = found.iter().map(|n| (n.path.to_str().unwrap(), n.interface)).collect();
        assert_eq!(brief, [("b", 4), ("d", 3)]);
        assert_eq!(found[0].identity(), "1038:12e0@1-2");
        // Two units of a model stay apart.
        let two = nodes(entries(), |p| p.to_str().unwrap().into());
        assert_eq!(two.len(), 4);
    }

    #[test]
    fn port_names() {
        assert_eq!(port_name(0x0123_0000), "1-2.3");
        assert_eq!(port_name(0x1410_0000), "20-1");
    }

    #[test]
    fn frames_of_unnumbered_interfaces_get_a_report_number() {
        assert_eq!((framed(true, &[6, 1]), framed(false, &[6, 1])), (vec![6, 1], vec![0, 6, 1]));
    }

    /// Whatever is plugged in, the HID manager answers.
    #[test]
    fn scans() {
        assert!(scan().unwrap().iter().all(|n| n.vendor_id == 0x1038));
        assert_eq!(usb_path(Path::new("DevSrvsID:1")), None);
        assert!(Handle::open(Path::new("DevSrvsID:1")).is_err());
    }
}
