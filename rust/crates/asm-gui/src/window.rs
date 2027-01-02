//! The main window: a WebKit view of the front end. Closing it only hides
//! it, ASM stays in the tray. Main thread only.

use asm_base::assets;
use gtk::prelude::*;
use gtk::{gdk, gio, glib};
use std::cell::{Cell, RefCell};
use std::rc::Rc;
use webkit2gtk::{
    HardwareAccelerationPolicy, NavigationPolicyDecision, NavigationPolicyDecisionExt,
    PolicyDecisionExt, PolicyDecisionType, SettingsExt, URIRequestExt, UserContentManagerExt,
    WebView, WebViewExt,
};

use crate::backend::Served;
use crate::rescue::{self, Remedy};
use crate::tray::APP_NAME;

const SIZE: (i32, i32) = (1400, 990);
const MIN_SIZE: (i32, i32) = (900, 650);
/// The page's message that starts dragging files.
const DRAG_MESSAGE: &str = "asmDrag";
const DRAG_URIS: u32 = 0;
const DRAG_TEXT: u32 = 1;

/// Starts the program again; the window opens if it is told so.
type Restart = Rc<dyn Fn(bool)>;

thread_local! {
    static WINDOW: RefCell<Option<gtk::Window>> = const { RefCell::new(None) };
    static RESTART: RefCell<Option<Restart>> = const { RefCell::new(None) };
    static CLOSING_QUITS: Cell<bool> = const { Cell::new(false) };
}

/// Closing the window ends the program: there is no tray to come back from.
pub fn closing_quits() {
    CLOSING_QUITS.set(true);
}

/// How to start the program again without graphics acceleration.
pub fn restart_with(f: impl Fn(bool) + 'static) {
    RESTART.set(Some(Rc::new(f)));
}

pub fn is_built() -> bool {
    WINDOW.with_borrow(Option::is_some)
}

/// Builds the window, hidden, and loads the page; once.
pub fn build(served: &Served) {
    if !is_built() {
        let win = new(served);
        WINDOW.set(Some(win));
    }
}

/// Shows and raises the window; `token` lets it take the focus.
pub fn open(served: &Served, token: Option<&str>) {
    if rescue::gave_up() {
        return rescue::open_browser(&served.url);
    }
    build(served);
    let Some(win) = WINDOW.with_borrow(Clone::clone) else { return };
    if let Some(token) = token.filter(|t| !t.is_empty()) {
        win.set_startup_id(token);
    }
    win.show();
    win.present();
}

/// The window shows nothing.
fn replace(served: &Served, remedy: Remedy) {
    let Some(win) = WINDOW.take() else { return };
    let shown = win.is_visible();
    if remedy == Remedy::Software && let Some(restart) = RESTART.with_borrow(Clone::clone) {
        // Returns only when it fails.
        restart(shown);
    }
    // SAFETY: nothing else keeps it, and its view goes with it.
    unsafe { win.destroy() };
    match remedy {
        Remedy::Rebuild | Remedy::Software if shown => open(served, None),
        Remedy::Rebuild | Remedy::Software => build(served),
        Remedy::Browser if shown => rescue::open_browser(&served.url),
        Remedy::Browser => {}
    }
}

fn new(served: &Served) -> gtk::Window {
    let win = gtk::Window::new(gtk::WindowType::Toplevel);
    win.set_title(APP_NAME);
    win.set_default_size(SIZE.0, SIZE.1);
    let limits = gdk::Geometry::new(
        MIN_SIZE.0, MIN_SIZE.1, 0, 0, 0, 0, 0, 0, 0.0, 0.0, gdk::Gravity::NorthWest,
    );
    win.set_geometry_hints(None::<&gtk::Widget>, Some(&limits), gdk::WindowHints::MIN_SIZE);
    let icon = assets::dir("ASM_GUI_IMAGES", "gui/images").join("asm_logo.png");
    if let Err(e) = win.set_icon_from_file(&icon) {
        log::debug!("{}: {e}", icon.display());
    }

    let view = WebView::new();
    if let Some(s) = WebViewExt::settings(&view) {
        s.set_enable_developer_extras(std::env::var_os("ASM_GUI_DEVTOOLS").is_some());
        // A game can fill the graphics card. WebKit then gets no buffer to
        // draw into and the window stays empty.
        s.set_hardware_acceleration_policy(HardwareAccelerationPolicy::Never);
        // A link opened after an answer from the server no longer counts as a
        // click, and was blocked; `decide` hands them all to the browser.
        s.set_javascript_can_open_windows_automatically(true);
    }
    let origin = served.origin.clone();
    view.connect_decide_policy(move |_, decision, kind| decide(&origin, decision, kind));
    accept_drags(&win, &view);
    win.add(&view);
    win.connect_delete_event(|w, _| {
        if CLOSING_QUITS.get() {
            crate::mainloop::quit();
        } else {
            w.hide();
        }
        glib::Propagation::Stop
    });
    let again = served.clone();
    rescue::watch(&view, move |remedy| replace(&again, remedy));
    view.load_uri(&served.url);
    view.show_all();
    win
}

