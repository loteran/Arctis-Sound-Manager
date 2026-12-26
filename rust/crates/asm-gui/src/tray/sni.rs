//! `org.kde.StatusNotifierItem`: the tray item, as Qt exports a
//! QSystemTrayIcon.

use super::icon::Pixmap;
use super::{APP_NAME, Tray};
use std::sync::Weak;
use zbus::interface;
use zbus::object_server::SignalEmitter;
use zbus::zvariant::ObjectPath;

pub const ITEM_PATH: &str = "/StatusNotifierItem";
pub const MENU_PATH: &str = "/MenuBar";

/// `(sa(iiay)ss)`: icon name, icon, title, text.
type ToolTip = (String, Vec<Pixmap>, String, String);

/// What the panel shows, replaced as the headset's status changes.
#[derive(Default)]
pub struct Shown {
    pub icon: Pixmap,
    pub tooltip: String,
    /// What the panel handed over for the click that follows.
    pub activation_token: Option<String>,
}

pub struct StatusNotifierItem(pub Weak<Tray>);

impl StatusNotifierItem {
    fn read<T: Default>(&self, f: impl FnOnce(&mut Shown) -> T) -> T {
        self.0.upgrade().map(|t| f(&mut t.shown())).unwrap_or_default()
    }
}

#[interface(name = "org.kde.StatusNotifierItem")]
impl StatusNotifierItem {
    /// A left click.
    fn activate(&self, _x: i32, _y: i32) {
        if let Some(tray) = self.0.upgrade() {
            let token = tray.shown().activation_token.take();
            tray.host.open_window(token);
        }
    }
    fn secondary_activate(&self, _x: i32, _y: i32) {}
    fn context_menu(&self, _x: i32, _y: i32) {}
    fn scroll(&self, _delta: i32, _orientation: String) {}
    fn provide_xdg_activation_token(&self, token: String) {
        self.read(|s| s.activation_token = Some(token));
    }

    #[zbus(property(emits_changed_signal = "const"))]
    fn category(&self) -> &str {
        "ApplicationStatus"
    }
    #[zbus(property(emits_changed_signal = "const"))]
    fn id(&self) -> &str {
        APP_NAME
    }
    #[zbus(property(emits_changed_signal = "const"))]
    fn title(&self) -> &str {
        APP_NAME
    }
    #[zbus(property(emits_changed_signal = "const"))]
    fn status(&self) -> &str {
        "Active"
    }
    #[zbus(property(emits_changed_signal = "const"))]
    fn window_id(&self) -> i32 {
        0
    }
    #[zbus(property(emits_changed_signal = "const"))]
    fn icon_theme_path(&self) -> &str {
        ""
    }
    #[zbus(property(emits_changed_signal = "const"))]
    fn menu(&self) -> ObjectPath<'static> {
        ObjectPath::from_static_str_unchecked(MENU_PATH)
    }
    #[zbus(property(emits_changed_signal = "const"))]
    fn item_is_menu(&self) -> bool {
        false
    }
    #[zbus(property(emits_changed_signal = "const"))]
    fn icon_name(&self) -> &str {
        ""
    }
    #[zbus(property(emits_changed_signal = "false"))]
    fn icon_pixmap(&self) -> Vec<Pixmap> {
        vec![self.read(|s| s.icon.clone())]
    }
    #[zbus(property(emits_changed_signal = "const"))]
    fn overlay_icon_name(&self) -> &str {
        ""
    }
    #[zbus(property(emits_changed_signal = "const"))]
    fn overlay_icon_pixmap(&self) -> Vec<Pixmap> {
        Vec::new()
    }
    #[zbus(property(emits_changed_signal = "const"))]
    fn attention_icon_name(&self) -> &str {
        ""
    }
    #[zbus(property(emits_changed_signal = "const"))]
    fn attention_icon_pixmap(&self) -> Vec<Pixmap> {
        Vec::new()
    }
    #[zbus(property(emits_changed_signal = "const"))]
    fn attention_movie_name(&self) -> &str {
        ""
    }
    #[zbus(property(emits_changed_signal = "false"))]
    fn tool_tip(&self) -> ToolTip {
        (String::new(), Vec::new(), self.read(|s| s.tooltip.clone()), String::new())
    }

    #[zbus(signal)]
    pub async fn new_icon(emitter: &SignalEmitter<'_>) -> zbus::Result<()>;
    #[zbus(signal)]
    pub async fn new_tool_tip(emitter: &SignalEmitter<'_>) -> zbus::Result<()>;
}
