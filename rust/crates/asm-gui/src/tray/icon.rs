//! The tray icon: the logo in the panel's contrast colour, with the battery
//! level under it when it is known.

use crate::osd::rgb;
use asm_base::assets;
use gtk::cairo::{self, Antialias, Context, Filter, FontOptions, Format, HintMetrics, ImageSurface};
use gtk::{glib, pango};
use regex::Regex;
use std::path::PathBuf;

pub const SIZE: i32 = 64;
/// The strip the level is drawn in.
const BAND: i32 = 24;

type AnyError = Box<dyn std::error::Error>;

/// One `(iiay)` entry of IconPixmap: ARGB32 in network byte order, not
/// premultiplied.
pub type Pixmap = (i32, i32, Vec<u8>);

pub fn path() -> PathBuf {
    assets::dir("ASM_GUI_IMAGES", "gui/images").join("steelseries_logo.svg")
}

mod rsvg {
    use super::{cairo, glib};
    use std::ffi::c_void;

    #[repr(C)]
    pub struct Rectangle {
        pub x: f64,
        pub y: f64,
        pub width: f64,
        pub height: f64,
    }

    #[link(name = "rsvg-2")]
    unsafe extern "C" {
        pub fn rsvg_handle_new_from_data(
            data: *const u8, len: usize, error: *mut *mut glib::ffi::GError,
        ) -> *mut c_void;
        pub fn rsvg_handle_render_document(
            handle: *mut c_void, cr: *mut cairo::ffi::cairo_t, viewport: *const Rectangle,
            error: *mut *mut glib::ffi::GError,
        ) -> glib::ffi::gboolean;
    }
}

fn draw_svg(cr: &Context, svg: &str) -> Result<(), AnyError> {
    let size = f64::from(SIZE);
    let area = rsvg::Rectangle { x: 0.0, y: 0.0, width: size, height: size };
    // SAFETY: the data outlives the call that parses it, a null error
    // pointer means "do not report", and the one reference to the handle is
    // dropped here.
    let ok = unsafe {
        let h = rsvg::rsvg_handle_new_from_data(svg.as_ptr(), svg.len(), std::ptr::null_mut());
        if h.is_null() {
            return Err("not an SVG".into());
        }
        let ok =
            rsvg::rsvg_handle_render_document(h, cr.to_raw_none(), &area, std::ptr::null_mut());
        glib::gobject_ffi::g_object_unref(h.cast());
        ok != 0
    };
    if ok { Ok(()) } else { Err("SVG not rendered".into()) }
}

