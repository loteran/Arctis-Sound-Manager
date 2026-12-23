//! The headset as the kernel sees it, and who may use it.

use crate::machine::{file_name, or};
use crate::pyerr::os_error_line;
use crate::{Machine, os_error};
use asm_base::{Value, pyfmt};
use std::io;
use std::os::unix::fs::{FileTypeExt, MetadataExt};

const VENDOR: &str = "1038";
const DEVICES: &str = "/sys/bus/usb/devices";
const STATE: &str = ".config/arctis_manager";

/// The usage page a report descriptor starts with.
fn usage_page(descriptor: &[u8]) -> Option<u16> {
    match descriptor {
        [0x06, low, high, ..] => Some(u16::from_le_bytes([*low, *high])),
        [0x05, page, ..] => Some(u16::from(*page)),
        _ => None,
    }
}

/// `crw-rw----`
fn mode_text(meta: &std::fs::Metadata) -> String {
    let kind = match meta.file_type() {
        t if t.is_char_device() => 'c',
        t if t.is_block_device() => 'b',
        t if t.is_dir() => 'd',
        t if t.is_file() => '-',
        _ => '?',
    };
    let bit = |i: u32| if meta.mode() & (1 << i) == 0 { '-' } else { ['x', 'w', 'r'][i as usize % 3] };
    std::iter::once(kind).chain((0..9).rev().map(bit)).collect()
}

fn owner(meta: &std::fs::Metadata) -> String {
    format!("uid {} gid {}", meta.uid(), meta.gid())
}

impl Machine {
    fn stat(&self, path: &str) -> io::Result<std::fs::Metadata> {
        self.path(path).metadata()
    }

    /// The sysfs directories of the headsets.
    fn headsets(&self) -> io::Result<Vec<String>> {
        let ours = |d: &String| {
            !file_name(d).contains(':')
                && self.read_line(&format!("{d}/idVendor")).is_ok_and(|v| v.eq_ignore_ascii_case(VENDOR))
        };
        Ok(self.list(DEVICES)?.into_iter().filter(ours).collect())
    }

    fn interfaces(&self, device: &str) -> Vec<String> {
        let prefix = format!("{}:", file_name(device));
        self.find(vec![DEVICES.into()], |n| n.starts_with(&prefix))
    }

    /// The driver of a sysfs directory.
    fn driver(&self, dir: &str) -> Option<String> {
        let target = std::fs::read_link(self.path(&format!("{dir}/driver"))).ok()?;
        Some(target.file_name()?.to_string_lossy().into_owned())
    }

    fn node(&self, device: &str) -> Option<String> {
        let number = |name: &str| {
            let text = self.read_line(&format!("{device}/{name}")).ok()?;
            text.parse::<u32>().ok()
        };
        Some(format!("/dev/bus/usb/{:03}/{:03}", number("busnum")?, number("devnum")?))
    }

    /// The rules files, and what they did to each headset.
    pub(crate) fn usb_access(&self, rules: &[&str]) -> String {
        let mut out = Vec::new();
        for path in rules {
            out.push(match self.stat(path) {
                Err(e) => format!("{path}: cannot stat ({})", os_error_line(&e, path)),
                Ok(meta) => {
                    let unreadable = if meta.mode() & 0o044 == 0 {
                        "   <-- not world-readable: udev ignores it"
                    } else {
                        ""
                    };
                    format!("{path}: mode 0o{:o} {}{unreadable}", meta.mode() & 0o777, owner(&meta))
                }
            });
        }
        let headsets = match self.headsets() {
            Err(e) if e.kind() != io::ErrorKind::NotFound => {
                out.push(format!("(cannot list {DEVICES}: {})", os_error_line(&e, DEVICES)));
                Vec::new()
            }
            found => found.unwrap_or_default(),
        };
        for device in &headsets {
            self.describe_access(device, &mut out);
        }
        if headsets.is_empty() {
            out.push(format!(
                "\nNo SteelSeries device (vendor {VENDOR}) is enumerated on this system, the dongle is \
                 unplugged, or the kernel did not bind it."
            ));
        }
        pyfmt::strip(&out.join("\n")).into()
    }

