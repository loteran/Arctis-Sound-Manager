//! The ChatMix bar (and the DAC wheel reading) floated at the bottom of the
//! screen for a moment whenever the mix moves.

pub mod gnome;
mod layer;
mod levels;
mod paint;
mod style;
mod watcher;

pub use style::{Mix, Style, rgb};
pub use watcher::{Watcher, dac_wheel_level};

use gtk::prelude::*;
use gtk::{cairo, gdk, glib};
use std::cell::RefCell;
use std::rc::Rc;
use std::time::Duration;

const BOTTOM_MARGIN: i32 = 24;
const HIDE_DELAY: Duration = Duration::from_millis(1500);

/// How this session can show the OSD.
#[derive(Clone)]
enum Backend {
    /// The window places itself (X11).
    X11(gtk::Window, Rc<RefCell<(Style, i64)>>),
    Layer(layer::Layer),
    /// Wayland without layer-shell.
    None,
}

#[derive(Default)]
struct Osd {
    backend: Option<Backend>,
    hide: Option<glib::SourceId>,
}

thread_local!(static OSD: RefCell<Osd> = RefCell::default());

fn backend() -> Backend {
    OSD.with_borrow_mut(|o| {
        o.backend
            .get_or_insert_with(|| match gdk::Display::default() {
                Some(d) if d.backend().is_wayland() => {
                    layer::Layer::connect().map_or(Backend::None, Backend::Layer)
                }
                Some(_) => x11_window(),
                None => Backend::None,
            })
            .clone()
    })
}

/// Whether the OSD can be shown at all. Main thread only.
pub fn available() -> bool {
    !matches!(backend(), Backend::None)
}

fn font() -> String {
    gtk::Settings::default()
        .and_then(|s| s.gtk_font_name())
        .and_then(|f| gtk::pango::FontDescription::from_string(&f).family())
        .filter(|f| !f.is_empty())
        .map_or("Sans".into(), |f| f.to_string())
}

/// Shows the bar, or moves the one shown, and hides it 1.5 s after the last
/// call. Not while an ASM window is active: the mix is on that already.
/// Main thread only.
pub fn pop(style: Style, value: i64) {
    if crate::mainloop::window_active() {
        return;
    }
    match backend() {
        Backend::None => return,
        Backend::X11(win, content) => {
            content.replace((style, value));
            place_x11(&win);
            win.queue_draw();
            win.show();
        }
        Backend::Layer(l) => {
            if !l.show(layer::Content { style, value, font: font() }) {
                // The compositor went away; a new one may be there next time.
                OSD.with_borrow_mut(|o| o.backend = None);
                return;
            }
        }
    }
    let timer = glib::timeout_add_local_once(HIDE_DELAY, || {
        OSD.with_borrow_mut(|o| o.hide = None);
        match backend() {
            Backend::X11(win, _) => win.hide(),
            Backend::Layer(l) => l.hide(),
            Backend::None => {}
        }
    });
    if let Some(old) = OSD.with_borrow_mut(|o| o.hide.replace(timer)) {
        old.remove();
    }
}

fn x11_window() -> Backend {
    let win = gtk::Window::new(gtk::WindowType::Popup);
    win.set_title("ChatMix");
    win.set_decorated(false);
    win.set_keep_above(true);
    win.set_accept_focus(false);
    win.set_focus_on_map(false);
    win.set_skip_taskbar_hint(true);
    win.set_skip_pager_hint(true);
    win.set_type_hint(gdk::WindowTypeHint::Tooltip);
    win.set_resizable(false);
    win.set_size_request(paint::WIDTH, paint::HEIGHT);
    win.set_app_paintable(true);
    if let Some(v) = WidgetExt::screen(&win).and_then(|s| s.rgba_visual()) {
        win.set_visual(Some(&v));
    }
    let content = Rc::new(RefCell::new((Style::default(), 0)));
    let shown = content.clone();
    win.connect_draw(move |_, cr| {
        let (style, value) = &*shown.borrow();
        if let Err(e) = paint::paint(cr, style, *value, &font()) {
            log::debug!("OSD: {e}");
        }
        glib::Propagation::Stop
    });
    // Clicks go through it.
    win.connect_realize(|w| {
        if let Some(w) = w.window() {
            w.input_shape_combine_region(&cairo::Region::create(), 0, 0);
        }
    });
    Backend::X11(win, content)
}

/// Centred above the panel of the screen with the pointer.
fn place_x11(win: &gtk::Window) {
    let Some(d) = gdk::Display::default() else { return };
    let pointer = d.default_seat().and_then(|s| s.pointer());
    let monitor = pointer
        .and_then(|p| {
            let (_, x, y) = p.position();
            d.monitor_at_point(x, y)
        })
        .or_else(|| d.primary_monitor());
    if let Some(a) = monitor.map(|m| m.workarea()) {
        win.move_(
            a.x() + (a.width() - paint::WIDTH) / 2,
            a.y() + a.height() - 1 - paint::HEIGHT - BOTTOM_MARGIN,
        );
    }
}

/// The card, drawn offscreen.
#[cfg(test)]
fn render(style: &Style, value: i64, font: &str) -> cairo::ImageSurface {
    let img =
        cairo::ImageSurface::create(cairo::Format::ARgb32, paint::WIDTH, paint::HEIGHT).unwrap();
    paint::paint(&cairo::Context::new(&img).unwrap(), style, value, font).unwrap();
    img
}

#[cfg(test)]
mod tests;