/// Every `<path>` filled with `hex`.
fn recolor(svg: &str, hex: &str) -> String {
    let own = Regex::new(r#"(<(?:\w+:)?path\b[^>]*?)\s+fill="[^"]*""#).expect("valid regex");
    let path = Regex::new(r"<((?:\w+:)?path)\b").expect("valid regex");
    let svg = own.replace_all(svg, "$1");
    path.replace_all(&svg, format!(r#"<$1 fill="{hex}""#)).into_owned()
}

/// The bold text at `px` pixels, its ink rectangle and its baseline.
fn set_size(
    l: &pango::Layout, fd: &mut pango::FontDescription, px: i32,
) -> (pango::Rectangle, f64) {
    fd.set_absolute_size(f64::from(px * pango::SCALE));
    l.set_font_description(Some(fd));
    (l.pixel_extents().0, f64::from(l.baseline()) / f64::from(pango::SCALE))
}

fn draw_level(cr: &Context, percent: i64) {
    let l = pangocairo::create_layout(cr);
    if let Ok(mut fo) = FontOptions::new() {
        fo.set_antialias(Antialias::Gray);
        fo.set_hint_metrics(HintMetrics::On);
        pangocairo::context_set_font_options(&l.context(), Some(&fo));
        l.context_changed();
    }
    let mut fd = pango::FontDescription::new();
    let family = std::env::var("ASM_TRAY_FONT").ok().filter(|f| !f.is_empty());
    fd.set_family(family.as_deref().unwrap_or("Sans Serif"));
    fd.set_weight(pango::Weight::Bold);
    l.set_text(&format!("{percent}%"));

    // As large as the strip allows.
    let fits = |r: &pango::Rectangle| r.width() <= SIZE - 4 && r.height() <= BAND - 2;
    let px = (9..=60).take_while(|px| fits(&set_size(&l, &mut fd, *px).0)).last().unwrap_or(8);
    let (ink, base) = set_size(&l, &mut fd, px);
    // Ink rectangle from the baseline, so that the ink itself is centred.
    let bottom = ink.y() - (base + 0.5) as i32 + ink.height();
    let x = f64::from(SIZE - ink.width()) / 2.0 - f64::from(ink.x());
    let y = f64::from(SIZE - 1) - f64::from(BAND - ink.height()) / 2.0 - f64::from(bottom);
    cr.move_to(x.round_ties_even(), y.round_ties_even() - base);
    pangocairo::show_layout(cr, &l);
}

fn image(percent: Option<i64>, hex: &str) -> Result<ImageSurface, AnyError> {
    let svg = recolor(&std::fs::read_to_string(path())?, hex);
    let logo = ImageSurface::create(Format::ARgb32, SIZE, SIZE)?;
    draw_svg(&Context::new(&logo)?, &svg)?;
    let Some(percent) = percent else { return Ok(logo) };

    // A slight overlap: the logo has padding of its own.
    let height = SIZE - BAND + 2;
    let scale = f64::from(height) / f64::from(SIZE);
    let img = ImageSurface::create(Format::ARgb32, SIZE, SIZE)?;
    let cr = Context::new(&img)?;
    cr.save()?;
    cr.translate(f64::from((SIZE - height) / 2), -2.0);
    cr.scale(scale, scale);
    cr.set_source_surface(&logo, 0.0, 0.0)?;
    cr.source().set_filter(Filter::Good);
    cr.paint()?;
    cr.restore()?;
    let (r, g, b) = rgb(hex);
    cr.set_source_rgb(r, g, b);
    draw_level(&cr, percent);
    drop(cr);
    Ok(img)
}

/// The icon in the colour `hex`, with the battery level when given.
pub fn render(percent: Option<i64>, hex: &str) -> Result<Pixmap, AnyError> {
    let mut img = image(percent, hex)?;
    let stride = img.stride() as usize;
    let row = SIZE as usize * 4;
    let data = img.data()?;
    let mut out = Vec::with_capacity(row * SIZE as usize);
    for line in data.chunks(stride) {
        for px in line[..row].as_chunks::<4>().0 {
            let [a, rgb @ ..] = u32::from_ne_bytes(*px).to_be_bytes();
            let (a32, half) = (u32::from(a), u32::from(a) / 2);
            out.push(a);
            out.extend(rgb.map(|c| {
                (u32::from(c) * 255 + half).checked_div(a32).unwrap_or(0).min(255) as u8
            }));
        }
    }
    Ok((SIZE, SIZE, out))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::testutil::{Pixels, repo};

    #[test]
    fn recolors_paths_only() {
        let svg = r##"<g fill="#ffffff"><path fill="#123456" d="M0"/><path d="M1"/></g>"##;
        assert_eq!(
            recolor(svg, "#000000"),
            r##"<g fill="#ffffff"><path fill="#000000" d="M0"/><path fill="#000000" d="M1"/></g>"##
        );
    }

    /// The bounding box of the visible pixels in some rows.
    fn ink(p: &Pixels, rows: std::ops::Range<usize>) -> [i64; 4] {
        let on: Vec<(i64, i64)> = rows
            .flat_map(|y| (0..p.w).map(move |x| (x, y)))
            .filter(|&(x, y)| p.at(x, y)[0] > 96)
            .map(|(x, y)| (x as i64, y as i64))
            .collect();
        let (xs, ys) = (on.iter().map(|p| p.0), on.iter().map(|p| p.1));
        [
            xs.clone().min().unwrap(), xs.max().unwrap(), ys.clone().min().unwrap(),
            ys.max().unwrap(),
        ]
    }

    /// Against the Python GUI's icons, which Qt drew: the same SVG through
    /// another rasteriser and the text through another engine, so the ink
    /// boxes agree within two pixels and the alpha closely.
    #[test]
    fn matches_the_python_icons() {
        for (percent, name) in [(None, "none"), (Some(5), "5"), (Some(42), "42"), (Some(100), "100")]
        {
            for hex in ["ffffff", "000000"] {
                let png = format!("go/internal/gui/tray/testdata/icon_{name}_{hex}.png");
                let want = Pixels::png(&repo().join(png));
                let hex = format!("#{hex}");
                let got = Pixels::of(image(percent, &hex).unwrap());
                assert_eq!((got.w, got.h), (want.w, want.h));
                let alpha: u32 = (0..64 * 64)
                    .map(|i| {
                        let (x, y) = (i % 64, i / 64);
                        u32::from(got.at(x, y)[0].abs_diff(want.at(x, y)[0]))
                    })
                    .sum();
                let mean = f64::from(alpha) / 4096.0;
                let limit = if percent.is_none() { 2.0 } else { 16.0 };
                assert!(mean <= limit, "{name} {hex}: mean alpha difference {mean:.2}");
                // The logo, and the text under it.
                let text = percent.is_some().then_some(41..64);
                for rows in std::iter::once(0..40).chain(text) {
                    let (g, w) = (ink(&got, rows.clone()), ink(&want, rows.clone()));
                    assert!(
                        g.iter().zip(w).all(|(g, w)| (g - w).abs() <= 2),
                        "{name} {hex} rows {rows:?}: ink {g:?}, want {w:?}"
                    );
                }
            }
        }
    }

    #[test]
    fn network_order_and_straight_alpha() {
        let (w, h, white) = render(Some(42), "#ffffff").unwrap();
        assert_eq!((w, h, white.len()), (64, 64, 64 * 64 * 4));
        let visible: Vec<_> = white.as_chunks::<4>().0.iter().filter(|p| p[0] > 128).collect();
        assert!(!visible.is_empty() && visible.iter().all(|p| p[1..].iter().all(|c| *c >= 250)));
        let (_, _, black) = render(None, "#000000").unwrap();
        assert!(black.as_chunks::<4>().0.iter().all(|p| p[1..] == [0, 0, 0]));
        assert!(black.as_chunks::<4>().0.iter().any(|p| p[0] == 255));
    }
}