    fn describe_access(&self, device: &str, out: &mut Vec<String>) {
        let read = |dir: &str, name: &str, other: &str| {
            self.read_line(&format!("{dir}/{name}")).unwrap_or_else(|_| other.into())
        };
        let (product, name) = (read(device, "idProduct", "?"), read(device, "product", "?"));
        out.push(format!("\n{}: {VENDOR}:{product} {name}", file_name(device)));
        let interfaces = self.interfaces(device);
        if !interfaces.is_empty() {
            out.push("  interfaces:".into());
        }
        for interface in &interfaces {
            let children = self.list(interface).unwrap_or_default();
            // "0003:1038:12E0.0005": the HID device, whose driver says more.
            let hid = children.iter().find(|c| file_name(c).split([':', '.']).map(str::len).eq([4; 4]));
            let driver = self.driver(hid.unwrap_or(interface));
            let page = children.iter().find_map(|c| {
                usage_page(&std::fs::read(self.path(&format!("{c}/report_descriptor"))).ok()?)
            });
            let page = page.map_or("not readable".into(), |p| {
                format!("0x{p:04x}{}", if p >= 0xff00 { " (vendor)" } else { "" })
            });
            out.push(format!(
                "    {} (bInterfaceNumber {}): class=0x{} usage_page={page} driver={}",
                file_name(interface),
                read(interface, "bInterfaceNumber", "?"),
                read(interface, "bInterfaceClass", "??"),
                driver.as_deref().unwrap_or("(none — unclaimed)")
            ));
        }
        let Some(node) = self.node(device) else {
            return out.push("  (no bus/dev number: cannot locate the device node)".into());
        };
        match self.stat(&node) {
            Err(e) => return out.push(format!("  node {node}: cannot stat ({})", os_error_line(&e, &node))),
            Ok(meta) => {
                out.push(format!("  node {node}: mode 0o{:o} {}", meta.mode() & 0o777, owner(&meta)))
            }
        }
        let acl = self.output(&["getfacl", "-p", &node], 5.0);
        let named: Vec<_> = acl
            .lines()
            .map(str::trim)
            .filter(|l| l.starts_with("user:") && !l.starts_with("user::"))
            .map(|l| format!("  acl {l}"))
            .collect();
        out.push(match (acl.is_empty(), named.is_empty()) {
            (true, _) => "  acl: getfacl unavailable (install acl to include this)".into(),
            (_, true) => "  acl: no named user entry  <-- uaccess never tagged this device".into(),
            _ => named.join("\n"),
        });
        let writable = if self.may(&node, libc::W_OK) { "yes" } else { "NO  <-- this is the popup" };
        out.push(format!("  writable by this process: {writable}"));
        let path = format!("--path={device}");
        let properties = self.output(&["udevadm", "info", "--query=property", &path], 5.0);
        let wanted = ["TAGS=", "CURRENT_TAGS=", "ID_VENDOR_ID=", "ID_MODEL_ID="];
        let kept = properties.lines().filter(|l| wanted.iter().any(|w| l.starts_with(w)));
        out.extend(kept.map(|l| format!("  {l}")));
    }

    /// A JSON state file of the daemon; None when there is none.
    fn state(&self, name: &str) -> Option<Result<Value, String>> {
        let text = match self.read(&format!("{}/{STATE}/{name}", self.home)) {
            Err(e) if e.kind() == io::ErrorKind::NotFound => return None,
            Err(e) => return Some(Err(os_error(&e))),
            Ok(text) => text,
        };
        Some(match Value::loads(&text) {
            Ok(v @ Value::Dict(_)) => Ok(v),
            Ok(_) => Err("not an object".into()),
            Err(e) => Err(e.to_string()),
        })
    }

    /// How the daemon talks to the headset, and whether it could.
    pub(crate) fn usb_transport(&self) -> String {
        let hidraw = (self.setting)("usb_transport").as_i64() == Some(1);
        let mut out = vec![format!("chosen in Settings: {}", if hidraw { "hidraw" } else { "libusb" })];
        match self.state("usb_transport_state.json") {
            None => out.push(
                "active (daemon): (no state file: the daemon has not acquired a headset since this was added)"
                    .into(),
            ),
            Some(Err(e)) => out.push(format!("active (daemon): (unreadable: {e})")),
            Some(Ok(state)) => {
                let text = |k| pyfmt::str(state.get(k));
                let time = pyfmt::float_of(state.get("time")).unwrap_or(0.0);
                out.push(format!(
                    "active (daemon): {} for {}, recorded {}",
                    text("active"),
                    text("device"),
                    self.date_text(time)
                ));
                if state.get("fallback_reason").truthy() {
                    out.push(format!("fell back to libusb: {}", text("fallback_reason")));
                }
                for (interface, node) in state.get("nodes").as_dict().into_iter().flatten() {
                    let numbered = state.get("numbered_reports").get(interface).truthy();
                    let kind = if numbered { "numbered" } else { "unnumbered" };
                    out.push(format!("  opened interface {interface} -> {} ({kind} reports)", pyfmt::str(node)));
                }
            }
        }
        let headsets = self.headsets().unwrap_or_else(|e| {
            out.push(format!("sysfs: (unreadable: {})", os_error(&e)));
            Vec::new()
        });
        for device in &headsets {
            let product = self.read_line(&format!("{device}/idProduct")).unwrap_or_default();
            out.push(format!("{}: {VENDOR}:{product}", file_name(device)));
            if !hidraw {
                out.push(self.usbfs_line(device));
            }
            for interface in self.interfaces(device) {
                self.describe_interface(&interface, hidraw, &mut out);
            }
        }
        if headsets.is_empty() {
            out.push("(no SteelSeries USB device found in sysfs)".into());
        }
        out.join("\n")
    }

