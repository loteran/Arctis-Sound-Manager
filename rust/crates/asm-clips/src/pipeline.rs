//! The capture pipeline's description: encoder, colour conversion, the
//! video source, and the monitor to record on a desktop without portals.

use crate::find;
use asm_base::{Cmd, Runner, pyfmt};
use regex::Regex;
use std::sync::LazyLock;

/// The capture rates offered.
pub const FPS_CHOICES: [u32; 3] = [15, 30, 60];

struct Encoder {
    element: &'static str,
    /// Properties before the keyframe interval's and bitrate's values.
    props: &'static str,
    gop: &'static str,
    needs_gl: bool,
    gpu: bool,
}

/// In order of preference.
const ENCODERS: [Encoder; 5] = [
    Encoder { element: "nvh264enc", props: "preset=low-latency-hq ", gop: "gop-size", needs_gl: true, gpu: true },
    Encoder { element: "vah264enc", props: "", gop: "key-int-max", needs_gl: false, gpu: true },
    Encoder { element: "vah264lpenc", props: "", gop: "key-int-max", needs_gl: false, gpu: true },
    Encoder { element: "x264enc", props: "speed-preset=veryfast tune=zerolatency ", gop: "key-int-max", needs_gl: false, gpu: false },
    Encoder { element: "openh264enc", props: "", gop: "gop-size", needs_gl: false, gpu: false },
];

/// The encoder chosen, as it goes in the pipeline.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) struct Chosen {
    pub element: &'static str,
    pub description: String,
    pub needs_gl: bool,
}

/// The best encoder there is, with a keyframe every `gop` frames.
/// openh264enc counts bits per second where the others count kilobits.
pub(crate) fn pick_encoder(have: impl Fn(&str) -> bool, gop: u32, kbps: u32) -> Option<Chosen> {
    let e = ENCODERS.iter().find(|e| have(e.element))?;
    let bitrate = if e.element == "openh264enc" { kbps * 1000 } else { kbps };
    let description = format!("{} {}{}={gop} bitrate={bitrate}", e.element, e.props, e.gop);
    Some(Chosen { element: e.element, description, needs_gl: e.needs_gl })
}

/// The rate to record at when none was chosen: what the encoder can afford.
pub(crate) fn default_fps(have: impl Fn(&str) -> bool) -> u32 {
    if ENCODERS.iter().find(|e| have(e.element)).is_some_and(|e| e.gpu) { 60 } else { 30 }
}

/// The colour-conversion stages to try, in order.
pub fn convert_chain(needs_gl: bool, max_fps: u32) -> Vec<String> {
    let system =
        format!("videoconvert ! video/x-raw,format=NV12,max-framerate={max_fps}/1");
    let gl = format!(
        "glupload ! glcolorconvert ! video/x-raw(memory:GLMemory),format=NV12,max-framerate={max_fps}/1"
    );
    if needs_gl { vec![gl, system] } else { vec![system] }
}

/// The video half of the pipeline.
pub fn video_branch(source: &str, convert: &str, encoder: &str) -> Vec<String> {
    vec![
        source.into(),
        format!("! {convert} ! {encoder}"),
        "! h264parse config-interval=-1".into(),
        "! video/x-h264,stream-format=avc,alignment=au".into(),
        "! appsink name=video emit-signals=true sync=false max-buffers=0 drop=false".into(),
    ]
}

pub(crate) fn portal_source(fd: i32, node: u32) -> String {
    format!("pipewiresrc name=screen fd={fd} path={node} do-timestamp=true keepalive-time=1000")
}

/// A rectangle of the X screen: first and last column and row.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) struct Region {
    start: (i64, i64),
    end: (i64, i64),
}

pub(crate) fn x11_source(region: Option<Region>, max_fps: u32) -> String {
    let area = region.map_or(String::new(), |r| {
        format!(" startx={} starty={} endx={} endy={}", r.start.0, r.start.1, r.end.0, r.end.1)
    });
    format!(
        "ximagesrc name=screen use-damage=false show-pointer=true do-timestamp=true{area} ! video/x-raw,framerate={max_fps}/1"
    )
}

