//! The icon in the menu bar and its menu. Main thread only.

use crate::tray::menu::{Action, Item, Kind};
use crate::tray::{APP_NAME, Tray};
use asm_base::assets;
use objc2::rc::Retained;
use objc2::runtime::{AnyObject, NSObject, ProtocolObject};
use objc2::{AnyThread, DefinedClass, MainThreadMarker, MainThreadOnly, define_class, msg_send, sel};
use objc2_app_kit::{
    NSCellImagePosition, NSImage, NSMenu, NSMenuDelegate, NSMenuItem, NSStatusBar, NSStatusItem,
    NSVariableStatusItemLength,
};
use objc2_foundation::{NSObjectProtocol, NSSize, NSString};
use std::cell::RefCell;
use std::sync::Arc;

struct State {
    tray: Arc<Tray>,
    /// What the entries of the open menu do, by their tag.
    actions: RefCell<Vec<Action>>,
}

define_class!(
    // SAFETY: NSObject has no rules for subclasses, and there is no Drop.
    #[unsafe(super(NSObject))]
    #[thread_kind = MainThreadOnly]
    #[ivars = State]
    struct Owner;

    unsafe impl NSObjectProtocol for Owner {}

    unsafe impl NSMenuDelegate for Owner {
        /// Built when it is opened, so that nothing has to be kept up to date.
        #[unsafe(method(menuNeedsUpdate:))]
        fn needs_update(&self, menu: &NSMenu) {
            self.ivars().actions.borrow_mut().clear();
            menu.removeAllItems();
            self.fill(menu, self.ivars().tray.menu());
        }
    }

    impl Owner {
        #[unsafe(method(picked:))]
        fn picked(&self, item: &NSMenuItem) {
            let action = usize::try_from(item.tag()).ok();
            let action = action.and_then(|i| self.ivars().actions.borrow().get(i).cloned());
            if let Some(action) = action {
                let tray = self.ivars().tray.clone();
                std::thread::spawn(move || tray.act(action));
            }
        }
    }
);

impl Owner {
    fn new(tray: Arc<Tray>, main: MainThreadMarker) -> Retained<Owner> {
        let this = Owner::alloc(main).set_ivars(State { tray, actions: RefCell::default() });
        // SAFETY: NSObject's init takes nothing.
        unsafe { msg_send![super(this), init] }
    }

    fn fill(&self, menu: &NSMenu, items: Vec<Item>) {
        let main = self.mtm();
        menu.setAutoenablesItems(false);
        for item in items {
            let entry = match item.kind {
                Kind::Separator => NSMenuItem::separatorItem(main),
                Kind::Submenu(items) => {
                    let entry = titled(&item.label, main);
                    let submenu = NSMenu::new(main);
                    self.fill(&submenu, items);
                    entry.setSubmenu(Some(&submenu));
                    entry
                }
                Kind::Entry(action) => {
                    let entry = titled(&item.label, main);
                    entry.setEnabled(action.is_some() && !item.disabled);
                    if let Some(action) = action {
                        let mut actions = self.ivars().actions.borrow_mut();
                        entry.setTag(actions.len() as isize);
                        actions.push(action);
                        let target: &AnyObject = self;
                        // SAFETY: the method exists and takes the item; this
                        // object lives as long as the menu, see `ICON`.
                        unsafe {
                            entry.setTarget(Some(target));
                            entry.setAction(Some(sel!(picked:)));
                        }
                    }
                    entry
                }
            };
            menu.addItem(&entry);
        }
    }
}

fn titled(label: &str, main: MainThreadMarker) -> Retained<NSMenuItem> {
    let entry = NSMenuItem::new(main);
    entry.setTitle(&NSString::from_str(label));
    entry
}

thread_local! {
    /// Kept: the menu holds its delegate weakly.
    static ICON: RefCell<Option<(Retained<NSStatusItem>, Retained<Owner>)>> = const { RefCell::new(None) };
}

/// Puts the icon in the menu bar.
pub fn install(tray: Arc<Tray>, main: MainThreadMarker) {
    let item = NSStatusBar::systemStatusBar().statusItemWithLength(NSVariableStatusItemLength);
    let owner = Owner::new(tray, main);
    let menu = NSMenu::new(main);
    menu.setDelegate(Some(ProtocolObject::from_ref(&*owner)));
    item.setMenu(Some(&menu));
    if let Some(button) = item.button(main) {
        let path = assets::dir("ASM_GUI_IMAGES", "gui/images").join("steelseries_logo.svg");
        let image = NSImage::initWithContentsOfFile(
            NSImage::alloc(),
            &NSString::from_str(&path.to_string_lossy()),
        );
        match image {
            Some(image) => {
                image.setSize(NSSize::new(18.0, 18.0));
                // Drawn in the menu bar's own colour, light or dark.
                image.setTemplate(true);
                button.setImage(Some(&image));
                button.setImagePosition(NSCellImagePosition::ImageLeading);
            }
            None => {
                log::warn!("{}: not an image", path.display());
                button.setTitle(&NSString::from_str("ASM"));
            }
        }
        button.setToolTip(Some(&NSString::from_str(APP_NAME)));
    }
    ICON.set(Some((item, owner)));
}

pub fn show(title: &str, tooltip: &str, main: MainThreadMarker) {
    ICON.with_borrow(|icon| {
        let Some(button) = icon.as_ref().and_then(|(item, _)| item.button(main)) else { return };
        if button.image().is_some() {
            button.setTitle(&NSString::from_str(title));
        }
        button.setToolTip(Some(&NSString::from_str(tooltip)));
    });
}
