use std::collections::VecDeque;
use std::fs;
use std::io;
use std::os::fd::AsRawFd;
use std::path::{Path, PathBuf};

/// One hidraw node of a USB interface.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Node {
    pub path: PathBuf,
    pub vendor_id: i64,
    pub product_id: i64,
    pub interface: i64,
    /// The USB device's sysfs name, "<bus>-<port>.<port>".
    pub usb_path: String,
}

impl Node {
    /// Names the physical unit: vid:pid@bus-ports.
    pub fn identity(&self) -> String {
        let base = format!("{:04x}:{:04x}", self.vendor_id, self.product_id);
        if self.usb_path.is_empty() { base } else { format!("{base}@{}", self.usb_path) }
    }
}

/// Every hidraw node of a USB device, by path.
pub fn scan() -> io::Result<Vec<Node>> {
    scan_in(Path::new("/sys/class/hidraw"))
}

fn scan_in(class: &Path) -> io::Result<Vec<Node>> {
    let mut nodes: Vec<Node> = fs::read_dir(class)?
        .flatten()
        .filter_map(|e| read_node(&e.path().join("device"), Path::new("/dev").join(e.file_name())))
        .collect();
    nodes.sort_by(|a, b| a.path.cmp(&b.path));
    Ok(nodes)
}

fn read_node(device: &Path, path: PathBuf) -> Option<Node> {
    let hex = |s: &str| i64::from_str_radix(s.trim(), 16).ok();
    // …/<usb device>/<usb device>:<config>.<n>/<bus>:<VVVV>:<PPPP>.<seq>
    let dev = fs::canonicalize(device).ok()?;
    let name = dev.file_name()?.to_str()?;
    let [_bus, vid, pid] = name.split('.').next()?.split(':').collect::<Vec<_>>()[..] else { return None };
    let interface = dev.parent()?;
    let usb_path = interface.file_name()?.to_str()?.split(':').next()?;
    Some(Node {
        path,
        vendor_id: hex(vid)?,
        product_id: hex(pid)?,
        interface: hex(&fs::read_to_string(interface.join("bInterfaceNumber")).ok()?)?,
        usb_path: usb_path.to_string(),
    })
}

/// The node of vid:pid's interface `interface`.
pub fn find(vid: i64, pid: i64, interface: i64) -> Option<Node> {
    let mut nodes = scan().ok()?.into_iter();
    nodes.find(|n| (n.vendor_id, n.product_id, n.interface) == (vid, pid, interface))
}

/// Arctis Pro Wireless.
const PRO_WIRELESS: i64 = 0x1290;
/// Its request for the link to the headset.
const LINK_STATE: i64 = 0x41aa;

/// Whether only one may ask for the status: this base drops a request that
/// comes while it answers another, and can stop answering until it is reset.
/// Its replies do not say what they answer either, so the driver would take
/// one to us for its own (#482).
pub fn kernel_polls_alone(product_id: i64) -> bool {
    product_id == PRO_WIRELESS
}

/// Which request of the kernel driver `frame` answers, for replies that do
/// not say; `main` is the only one it sends to most headsets.
pub fn kernel_request_answered(product_id: i64, frame: &[u8], main: i64) -> Option<i64> {
    if product_id != PRO_WIRELESS {
        return Some(main);
    }
    // As the driver tells them apart.
    match frame.get(1)? {
        0x02 => Some(LINK_STATE),
        0x00 => Some(0x40aa),
        _ => None,
    }
}

/// Which of our own `pending` requests, oldest first, `frame` answers; it is
/// taken off the queue. Replies come in order, but the Arctis Pro Wireless
/// base may drop a request, and its battery reply then read as the link
/// state: a battery at 50% is the code for "offline" (#507). Its link state is
/// told by the second byte, so that one is never guessed.
pub fn pop_answered(pending: &mut VecDeque<i64>, product_id: i64, frame: &[u8]) -> Option<i64> {
    if product_id != PRO_WIRELESS || frame.len() < 2 {
        return pending.pop_front();
    }
    let link_state = kernel_request_answered(product_id, frame, 0) == Some(LINK_STATE);
    if link_state && !pending.contains(&LINK_STATE) {
        return None;
    }
    while let Some(request) = pending.pop_front() {
        if (request == LINK_STATE) == link_state {
            return Some(request);
        }
    }
    None
}

