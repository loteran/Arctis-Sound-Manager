//! Drawing the OSD: a bordered card with the channels' label, the fader bar
//! and the label on the right.

use super::style::{Style, rgb};
use gtk::cairo::{self, Context, LinearGradient, Operator};
use gtk::pango;
use std::f64::consts::{FRAC_PI_2, PI};

pub const WIDTH: i32 = 440;
pub const HEIGHT: i32 = 1 + 10 + (CAP_H as i32 + 4) + 10 + 1;
const CAP_W: f64 = 26.0;
const CAP_H: f64 = 24.0;

type Rgb = (f64, f64, f64);

fn set(cr: &Context, (r, g, b): Rgb) {
    cr.set_source_rgb(r, g, b);
}

/// A quadratic curve as a cubic one.
fn quad_to(cr: &Context, cx: f64, cy: f64, x: f64, y: f64) -> Result<(), cairo::Error> {
    let (x0, y0) = cr.current_point()?;
    let k = 2.0 / 3.0;
    cr.curve_to(
        x0 + k * (cx - x0), y0 + k * (cy - y0), x + k * (cx - x), y + k * (cy - y), x, y,
    );
    Ok(())
}

struct Rect {
    x: f64,
    y: f64,
    w: f64,
    h: f64,
}

/// A rounded rectangle whose sides curve in by `pinch`.
fn pinched_rect(cr: &Context, r: &Rect, pinch: f64, radius: f64) -> Result<(), cairo::Error> {
    let (l, t, right, bottom, cy) = (r.x, r.y, r.x + r.w, r.y + r.h, r.y + r.h / 2.0);
    cr.new_path();
    cr.move_to(l + radius, t);
    cr.line_to(right - radius, t);
    quad_to(cr, right, t, right, t + radius)?;
    quad_to(cr, right - pinch, cy, right, bottom - radius)?;
    quad_to(cr, right, bottom, right - radius, bottom)?;
    cr.line_to(l + radius, bottom);
    quad_to(cr, l, bottom, l, bottom - radius)?;
    quad_to(cr, l + pinch, cy, l, t + radius)?;
    quad_to(cr, l, t, l + radius, t)?;
    cr.close_path();
    Ok(())
}

/// A vertical grey gradient over `r`: (offset, grey level) stops.
fn shade(cr: &Context, r: &Rect, stops: [(f64, u8); 3]) -> Result<(), cairo::Error> {
    let g = LinearGradient::new(0.0, r.y, 0.0, r.y + r.h);
    for (at, v) in stops {
        let v = f64::from(v) / 255.0;
        g.add_color_stop_rgb(at, v, v, v);
    }
    cr.set_source(&g)
}

fn paint_cap(cr: &Context, x: f64, y: f64) -> Result<(), cairo::Error> {
    let black = |a: f64| cr.set_source_rgba(0.0, 0.0, 0.0, a / 255.0);
    let body = Rect { x: x + 0.5, y: y + 0.5, w: CAP_W - 1.0, h: CAP_H - 3.0 };
    for (dy, alpha) in [(2.5, 40.0), (1.5, 60.0), (0.8, 80.0)] {
        pinched_rect(cr, &Rect { y: body.y + dy, ..body }, 1.2, 4.0)?;
        black(alpha);
        cr.fill()?;
    }
    pinched_rect(cr, &body, 1.2, 4.0)?;
    shade(cr, &body, [(0.0, 0xff), (0.5, 0xec), (1.0, 0xd2)])?;
    cr.fill_preserve()?;
    black(70.0);
    cr.set_line_width(1.0);
    cr.stroke()?;

    let face = Rect { x: body.x + 3.0, y: body.y + 2.5, w: body.w - 6.0, h: body.h - 6.0 };
    pinched_rect(cr, &face, 1.6, 2.5)?;
    shade(cr, &face, [(0.0, 0xf4), (0.55, 0xdc), (1.0, 0xb9)])?;
    cr.fill_preserve()?;
    black(35.0);
    cr.set_line_width(0.8);
    cr.stroke()?;
    cr.set_source_rgba(1.0, 1.0, 1.0, 200.0 / 255.0);
    cr.set_line_width(1.0);
    cr.move_to(face.x + 2.0, face.y + face.h + 1.5);
    cr.line_to(face.x + face.w - 2.0, face.y + face.h + 1.5);
    cr.stroke()
}

