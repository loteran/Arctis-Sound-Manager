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
