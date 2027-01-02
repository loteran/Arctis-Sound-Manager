//! `com.canonical.dbusmenu`: the context menu as the desktop's panel reads
//! it, with the properties Qt gives a QMenu.

use super::Tray;
use super::menu::{Action, Item, Kind};
use std::collections::HashMap;
use std::sync::Weak;
use zbus::object_server::SignalEmitter;
use zbus::zvariant::Value;
use zbus::{fdo, interface};

type Props = HashMap<String, Value<'static>>;
/// `(ia{sv}av)`
type Layout = (i32, Props, Vec<Value<'static>>);

/// The menu as last built. Every build gets new ids, so that a click on an
/// old one cannot hit another entry.
pub struct Model {
    pub revision: u32,
    last_id: i32,
    root: Item,
}

impl Default for Model {
    fn default() -> Self {
        let root = Item { kind: Kind::Submenu(Vec::new()), ..Item::default() };
        Model { revision: 0, last_id: 0, root }
    }
}

fn walk(items: &mut [Item], f: &mut impl FnMut(&mut Item)) {
    for i in items {
        f(i);
        if let Kind::Submenu(c) = &mut i.kind {
            walk(c, f);
        }
    }
}

impl Model {
    pub fn set(&mut self, mut items: Vec<Item>) {
        walk(&mut items, &mut |i| {
            self.last_id = self.last_id.checked_add(1).unwrap_or(1);
            i.id = self.last_id;
        });
        self.root.kind = Kind::Submenu(items);
        self.revision = self.revision.wrapping_add(1);
    }

    /// The item with this id; 0 is the menu itself.
    fn find(&self, id: i32) -> Option<&Item> {
        fn within(item: &Item, id: i32) -> Option<&Item> {
            if item.id == id {
                return Some(item);
            }
            let Kind::Submenu(c) = &item.kind else { return None };
            c.iter().find_map(|i| within(i, id))
        }
        within(&self.root, id)
    }

    #[cfg(test)]
    pub fn label(&self, id: i32) -> Option<&str> {
        self.find(id).map(|i| i.label.as_str())
    }

    fn action(&self, id: i32) -> Option<Action> {
        match self.find(id)? {
            Item { disabled: false, kind: Kind::Entry(a), .. } => a.clone(),
            _ => None,
        }
    }
}

/// Qt's `&` mnemonic as dbusmenu's `_`: the first one, unless it is last.
fn mnemonic(label: &str) -> String {
    match label.find('&') {
        Some(i) if i + 1 < label.len() => format!("{}_{}", &label[..i], &label[i + 1..]),
        _ => label.to_string(),
    }
}

/// The item's properties, only those in `names` unless that is empty.
fn props(item: &Item, names: &[String]) -> Props {
    let mut p: Vec<(&str, Value<'static>)> = Vec::new();
    if item.id == 0 {
        p.push(("children-display", "submenu".into()));
    } else {
        match &item.kind {
            Kind::Separator => p.push(("type", "separator".into())),
            kind => {
                p.push(("label", mnemonic(&item.label).into()));
                p.push(("enabled", (!item.disabled).into()));
                if matches!(kind, Kind::Submenu(_)) {
                    p.push(("children-display", "submenu".into()));
                }
            }
        }
        p.push(("visible", true.into()));
    }
    let wanted = |k: &str| names.is_empty() || names.iter().any(|n| n == k);
    p.into_iter().filter(|(k, _)| wanted(k)).map(|(k, v)| (k.to_string(), v)).collect()
}

fn layout(item: &Item, depth: i32, names: &[String]) -> Layout {
    let children = match &item.kind {
        Kind::Submenu(c) if depth != 0 => {
            let depth = depth.saturating_sub(1).max(-1);
            c.iter().map(|i| Value::from(layout(i, depth, names))).collect()
        }
        _ => Vec::new(),
    };
    (item.id, props(item, names), children)
}

pub struct DBusMenu(pub Weak<Tray>);

impl DBusMenu {
    fn tray(&self) -> fdo::Result<std::sync::Arc<Tray>> {
        self.0.upgrade().ok_or_else(|| fdo::Error::Failed("the tray is gone".into()))
    }

    fn with_item<T>(&self, id: i32, f: impl FnOnce(&Model, &Item) -> T) -> fdo::Result<T> {
        let tray = self.tray()?;
        let model = tray.menu();
        let item =
            model.find(id).ok_or_else(|| fdo::Error::Failed("unknown menu item id".into()))?;
        Ok(f(&model, item))
    }
}

#[interface(name = "com.canonical.dbusmenu")]
impl DBusMenu {
    #[zbus(out_args("revision", "layout"))]
    fn get_layout(
        &self, parent_id: i32, recursion_depth: i32, property_names: Vec<String>,
    ) -> fdo::Result<(u32, Layout)> {
        self.with_item(parent_id, |m, i| (m.revision, layout(i, recursion_depth, &property_names)))
    }

    #[zbus(out_args("properties"))]
    fn get_group_properties(
        &self, ids: Vec<i32>, property_names: Vec<String>,
    ) -> fdo::Result<Vec<(i32, Props)>> {
        let tray = self.tray()?;
        let model = tray.menu();
        let items = ids.iter().filter_map(|id| model.find(*id));
        Ok(items.map(|i| (i.id, props(i, &property_names))).collect())
    }

    #[zbus(out_args("value"))]
    fn get_property(&self, id: i32, name: String) -> fdo::Result<Value<'static>> {
        let found = self.with_item(id, |_, i| props(i, &[]).remove(&name))?;
        found.ok_or_else(|| fdo::Error::Failed("unknown menu item property".into()))
    }

    fn event(
        &self, id: i32, event_id: String, _data: Value<'_>, _timestamp: u32,
    ) -> fdo::Result<()> {
        if event_id == "clicked" {
            let tray = self.tray()?;
            let action = tray.menu().action(id);
            if let Some(a) = action {
                // Actions take their time; the panel does not wait.
                std::thread::spawn(move || tray.act(a));
            }
        }
        Ok(())
    }

    #[zbus(out_args("id_errors"))]
    fn event_group(&self, events: Vec<(i32, String, Value<'_>, u32)>) -> fdo::Result<Vec<i32>> {
        let mut unknown = Vec::new();
        for (id, event, data, time) in events {
            if self.with_item(id, |_, _| ()).is_err() {
                unknown.push(id);
            } else {
                self.event(id, event, data, time)?;
            }
        }
        Ok(unknown)
    }

    /// The menu is rebuilt here, before the panel draws it.
    #[zbus(out_args("need_update"))]
    async fn about_to_show(
        &self, id: i32, #[zbus(signal_emitter)] emitter: SignalEmitter<'_>,
    ) -> fdo::Result<bool> {
        if id != 0 {
            return Ok(false);
        }
        let revision = self.tray()?.rebuild_menu();
        Self::layout_updated(&emitter, revision, 0).await?;
        Ok(true)
    }

    #[zbus(out_args("updates_needed", "id_errors"))]
    async fn about_to_show_group(
        &self, ids: Vec<i32>, #[zbus(signal_emitter)] emitter: SignalEmitter<'_>,
    ) -> fdo::Result<(Vec<i32>, Vec<i32>)> {
        let root = ids.contains(&0);
        if root {
            self.about_to_show(0, emitter).await?;
        }
        Ok((if root { vec![0] } else { vec![] }, vec![]))
    }

    #[zbus(property(emits_changed_signal = "const"))]
    fn version(&self) -> u32 {
        4
    }
    #[zbus(property(emits_changed_signal = "const"))]
    fn text_direction(&self) -> &str {
        "ltr"
    }
    #[zbus(property(emits_changed_signal = "const"))]
    fn status(&self) -> &str {
        "normal"
    }
    #[zbus(property(emits_changed_signal = "const"))]
    fn icon_theme_path(&self) -> Vec<String> {
        Vec::new()
    }

    #[zbus(signal)]
    pub async fn layout_updated(
        emitter: &SignalEmitter<'_>, revision: u32, parent: i32,
    ) -> zbus::Result<()>;
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn mnemonics() {
        for (label, want) in [
            ("Gaming & Fun", "Gaming _ Fun"), ("A&B", "A_B"), ("end&", "end&"),
            ("plain_x", "plain_x"), ("&é", "_é"),
        ] {
            assert_eq!(mnemonic(label), want);
        }
    }

    #[test]
    fn ids_are_never_reused() {
        let entry = |a| Item { kind: Kind::Entry(Some(a)), ..Item::default() };
        let mut m = Model::default();
        let sub = Item { kind: Kind::Submenu(vec![entry(Action::Open)]), ..Item::default() };
        m.set(vec![sub, Item { disabled: true, ..entry(Action::Exit) }]);
        assert_eq!((m.action(1), m.action(2), m.action(3)), (None, Some(Action::Open), None));
        m.set(vec![entry(Action::Exit)]);
        assert_eq!((m.action(2), m.action(4)), (None, Some(Action::Exit)));
        let (id, _, children) = layout(m.find(0).unwrap(), 0, &[]);
        assert_eq!((id, children.len(), m.revision), (0, 0, 2));
        assert_eq!(layout(m.find(0).unwrap(), -1, &[]).2.len(), 1);
    }
}