fn label(cr: &Context, text: &str, font: &str) -> pango::Layout {
    let l = pangocairo::functions::create_layout(cr);
    let mut fd = pango::FontDescription::new();
    fd.set_family(font);
    fd.set_size(9 * pango::SCALE);
    l.set_font_description(Some(&fd));
    l.set_text(text);
    l
}

fn rounded(cr: &Context, r: &Rect, radius: f64) {
    let (right, bottom) = (r.x + r.w - radius, r.y + r.h - radius);
    cr.new_path();
    cr.arc(right, r.y + radius, radius, -FRAC_PI_2, 0.0);
    cr.arc(right, bottom, radius, 0.0, FRAC_PI_2);
    cr.arc(r.x + radius, bottom, radius, FRAC_PI_2, PI);
    cr.arc(r.x + radius, r.y + radius, radius, PI, 3.0 * FRAC_PI_2);
    cr.close_path();
}

/// Paints the whole `WIDTH`×`HEIGHT` card at `value` (0-100).
pub fn paint(cr: &Context, s: &Style, value: i64, font: &str) -> Result<(), cairo::Error> {
    let (width, height) = (f64::from(WIDTH), f64::from(HEIGHT));
    cr.set_operator(Operator::Source);
    cr.set_source_rgba(0.0, 0.0, 0.0, 0.0);
    cr.paint()?;
    cr.set_operator(Operator::Over);

    rounded(cr, &Rect { x: 0.5, y: 0.5, w: width - 1.0, h: height - 1.0 }, 12.0);
    set(cr, rgb(&s.bg_color));
    cr.fill_preserve()?;
    set(cr, rgb(&s.border_color));
    cr.set_line_width(1.0);
    cr.stroke()?;

    // Inside the border and the 18/10 px margins.
    let (x0, x1, top, h) = (19, WIDTH - 19, 11, HEIGHT - 22);
    let (ll, rl) = (label(cr, &s.left_label, font), label(cr, &s.right_label, font));
    let ((lw, lh), (rw, rh)) = (ll.pixel_size(), rl.pixel_size());
    set(cr, rgb(&s.text_color));
    cr.move_to(x0.into(), (top + (h - lh) / 2).into());
    pangocairo::functions::show_layout(cr, &ll);
    cr.move_to((x1 - rw).into(), (top + (h - rh) / 2).into());
    pangocairo::functions::show_layout(cr, &rl);

    let sx = f64::from(x0 + lw + 10);
    let sw = (f64::from(x1 - rw - 10) - sx).max(CAP_W);
    let (sy, sh) = (f64::from(top), f64::from(h));
    let groove = Rect { x: sx, y: sy + ((sh - 6.0) / 2.0).floor(), w: sw, h: 6.0 };
    let travel = sw.trunc() - CAP_W;
    let cap_x = sx + (travel * value.clamp(0, 100) as f64 / 100.0 + 0.5).floor() + 12.5;
    let cap_y = sy + ((sh - CAP_H) / 2.0).floor() + 11.5;

    rounded(cr, &groove, 3.0);
    let chat = rgb(&s.chat_color);
    let left: Vec<Rgb> = s.left_colors.iter().take(3).map(|c| rgb(c)).collect();
    if s.fill {
        set(cr, chat);
        cr.fill()?;
        rounded(cr, &Rect { w: cap_x - 0.5 - sx, ..groove }, 3.0);
        set(cr, left.first().copied().unwrap_or_default());
        cr.fill()?;
    } else {
        // The channels share the left half in equal hard-edged bands.
        let g = LinearGradient::new(sx, 0.0, sx + sw, 0.0);
        let n = left.len() as f64;
        for (i, (r, gr, b)) in left.iter().copied().enumerate() {
            let (from, to) = (0.5 * i as f64 / n, 0.5 * (i + 1) as f64 / n - 1e-4);
            g.add_color_stop_rgb(from, r, gr, b);
            g.add_color_stop_rgb(to, r, gr, b);
        }
        g.add_color_stop_rgb(0.5, chat.0, chat.1, chat.2);
        g.add_color_stop_rgb(1.0, chat.0, chat.1, chat.2);
        cr.set_source(&g)?;
        cr.fill()?;

        let (cx, cy) = (sx + (sw / 2.0).floor(), sy + (sh / 2.0).floor());
        cr.set_source_rgb(1.0, 1.0, 1.0);
        cr.set_line_width(2.0);
        cr.move_to(cx, cy - 9.0);
        cr.line_to(cx, cy + 9.0);
        cr.stroke()?;
    }
    paint_cap(cr, cap_x - CAP_W / 2.0, cap_y - CAP_H / 2.0)
}