fn numbers<const N: usize>(re: &Regex, line: &str) -> Option<[i64; N]> {
    let c = re.captures(line)?;
    let mut out = [0; N];
    for (i, n) in out.iter_mut().enumerate() {
        *n = c.get(i + 1)?.as_str().parse().ok()?;
    }
    Some(out)
}

/// The monitor under the pointer, else the primary one, else the first, from
/// `xrandr --listactivemonitors` and `xdotool getmouselocation`.
fn parse_x11_region(xrandr: &str, pointer: &str) -> Option<Region> {
    static MONITOR: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(r"(\d+)/\d+x(\d+)/\d+\+(\d+)\+(\d+)").expect("valid pattern")
    });
    static POINTER: LazyLock<Regex> =
        LazyLock::new(|| Regex::new(r"x:(\d+)\s+y:(\d+)").expect("valid pattern"));
    let monitors: Vec<(bool, Region)> = pyfmt::splitlines(xrandr)
        .into_iter()
        .filter_map(|l| {
            let [w, h, x, y] = numbers(&MONITOR, l)?;
            Some((l.contains('*'), Region { start: (x, y), end: (x + w - 1, y + h - 1) }))
        })
        .collect();
    let under = |r: &Region| {
        numbers(&POINTER, pointer).is_some_and(|[x, y]| {
            (r.start.0..=r.end.0).contains(&x) && (r.start.1..=r.end.1).contains(&y)
        })
    };
    let chosen = monitors
        .iter()
        .find(|(_, r)| under(r))
        .or_else(|| monitors.iter().find(|(primary, _)| *primary))
        .or(monitors.first())?;
    Some(chosen.1)
}

/// The monitor to record on X11, None for the whole screen.
pub(crate) fn x11_capture_region(run: &dyn Runner) -> Option<Region> {
    find(run, "xrandr")?;
    let ask = |argv: &[&str], timeout| {
        run.run(&Cmd::new(argv).timeout(timeout)).map(|r| r.out()).unwrap_or_default()
    };
    let xrandr = ask(&["xrandr", "--listactivemonitors"], 3.0);
    let pointer = match find(run, "xdotool") {
        Some(_) => ask(&["xdotool", "getmouselocation"], 2.0),
        None => String::new(),
    };
    parse_x11_region(&xrandr, &pointer)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn encoders() {
        let chosen = |names: &'static [&str]| pick_encoder(move |e| names.contains(&e), 60, 20000);
        assert_eq!(
            chosen(&["x264enc", "nvh264enc"]).unwrap(),
            Chosen {
                element: "nvh264enc",
                description: "nvh264enc preset=low-latency-hq gop-size=60 bitrate=20000".into(),
                needs_gl: true
            }
        );
        assert_eq!(
            chosen(&["x264enc"]).unwrap().description,
            "x264enc speed-preset=veryfast tune=zerolatency key-int-max=60 bitrate=20000"
        );
        assert_eq!(chosen(&["vah264lpenc"]).unwrap().description, "vah264lpenc key-int-max=60 bitrate=20000");
        assert_eq!(chosen(&["openh264enc"]).unwrap().description, "openh264enc gop-size=60 bitrate=20000000");
        assert_eq!(chosen(&[]), None);
        assert_eq!((default_fps(|e| e == "vah264enc"), default_fps(|e| e == "x264enc")), (60, 30));
    }

    #[test]
    fn x11_monitor() {
        let xrandr = "Monitors: 2\n 0: +DP-1 1920/530x1080/300+0+0  DP-1\n 1: +*HDMI-1 2560/600x1440/340+1920+0  HDMI-1\n";
        let region = |pointer| x11_source(parse_x11_region(xrandr, pointer), 30);
        assert!(region("x:10 y:20 screen:0").contains(" startx=0 starty=0 endx=1919 endy=1079 !"));
        assert!(region("").contains(" startx=1920 starty=0 endx=4479 endy=1439 !"));
        assert_eq!(parse_x11_region("nothing", "x:1 y:1"), None);
        assert_eq!(
            x11_source(None, 60),
            "ximagesrc name=screen use-damage=false show-pointer=true do-timestamp=true ! video/x-raw,framerate=60/1"
        );
    }
}