/// Pages stay in the window, other addresses open in the browser. True: the
/// decision is made.
fn decide(origin: &str, decision: &webkit2gtk::PolicyDecision, kind: PolicyDecisionType) -> bool {
    if !matches!(kind, PolicyDecisionType::NavigationAction | PolicyDecisionType::NewWindowAction) {
        return false;
    }
    let uri = decision
        .downcast_ref::<NavigationPolicyDecision>()
        .and_then(|d| d.navigation_action())
        .and_then(|a| a.request())
        .and_then(|r| r.uri());
    if uri.as_ref().is_some_and(|u| u.starts_with(origin)) {
        return false;
    }
    if let Some(uri) = uri
        && let Err(e) = gio::AppInfo::launch_default_for_uri(&uri, None::<&gio::AppLaunchContext>)
    {
        log::warn!("{uri}: {e}");
    }
    decision.ignore();
    true
}

/// The files of a drag message: `file://` URIs, one per line, nothing else.
fn dragged(message: &str) -> Option<Vec<String>> {
    let uris: Vec<_> = message.split('\n').map(String::from).collect();
    uris.iter().all(|u| u.starts_with("file://")).then_some(uris)
}

/// Drags clips out to other programs. WebKitGTK exports a page's own drag
/// as text only, so the page posts the files and GTK runs the drag.
fn accept_drags(win: &gtk::Window, view: &WebView) {
    let Some(messages) = view.user_content_manager() else { return };
    let files: Rc<RefCell<Vec<String>>> = Rc::default();
    let targets = gtk::TargetList::new(&[]);
    targets.add_uri_targets(DRAG_URIS);
    targets.add_text_targets(DRAG_TEXT);

    messages.register_script_message_handler(DRAG_MESSAGE);
    let (dragging, weak) = (files.clone(), win.downgrade());
    messages.connect_script_message_received(Some(DRAG_MESSAGE), move |_, message| {
        let text = message.js_value().map(|v| v.to_string()).unwrap_or_default();
        if let (Some(uris), Some(win)) = (dragged(&text), weak.upgrade()) {
            dragging.replace(uris);
            win.drag_begin_with_coordinates(&targets, gdk::DragAction::COPY, 1, None, -1, -1);
        }
    });
    win.connect_drag_begin(|_, drag| drag.drag_set_icon_name("video-x-generic", 0, 0));
    win.connect_drag_data_get(move |_, _, data, info, _| {
        let files = files.borrow();
        if info == DRAG_URIS {
            data.set_uris(&files.iter().map(String::as_str).collect::<Vec<_>>());
        } else {
            data.set_text(&paths(&files));
        }
    });
}

/// The files' paths, one per line.
fn paths(uris: &[String]) -> String {
    let paths = uris.iter().filter_map(|u| glib::filename_from_uri(u).ok());
    paths.map(|(p, _)| p.to_string_lossy().into_owned()).collect::<Vec<_>>().join("\n")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn only_files_are_dragged() {
        assert_eq!(dragged("file:///a%20b.mp4\nfile:///c.mp4").unwrap().len(), 2);
        for m in ["", "undefined", "https://x/", "file:///a\n", "file:///a\nhttp://b"] {
            assert_eq!(dragged(m), None, "{m:?}");
        }
        assert_eq!(paths(&["file:///a%20b.mp4".into(), "file:///c".into()]), "/a b.mp4\n/c");
    }
}
