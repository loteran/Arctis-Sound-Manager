//! A window that stays empty: WebKit's process died, or the graphics driver
//! gives it nothing to draw into. In turn: a new window, the whole program
//! again without graphics acceleration, the pages in the browser. Main
//! thread only.

use asm_base::{VERSION, assets};
use gtk::cairo::{Context, Format, ImageSurface};
use gtk::prelude::*;
use gtk::{gio, glib};
use std::cell::Cell;
use std::path::{Path, PathBuf};
use std::rc::Rc;
use std::time::Duration;
use webkit2gtk::{WebView, WebViewExt};

/// Time between two looks at a window that shows nothing yet.
const LOOK: Duration = Duration::from_secs(3);
/// How many looks in a row must find it empty.
const LOOKS: u32 = 3;
/// WebKit's own switches; the programs opened from here do not know them.
const SOFTWARE: [&str; 2] = ["WEBKIT_DISABLE_DMABUF_RENDERER", "WEBKIT_DISABLE_COMPOSITING_MODE"];
/// Set for the program a rescue starts; "1": its window is to be opened.
const RESCUED: &str = "ASM_GUI_RESCUED";

#[derive(Clone, Copy, Debug, PartialEq)]
pub enum Remedy {
    Rebuild,
    Software,
    Browser,
}

#[derive(Clone, Copy, Debug, PartialEq)]
enum Failure {
    Crashed,
    Empty,
}

thread_local! {
    static CRASHED: Cell<bool> = const { Cell::new(false) };
    static GAVE_UP: Cell<bool> = const { Cell::new(false) };
}

/// Holds the version that needed it: the next one tries again without.
fn marker() -> PathBuf {
    assets::config_dir().join(".software_rendering")
}

fn is_marked(marker: &Path) -> bool {
    std::fs::read_to_string(marker).is_ok_and(|v| v.trim() == VERSION)
}

fn is_software() -> bool {
    std::env::var_os(SOFTWARE[0]).is_some()
}

/// Turns acceleration off where it failed before. True: the window is to be
/// opened, it was when the rescue started this program. Call it before any
/// thread starts.
pub fn prepare() -> bool {
    let rescued = std::env::var_os(RESCUED);
    // SAFETY: the caller's word, no other thread reads the environment.
    unsafe {
        std::env::remove_var(RESCUED);
        if rescued.is_some() || is_marked(&marker()) {
            SOFTWARE.iter().for_each(|v| std::env::set_var(v, "1"));
        }
    }
    rescued.is_some_and(|v| v == "1")
}

/// Makes the next starts ones without acceleration, and returns what the
/// first of them needs in its environment.
pub fn next_start(shown: bool) -> (&'static str, &'static str) {
    let marker = marker();
    let dir = marker.parent().map_or(Ok(()), std::fs::create_dir_all);
    if let Err(e) = dir.and_then(|()| std::fs::write(&marker, VERSION)) {
        log::warn!("{}: {e}", marker.display());
    }
    (RESCUED, if shown { "1" } else { "0" })
}

/// Whether the window was given up for the browser.
pub fn gave_up() -> bool {
    GAVE_UP.get()
}

fn remedy(failure: Failure, software: bool) -> Remedy {
    if failure == Failure::Crashed && !CRASHED.replace(true) {
        Remedy::Rebuild
    } else if !software {
        Remedy::Software
    } else {
        GAVE_UP.set(true);
        Remedy::Browser
    }
}

/// Follows a view that is about to load; `act` is for its window, and is
/// called once at most.
pub fn watch(view: &WebView, act: impl Fn(Remedy) + 'static) {
    let act = Rc::new(act);
    let done = Rc::new(Cell::new(false));
    let failed = Rc::new(move |failure| {
        if !done.replace(true) {
            let remedy = remedy(failure, is_software());
            log::warn!("The window shows nothing ({failure:?}): {remedy:?}");
            let act = act.clone();
            // Not from within the view's own signal.
            glib::idle_add_local_once(move || act(remedy));
        }
    });
    let crashed = failed.clone();
    view.connect_web_process_terminated(move |_, _| crashed(Failure::Crashed));
    view.connect_map(move |view| look(view, failed.clone()));
}

/// Looks until the view shows something, is hidden or has failed.
fn look(view: &WebView, failed: Rc<impl Fn(Failure) + 'static>) {
    let weak = view.downgrade();
    let mut seen = on_screen(view);
    let mut empty = 0;
    glib::timeout_add_local(LOOK, move || {
        let Some(view) = weak.upgrade().filter(|v| v.is_mapped()) else {
            return glib::ControlFlow::Break;
        };
        // Behind other windows or on another desktop, nothing is drawn.
        if !seen.get() {
            return glib::ControlFlow::Continue;
        }
        if !is_blank(&view) {
            CRASHED.set(false);
            return glib::ControlFlow::Break;
        }
        empty += 1;
        if empty == LOOKS {
            failed(Failure::Empty);
            return glib::ControlFlow::Break;
        }
        seen = on_screen(&view);
        glib::ControlFlow::Continue
    });
}

/// Becomes true once the desktop asks the widget for a frame.
fn on_screen(widget: &impl IsA<gtk::Widget>) -> Rc<Cell<bool>> {
    let seen = Rc::new(Cell::new(false));
    let now = seen.clone();
    widget.add_tick_callback(move |_, _| {
        now.set(true);
        glib::ControlFlow::Break
    });
    seen
}

/// Whether it draws one colour and nothing else. False when in doubt.
fn is_blank(widget: &impl IsA<gtk::Widget>) -> bool {
    let (width, height) = (widget.allocated_width(), widget.allocated_height());
    let draw = || {
        let mut surface = ImageSurface::create(Format::Rgb24, width, height).ok()?;
        widget.draw(&Context::new(&surface).ok()?);
        surface.flush();
        let data = surface.data().ok()?;
        Some(one_colour(&data))
    };
    width > 1 && height > 1 && draw().unwrap_or(false)
}

/// `data`: four bytes a pixel, of which the last says nothing.
fn one_colour(data: &[u8]) -> bool {
    let mut pixels = data.as_chunks::<4>().0.iter().map(|p| [p[0], p[1], p[2]]);
    let first = pixels.next();
    pixels.all(|p| Some(p) == first)
}

pub fn open_browser(url: &str) {
    if let Err(e) = gio::AppInfo::launch_default_for_uri(url, None::<&gio::AppLaunchContext>) {
        log::error!("No browser to show the pages in either: {e}");
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn blank_is_one_colour() {
        let mut data = [9, 9, 9, 0].repeat(50);
        data[7] = 255;
        assert!(one_colour(&data));
        data[120] = 10;
        assert!(!one_colour(&data));
    }

    #[test]
    fn each_remedy_in_turn() {
        assert_eq!(remedy(Failure::Crashed, false), Remedy::Rebuild);
        assert_eq!(remedy(Failure::Crashed, false), Remedy::Software);
        assert_eq!(remedy(Failure::Empty, false), Remedy::Software);
        assert!(!gave_up());
        assert_eq!(remedy(Failure::Empty, true), Remedy::Browser);
        assert!(gave_up());
    }

    #[test]
    fn another_version_tries_acceleration_again() {
        let dir = tempfile::tempdir().unwrap();
        let marker = dir.path().join("m");
        assert!(!is_marked(&marker));
        std::fs::write(&marker, VERSION).unwrap();
        assert!(is_marked(&marker));
        std::fs::write(&marker, "V.R.0.0").unwrap();
        assert!(!is_marked(&marker));
    }
}