/// The interface on which the kernel driver hid-steelseries-arctis (Linux
/// 7.3+) asks the headset at `usb_path` for its status, every 3 s. Its
/// replies reach hidraw too. None when it does not: other headsets are asked
/// once, or the driver is not bound.
pub fn kernel_poll_interface(product_id: i64, usb_path: &str) -> Option<i64> {
    kernel_poll_interface_in(Path::new("/sys/bus/hid/drivers/hid-steelseries-arctis"), product_id, usb_path)
}

fn kernel_poll_interface_in(driver: &Path, product_id: i64, usb_path: &str) -> Option<i64> {
    let interface = match product_id {
        0x12b6 => 3, // Arctis 1 Xbox
        0x12ad => 5, // Arctis 7 2018/2019
        0x12c2 => 0, // Arctis 9
        PRO_WIRELESS => 0,
        _ => return None,
    };
    let bound = |e: fs::DirEntry| {
        let name = e.file_name().to_string_lossy().to_ascii_uppercase();
        if !name.starts_with(&format!("0003:1038:{product_id:04X}.")) {
            return false;
        }
        // …/1-2:1.5/0003:1038:12AD.0007
        let Ok(device) = fs::canonicalize(e.path()) else { return false };
        let usb = device.parent().and_then(Path::file_name).unwrap_or_default().to_string_lossy();
        usb.split_once(':').is_some_and(|(unit, function)| {
            unit == usb_path && function.rsplit('.').next() == Some(&interface.to_string())
        })
    };
    fs::read_dir(driver).ok()?.flatten().any(bound).then_some(interface)
}

/// A plugged-in device whose interface has no hidraw node, and who holds that
/// interface. `interface_of` says which one matters for a vid and pid.
pub fn without_node(interface_of: impl Fn(i64, i64) -> Option<i64>) -> Option<String> {
    without_node_in(Path::new("/sys/bus/usb/devices"), interface_of)
}

const DRIVER_BLOCKED: &str = " — the kernel keeps this headset for its hid_steelseries_arctis driver, which is not \
running: remove any blacklist of it from /etc/modprobe.d or the kernel command line, then reboot";

fn without_node_in(devices: &Path, interface_of: impl Fn(i64, i64) -> Option<i64>) -> Option<String> {
    let entries = |dir: &Path| -> Vec<PathBuf> {
        let mut all: Vec<_> = fs::read_dir(dir).into_iter().flatten().flatten().map(|e| e.path()).collect();
        all.sort();
        all
    };
    let name = |p: &Path| p.file_name().unwrap_or_default().to_string_lossy().into_owned();
    let driver = |p: &Path| fs::read_link(p.join("driver")).map_or("none".into(), |d| name(&d));
    let all = entries(devices);
    all.iter().find_map(|device| {
        let hex = |file: &str| {
            i64::from_str_radix(fs::read_to_string(device.join(file)).ok()?.trim(), 16).ok()
        };
        let (vid, pid) = (hex("idVendor")?, hex("idProduct")?);
        let wanted = interface_of(vid, pid)?;
        let unit = name(device);
        // "<unit>:<configuration>.<interface>"
        let is_it = |p: &&PathBuf| {
            let number = name(p).strip_prefix(&format!("{unit}:")).and_then(|r| r.split_once('.')?.1.parse().ok());
            number == Some(wanted)
        };
        let Some(interface) = all.iter().find(is_it) else {
            return Some(format!("{vid:04x}:{pid:04x} on {unit} has no interface {wanted}"));
        };
        let hid: Vec<_> = entries(interface).into_iter().filter(|p| name(p).starts_with("0003:")).collect();
        if hid.iter().any(|h| h.join("hidraw").exists()) {
            return None;
        }
        let untaken = !hid.is_empty() && hid.iter().all(|h| !h.join("driver").exists());
        let hid: Vec<_> = hid.iter().map(|h| format!("{} driver={}", name(h), driver(h))).collect();
        let hid = if hid.is_empty() { "none".into() } else { hid.join(", ") };
        let usb = driver(interface);
        // hid-generic refuses the headsets hid-steelseries-arctis supports
        // (Linux 7.3+), even with that driver blacklisted (#479).
        let hint = if usb == "usbhid" && untaken { DRIVER_BLOCKED } else { "" };
        Some(format!(
            "{vid:04x}:{pid:04x} on {unit} has no hidraw node for interface {wanted} (USB driver={usb}, HID device: {hid}){hint}"
        ))
    })
}

