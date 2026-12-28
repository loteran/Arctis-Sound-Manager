//! What the Clips recorder would find on this desktop.

use crate::Machine;
use crate::machine::or;
use asm_base::{RunError, pyfmt};
use regex::{Captures, Regex};

const PORTALS: [&str; 6] = [
    "xdg-desktop-portal",
    "xdg-desktop-portal-gtk",
    "xdg-desktop-portal-kde",
    "xdg-desktop-portal-gnome",
    "xdg-desktop-portal-wlr",
    "xdg-desktop-portal-hyprland",
];
const ELEMENTS: [&str; 8] = [
    "ximagesrc",
    "pipewiresrc",
    "videorate",
    "videoconvert",
    "h264parse",
    "matroskamux",
    "opusenc",
    "pulsesrc",
];
const ENCODERS: [&str; 3] = ["nvh264enc", "vah264enc", "x264enc"];

struct Monitor {
    primary: bool,
    x: i64,
    y: i64,
    width: i64,
    height: i64,
}

fn number(c: &Captures, group: usize) -> i64 {
    c[group].parse().unwrap_or(0)
}

impl Machine {
    pub(crate) fn clips_capture(&self) -> String {
        let mut lines = vec![
            format!("desktop:  {}", self.env_or_unset("XDG_CURRENT_DESKTOP")),
            format!(
                "display:  DISPLAY={} WAYLAND_DISPLAY={}",
                self.env_or_unset("DISPLAY"),
                self.env_or_unset("WAYLAND_DISPLAY")
            ),
        ];
        let installed = |b: &&str| {
            self.has(b) || ["/usr/lib", "/usr/libexec"].iter().any(|d| self.exists(&format!("{d}/{b}")))
        };
        let portals: Vec<_> = PORTALS.into_iter().filter(installed).collect();
        lines.push(format!("portal backends: {}", or(portals.join(", "), "none found")));
        if (self.screencast_portal)() {
            lines.push("ScreenCast portal: available".into());
        } else {
            lines.push("ScreenCast portal: ABSENT".into());
            let region = self.x11_region().unwrap_or("whole screen".into());
            lines.push(format!("→ X11 capture, region: {region}"));
            let has = |c| if self.has(c) { "yes" } else { "no" };
            lines.push(format!("  xrandr={} xdotool={}", has("xrandr"), has("xdotool")));
        }
        if !self.has("gst-inspect-1.0") {
            lines.push("gst-inspect-1.0 missing — GStreamer tools not installed".into());
            return lines.join("\n");
        }
        match self.gstreamer() {
            Err(e) => return format!("(could not probe: {e})"),
            Ok((missing, encoders)) => {
                lines.push(format!("missing GStreamer elements: {}", or(missing.join(", "), "none")));
                lines.push(format!("encoders: {}", or(encoders.join(", "), "NONE — cannot encode")));
            }
        }
        lines.join("\n")
    }

    /// The elements that are missing, and the encoders that are there.
    fn gstreamer(&self) -> Result<(Vec<&'static str>, Vec<&'static str>), RunError> {
        let mut missing = Vec::new();
        let mut encoders = Vec::new();
        let has = |element| self.run(&["gst-inspect-1.0", element], 10.0).map(|o| o.ok());
        for element in ELEMENTS {
            if !has(element)? {
                missing.push(element);
            }
        }
        for encoder in ENCODERS {
            if has(encoder)? {
                encoders.push(encoder);
            }
        }
        Ok((missing, encoders))
    }

    /// The monitor with the pointer, else the primary one, as
    /// `(left, top, right, bottom)`.
    fn x11_region(&self) -> Option<String> {
        if !self.has("xrandr") {
            return None;
        }
        let listing = self.run(&["xrandr", "--listactivemonitors"], 3.0).ok()?.out();
        let monitor = Regex::new(r"(\*)?\S*\s+(\d+)/\d+x(\d+)/\d+\+(\d+)\+(\d+)").ok()?;
        let monitors: Vec<_> = pyfmt::splitlines(&listing)
            .into_iter()
            .filter_map(|l| monitor.captures(l))
            .map(|c| Monitor {
                primary: c.get(1).is_some(),
                width: number(&c, 2),
                height: number(&c, 3),
                x: number(&c, 4),
                y: number(&c, 5),
            })
            .collect();
        let pointer = || {
            if !self.has("xdotool") {
                return None;
            }
            let out = self.run(&["xdotool", "getmouselocation"], 2.0).ok()?.out();
            let at = Regex::new(r"x:(\d+)\s+y:(\d+)").ok()?.captures(&out)?;
            let (x, y) = (number(&at, 1), number(&at, 2));
            monitors.iter().find(|m| {
                (m.x..m.x + m.width).contains(&x) && (m.y..m.y + m.height).contains(&y)
            })
        };
        let m = pointer().or_else(|| monitors.iter().find(|m| m.primary)).or(monitors.first())?;
        Some(format!("({}, {}, {}, {})", m.x, m.y, m.x + m.width - 1, m.y + m.height - 1))
    }
}