    fn describe_interface(&self, interface: &str, hidraw: bool, out: &mut Vec<String>) {
        let read = |name| self.read_line(&format!("{interface}/{name}")).unwrap_or_default();
        let Ok(number) = i64::from_str_radix(&read("bInterfaceNumber"), 16) else { return };
        if read("bInterfaceClass") != "03" {
            return;
        }
        let driver = self.driver(interface).unwrap_or("none".into());
        if !hidraw {
            let detached = driver == "none" || driver == "usbfs";
            let note = if detached { " (ASM detached it — expected)" } else { "" };
            return out.push(format!("  interface {number}: driver={driver}{note}"));
        }
        let children = self.list(interface).unwrap_or_default();
        let nodes = self.find(children.iter().map(|c| format!("{c}/hidraw")).collect(), |n| n.starts_with("hidraw"));
        if nodes.is_empty() {
            out.push(format!("  interface {number}: driver={driver}, no hidraw node"));
        }
        for sysfs in nodes {
            let node = format!("/dev/{}", file_name(&sysfs));
            let access = match self.stat(&node) {
                Err(e) => format!("(stat failed: {})", os_error(&e)),
                Ok(meta) => {
                    let allowed = self.may(&node, libc::R_OK | libc::W_OK);
                    format!(
                        "mode {} {}, this process: {}",
                        mode_text(&meta),
                        owner(&meta),
                        if allowed { "rw" } else { "NO ACCESS" }
                    )
                }
            };
            let reports = match std::fs::read(self.path(&format!("{sysfs}/device/report_descriptor"))) {
                Err(_) => "descriptor unreadable",
                Ok(d) if asm_hidraw::descriptor_uses_report_ids(&d) => "numbered",
                Ok(_) => "unnumbered",
            };
            out.push(format!("  interface {number}: driver={driver}, {node} {access}, {reports} reports"));
        }
    }

    fn usbfs_line(&self, device: &str) -> String {
        let Some(node) = self.node(device) else {
            return "  usbfs node: (unreadable: no bus/dev number)".into();
        };
        match self.stat(&node) {
            Err(e) => format!("  usbfs {node}: (unreadable: {})", os_error(&e)),
            Ok(meta) => format!(
                "  usbfs {node}: mode {} {}, writable by this process: {}",
                mode_text(&meta),
                owner(&meta),
                if self.may(&node, libc::W_OK) { "yes" } else { "NO" }
            ),
        }
    }

    /// The resets the daemon tried after the computer slept (#238).
    pub(crate) fn usb_resets(&self) -> String {
        let device = self.headsets().unwrap_or_default().into_iter().next();
        let mut out = format!("sysfs path: {}\n", device.as_deref().unwrap_or("(no device / unresolved)"));
        out += &match self.state("usb_resume_reset_state.json") {
            None => "reset attempts: none recorded (file absent)".into(),
            Some(Err(e)) => format!("reset attempts: (error reading state file: {e})"),
            Some(Ok(state)) => {
                let text = |k| pyfmt::str(state.get(k));
                let attempts = state.get("attempts").as_i64().unwrap_or(0);
                format!(
                    "reset attempts (lifetime): {attempts}\nlast attempt: reason={} success={} epoch={}",
                    text("last_reason"),
                    text("last_success"),
                    text("last_attempt_epoch")
                )
            }
        };
        out
    }

    /// Whether each PCM is open, below PipeWire.
    pub fn alsa_pcm_state(&self) -> String {
        let within = |dirs, prefix: &str| self.find(dirs, |n| n.starts_with(prefix));
        let subs = within(within(within(vec!["/proc/asound".into()], "card"), "pcm"), "sub");
        let lines = subs.iter().map(|sub| format!("{sub}/status")).filter(|s| self.exists(s)).map(|status| {
            let state = match self.read(&status) {
                Err(e) => format!("(could not read: {})", os_error(&e)),
                Ok(text) => or(pyfmt::strip(&text).lines().next().unwrap_or("").into(), "(empty)"),
            };
            format!("{status}: {state}")
        });
        or(lines.collect::<Vec<_>>().join("\n"), "(no PCM status files — no ALSA cards?)")
    }
}