/// Another process with the USB device open.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Holder {
    pub pid: u32,
    pub name: String,
}

/// The other processes holding the USB device `usb_path` open through usbfs,
/// as far as this user can see.
pub fn usb_holders(usb_path: &str) -> Vec<Holder> {
    usbfs_node(Path::new("/sys/bus/usb/devices"), usb_path)
        .map_or_else(|_| Vec::new(), |node| holders_of(Path::new("/proc"), &node))
}

fn holders_of(proc: &Path, node: &Path) -> Vec<Holder> {
    let mut out = Vec::new();
    for e in fs::read_dir(proc).into_iter().flatten().flatten() {
        let Some(pid) = e.file_name().to_str().and_then(|n| n.parse().ok()) else { continue };
        if pid == std::process::id() {
            continue;
        }
        let mut fds = fs::read_dir(e.path().join("fd")).into_iter().flatten().flatten();
        if fds.any(|fd| fs::read_link(fd.path()).is_ok_and(|t| t == node)) {
            let name = fs::read_to_string(e.path().join("comm")).map_or("?".into(), |n| n.trim().to_string());
            out.push(Holder { pid, name });
        }
    }
    out.sort_by_key(|h| h.pid);
    out
}

/// /dev/bus/usb/<bus>/<device> of a sysfs USB device.
fn usbfs_node(devices: &Path, usb_path: &str) -> io::Result<PathBuf> {
    let read = |name: &str| -> io::Result<u32> {
        let text = fs::read_to_string(devices.join(usb_path).join(name))?;
        text.trim().parse().map_err(|_| io::ErrorKind::InvalidData.into())
    };
    Ok(format!("/dev/bus/usb/{:03}/{:03}", read("busnum")?, read("devnum")?).into())
}

