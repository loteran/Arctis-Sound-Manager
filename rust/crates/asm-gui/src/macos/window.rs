//! The main window: the pages in a WKWebView. It is built when it is first
//! opened, and closing only hides it. Main thread only.

use crate::backend::Served;
use crate::tray::APP_NAME;
use block2::DynBlock;
use objc2::rc::Retained;
use objc2::runtime::{NSObject, ProtocolObject};
use objc2::{DefinedClass, MainThreadMarker, MainThreadOnly, define_class, msg_send, sel};
use objc2_app_kit::{
    NSApplication, NSBackingStoreType, NSEventModifierFlags, NSMenu, NSMenuItem, NSWindow, NSWindowDelegate,
    NSWindowStyleMask, NSWorkspace,
};
use objc2_foundation::{NSObjectProtocol, NSPoint, NSRect, NSSize, NSString, NSURL, NSURLRequest};
use objc2_web_kit::{
    WKNavigationAction, WKNavigationActionPolicy, WKNavigationDelegate, WKUIDelegate, WKWebView,
    WKWebViewConfiguration, WKWindowFeatures,
};
use std::cell::RefCell;

const SIZE: NSSize = NSSize::new(1400.0, 990.0);
const MIN_SIZE: NSSize = NSSize::new(900.0, 650.0);

define_class!(
    // SAFETY: NSObject has no rules for subclasses, and there is no Drop.
    #[unsafe(super(NSObject))]
    #[thread_kind = MainThreadOnly]
    #[ivars = Served]
    struct Keeper;

    unsafe impl NSObjectProtocol for Keeper {}

    unsafe impl NSWindowDelegate for Keeper {
        #[unsafe(method(windowShouldClose:))]
        fn should_close(&self, window: &NSWindow) -> bool {
            window.orderOut(None);
            false
        }
    }

    unsafe impl WKNavigationDelegate for Keeper {
        /// Pages stay in the window, other addresses open in the browser.
        #[unsafe(method(webView:decidePolicyForNavigationAction:decisionHandler:))]
        fn decide(
            &self, _view: &WKWebView, action: &WKNavigationAction,
            decide: &DynBlock<dyn Fn(WKNavigationActionPolicy)>,
        ) {
            let ours = address(action).is_some_and(|a| a.starts_with(&self.ivars().origin));
            if !ours {
                open_outside(action);
            }
            decide.call((if ours { WKNavigationActionPolicy::Allow } else { WKNavigationActionPolicy::Cancel },));
        }

        #[unsafe(method(webViewWebContentProcessDidTerminate:))]
        fn crashed(&self, view: &WKWebView) {
            log::warn!("The pages' process ended, loading them again");
            load(view, &self.ivars().url);
        }
    }

    unsafe impl WKUIDelegate for Keeper {
        /// What asks for a window of its own.
        #[unsafe(method_id(webView:createWebViewWithConfiguration:forNavigationAction:windowFeatures:))]
        fn new_window(
            &self, _view: &WKWebView, _with: &WKWebViewConfiguration, action: &WKNavigationAction,
            _features: &WKWindowFeatures,
        ) -> Option<Retained<WKWebView>> {
            open_outside(action);
            None
        }
    }
);

fn address(action: &WKNavigationAction) -> Option<String> {
    // SAFETY: plain getters of an action WebKit just handed over.
    unsafe { action.request() }.URL()?.absoluteString().map(|s| s.to_string())
}

fn open_outside(action: &WKNavigationAction) {
    // SAFETY: as above.
    let Some(url) = unsafe { action.request() }.URL() else { return };
    let text = address(action).unwrap_or_default();
    // A page has no business starting programs.
    if !text.starts_with("https://") && !text.starts_with("http://") {
        return log::warn!("not opened: {text}");
    }
    if !NSWorkspace::sharedWorkspace().openURL(&url) {
        log::warn!("{text}: no program opens it");
    }
}

fn load(view: &WKWebView, url: &str) {
    let Some(url) = NSURL::URLWithString(&NSString::from_str(url)) else {
        return log::error!("not an address: {url}");
    };
    // SAFETY: the request is a complete one.
    unsafe { view.loadRequest(&NSURLRequest::requestWithURL(&url)) };
}