/// Resets the USB device `usb_path`. It enumerates again: every open handle
/// is stale afterwards.
pub fn reset_usb(usb_path: &str) -> io::Result<()> {
    const USBDEVFS_RESET: libc::c_ulong = 0x5514; // _IO('U', 20)
    let f = fs::OpenOptions::new().write(true).open(usbfs_node(Path::new("/sys/bus/usb/devices"), usb_path)?)?;
    // SAFETY: the request takes no argument and f is open for the call.
    match unsafe { libc::ioctl(f.as_raw_fd(), USBDEVFS_RESET as _, 0) } {
        -1 => Err(io::Error::last_os_error()),
        _ => Ok(()),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::fs::symlink;

    #[test]
    fn scans_usb_nodes_only() {
        let t = tempfile::tempdir().unwrap();
        let class = t.path().join("class");
        let add = |node: &str, device: &str, interface: Option<&str>| {
            let dev = t.path().join("devices").join(device);
            fs::create_dir_all(&dev).unwrap();
            if let Some(n) = interface {
                fs::write(dev.join("../bInterfaceNumber"), n).unwrap();
            }
            fs::create_dir_all(class.join(node)).unwrap();
            symlink(&dev, class.join(node).join("device")).unwrap();
        };
        add("hidraw3", "1-4.2/1-4.2:1.4/0003:1038:22A1.0007", Some("04\n"));
        add("hidraw1", "1-4.2/1-4.2:1.10/0003:1038:22A1.0006", Some("0a\n"));
        add("hidraw0", "i2c/x/0018:06CB:CE44.0001", None);
        add("hidraw2", "odd/y/name", Some("00\n"));
        fs::create_dir_all(class.join("hidraw9")).unwrap();
        let nodes = scan_in(&class).unwrap();
        let brief: Vec<_> = nodes.iter().map(|n| (n.path.to_str().unwrap(), n.interface)).collect();
        assert_eq!(brief, [("/dev/hidraw1", 10), ("/dev/hidraw3", 4)]);
        assert_eq!(nodes[0].identity(), "1038:22a1@1-4.2");
        assert!(scan_in(&t.path().join("none")).is_err());
    }

    #[test]
    fn says_who_holds_an_interface_without_a_node() {
        let t = tempfile::tempdir().unwrap();
        let ask = || without_node_in(t.path(), |vid, pid| ((vid, pid) == (0x1038, 0x12e0)).then_some(4));
        let write = |file: &str, text: &str| {
            let file = t.path().join(file);
            fs::create_dir_all(file.parent().unwrap()).unwrap();
            fs::write(file, text).unwrap();
        };
        write("1-5/idVendor", "046d\n");
        write("1-5/idProduct", "c52b\n");
        assert_eq!(ask(), None);
        write("1-6.1/idVendor", "1038\n");
        write("1-6.1/idProduct", "12e0\n");
        assert_eq!(ask().unwrap(), "1038:12e0 on 1-6.1 has no interface 4");
        fs::create_dir_all(t.path().join("1-6.1:1.4")).unwrap();
        symlink("/sys/bus/usb/drivers/usbfs", t.path().join("1-6.1:1.4/driver")).unwrap();
        let held = "1038:12e0 on 1-6.1 has no hidraw node for interface 4 (USB driver=usbfs, HID device: none)";
        assert_eq!(ask().unwrap(), held);

        let driver = t.path().join("1-6.1:1.4/driver");
        fs::remove_file(&driver).unwrap();
        symlink("/sys/bus/usb/drivers/usbhid", &driver).unwrap();
        assert!(!ask().unwrap().contains("blacklist"), "no HID device yet");
        fs::create_dir_all(t.path().join("1-6.1:1.4/0003:1038:12E0.0005")).unwrap();
        assert!(ask().unwrap().ends_with(DRIVER_BLOCKED));
        fs::create_dir_all(t.path().join("1-6.1:1.4/0003:1038:12E0.0005/hidraw/hidraw3")).unwrap();
        assert_eq!(ask(), None);
    }

    #[test]
    fn the_kernel_driver_polls_one_interface() {
        let t = tempfile::tempdir().unwrap();
        let driver = t.path().join("driver");
        fs::create_dir(&driver).unwrap();
        let bind = |device: &str| {
            let dev = t.path().join(device);
            fs::create_dir_all(&dev).unwrap();
            symlink(&dev, driver.join(dev.file_name().unwrap())).unwrap();
        };
        let asks = |pid, unit| kernel_poll_interface_in(&driver, pid, unit);
        assert_eq!(asks(0x12ad, "1-2"), None);
        bind("1-2:1.3/0003:1038:12AD.0006");
        bind("1-3:1.0/0003:1038:2202.0008");
        assert_eq!(asks(0x12ad, "1-2"), None, "bound to another interface");
        bind("1-2:1.5/0003:1038:12AD.0007");
        assert_eq!(asks(0x12ad, "1-2"), Some(5));
        assert_eq!(asks(0x12ad, "1-4"), None, "another unit");
        assert_eq!((asks(0x12b6, "1-2"), asks(0x2202, "1-3")), (None, None));
        assert_eq!(kernel_poll_interface_in(&t.path().join("none"), 0x12ad, "1-2"), None);
    }

    #[test]
    fn holders() {
        let t = tempfile::tempdir().unwrap();
        let node = Path::new("/dev/bus/usb/001/007");
        let me = std::process::id().to_string();
        for (pid, target) in
            [("4242", node), ("4243", Path::new("/dev/null")), ("self", node), (me.as_str(), node)]
        {
            let fd = t.path().join(pid).join("fd");
            fs::create_dir_all(&fd).unwrap();
            symlink(target, fd.join("3")).unwrap();
            fs::write(t.path().join(pid).join("comm"), "tool\n").unwrap();
        }
        assert_eq!(holders_of(t.path(), node), [Holder { pid: 4242, name: "tool".into() }]);
    }

    #[test]
    fn usbfs_nodes() {
        let t = tempfile::tempdir().unwrap();
        let dev = t.path().join("1-4");
        fs::create_dir_all(&dev).unwrap();
        fs::write(dev.join("busnum"), "1\n").unwrap();
        assert!(usbfs_node(t.path(), "1-4").is_err());
        fs::write(dev.join("devnum"), "12\n").unwrap();
        assert_eq!(usbfs_node(t.path(), "1-4").unwrap(), Path::new("/dev/bus/usb/001/012"));
    }

    #[test]
    fn report_ids() {
        use crate::descriptor_uses_report_ids as ids;
        assert!(ids(&[0x06, 0xc0, 0xff, 0x09, 0x01, 0xa1, 0x01, 0x85, 0x06]));
        assert!(!ids(&[0x06, 0x85, 0xff, 0x09, 0x85, 0xa1, 0x01, 0xc0]));
        assert!(!ids(&[0xfe, 2, 0, 0x85, 0x85]) && ids(&[0xfe, 1, 0, 0x85, 0x85]));
        assert!(!ids(&[0xfe]) && !ids(&[]) && !ids(&[0x07]));
    }
}