thread_local! {
    /// Kept: the window and the view hold their delegate weakly.
    static WINDOW: RefCell<Option<(Retained<NSWindow>, Retained<Keeper>)>> = const { RefCell::new(None) };
}

fn new(served: &Served, main: MainThreadMarker) -> (Retained<NSWindow>, Retained<Keeper>) {
    let keeper = Keeper::alloc(main).set_ivars(served.clone());
    // SAFETY: NSObject's init takes nothing.
    let keeper: Retained<Keeper> = unsafe { msg_send![super(keeper), init] };

    let style = NSWindowStyleMask::Titled
        | NSWindowStyleMask::Closable
        | NSWindowStyleMask::Miniaturizable
        | NSWindowStyleMask::Resizable;
    let frame = NSRect::new(NSPoint::ZERO, SIZE);
    // SAFETY: a buffered window with a view as large as itself; it is not
    // released when closed, the Retained does that.
    let window = unsafe {
        let window = NSWindow::initWithContentRect_styleMask_backing_defer(
            NSWindow::alloc(main), frame, style, NSBackingStoreType::Buffered, false,
        );
        window.setReleasedWhenClosed(false);
        let view = WKWebView::initWithFrame_configuration(
            WKWebView::alloc(main), frame, &WKWebViewConfiguration::new(main),
        );
        view.setNavigationDelegate(Some(ProtocolObject::from_ref(&*keeper)));
        view.setUIDelegate(Some(ProtocolObject::from_ref(&*keeper)));
        view.setInspectable(std::env::var_os("ASM_GUI_DEVTOOLS").is_some());
        load(&view, &served.url);
        window.setContentView(Some(&view));
        window
    };
    window.setTitle(&NSString::from_str(APP_NAME));
    window.setContentMinSize(MIN_SIZE);
    window.setDelegate(Some(ProtocolObject::from_ref(&*keeper)));
    window.center();
    // Where the user left it; also shrinks it to a small screen.
    window.setFrameAutosaveName(&NSString::from_str("main"));
    (window, keeper)
}

/// Shows and raises the window.
pub fn open(served: &Served, main: MainThreadMarker) {
    let window = WINDOW.with_borrow_mut(|w| w.get_or_insert_with(|| new(served, main)).0.clone());
    window.deminiaturize(None);
    window.makeKeyAndOrderFront(None);
    // `activate` alone waits for the active program to yield.
    #[allow(deprecated)]
    NSApplication::sharedApplication(main).activateIgnoringOtherApps(true);
}

/// The menus nobody sees (there is no Dock icon) but whose keys work: copy
/// and paste in the pages, closing the window, quitting.
pub fn install_keys(main: MainThreadMarker) {
    let bar = NSMenu::new(main);
    let add = |title: &str, entries: &[(&str, objc2::runtime::Sel, &str)]| {
        let menu = NSMenu::initWithTitle(NSMenu::alloc(main), &NSString::from_str(title));
        for (label, action, key) in entries {
            // SAFETY: standard actions, which take the sender; without a
            // target they go to whoever has the focus and knows them.
            let item = unsafe {
                NSMenuItem::initWithTitle_action_keyEquivalent(
                    NSMenuItem::alloc(main),
                    &NSString::from_str(label),
                    Some(*action),
                    &NSString::from_str(key),
                )
            };
            // An upper-case key means Shift as well.
            item.setKeyEquivalentModifierMask(NSEventModifierFlags::Command);
            menu.addItem(&item);
        }
        let holder = NSMenuItem::new(main);
        holder.setSubmenu(Some(&menu));
        bar.addItem(&holder);
    };
    add(APP_NAME, &[("Hide", sel!(hide:), "h"), ("Quit", sel!(terminate:), "q")]);
    add(
        "Edit",
        &[
            ("Undo", sel!(undo:), "z"),
            ("Redo", sel!(redo:), "Z"),
            ("Cut", sel!(cut:), "x"),
            ("Copy", sel!(copy:), "c"),
            ("Paste", sel!(paste:), "v"),
            ("Select All", sel!(selectAll:), "a"),
        ],
    );
    add("Window", &[("Close", sel!(performClose:), "w"), ("Minimize", sel!(performMiniaturize:), "m")]);
    NSApplication::sharedApplication(main).setMainMenu(Some(&bar));
}
