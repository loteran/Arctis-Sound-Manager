package tray

import (
	"strings"
	"sync"

	"github.com/godbus/dbus/v5"
	"github.com/godbus/dbus/v5/introspect"
	"github.com/godbus/dbus/v5/prop"
)

// com.canonical.dbusmenu, the way Qt's QDBusMenuAdaptor exports a QMenu.

const (
	menuIface = "com.canonical.dbusmenu"
	// MenuPath is where Qt exports the tray's context menu.
	MenuPath = dbus.ObjectPath("/MenuBar")
)

// Item is one QAction / QMenu of the context menu.
type Item struct {
	ID        int32
	Label     string
	Separator bool
	Disabled  bool
	// Checkable with Radio (an exclusive QActionGroup) or a checkmark.
	Checkable, Radio, Checked bool
	// Submenu: Children is a QMenu's actions.
	Submenu  bool
	Children []*Item
	OnClick  func()
}

// Menu is a QMenu under construction (menu_setup's addAction/addMenu/addSeparator).
type Menu struct {
	items  []*Item
	nextID *int32
}

func (m *Menu) id() int32 { *m.nextID++; return *m.nextID }

// Action is addAction(label).
func (m *Menu) Action(label string, on func()) *Item {
	it := &Item{ID: m.id(), Label: label, OnClick: on}
	m.items = append(m.items, it)
	return it
}

// Separator is addSeparator().
func (m *Menu) Separator() *Item {
	it := &Item{ID: m.id(), Separator: true}
	m.items = append(m.items, it)
	return it
}

// Sub is QMenu(label); it is appended by AddMenu.
func (m *Menu) Sub(label string) (*Menu, *Item) {
	sub := &Menu{nextID: m.nextID}
	it := &Item{ID: m.id(), Label: label, Submenu: true}
	return sub, it
}

// AddMenu is addMenu(sub).
func (m *Menu) AddMenu(it *Item, sub *Menu) {
	it.Children = sub.items
	m.items = append(m.items, it)
}

// Items are the actions added so far.
func (m *Menu) Items() []*Item { return m.items }

// convertMnemonic is QDBusMenuItem::convertMnemonic: the first '&' that is
// not the last character becomes dbusmenu's '_'.
func convertMnemonic(label string) string {
	i := strings.IndexByte(label, '&')
	if i < 0 || i == len(label)-1 {
		return label
	}
	return label[:i] + "_" + label[i+1:]
}

// props is QDBusMenuItem's property set.
func (it *Item) props() map[string]dbus.Variant {
	p := map[string]dbus.Variant{}
	if it.Separator {
		p["type"] = dbus.MakeVariant("separator")
	} else {
		p["label"] = dbus.MakeVariant(convertMnemonic(it.Label))
		if it.Submenu {
			p["children-display"] = dbus.MakeVariant("submenu")
		}
		p["enabled"] = dbus.MakeVariant(!it.Disabled)
		if it.Checkable {
			tt := "checkmark"
			if it.Radio {
				tt = "radio"
			}
			p["toggle-type"] = dbus.MakeVariant(tt)
			st := int32(0)
			if it.Checked {
				st = 1
			}
			p["toggle-state"] = dbus.MakeVariant(st)
		}
	}
	p["visible"] = dbus.MakeVariant(true)
	return p
}

func filterProps(p map[string]dbus.Variant, names []string) map[string]dbus.Variant {
	if len(names) == 0 {
		return p
	}
	out := map[string]dbus.Variant{}
	for _, n := range names {
		if v, ok := p[n]; ok {
			out[n] = v
		}
	}
	return out
}

type layout struct {
	ID       int32
	Props    map[string]dbus.Variant
	Children []dbus.Variant
}

type groupProps struct {
	ID    int32
	Props map[string]dbus.Variant
}

type menuEvent struct {
	ID        int32
	EventID   string
	Data      dbus.Variant
	Timestamp uint32
}

// dbusMenu is the exported object.
type dbusMenu struct {
	mu       sync.Mutex
	conn     *dbus.Conn
	revision uint32
	root     *Item
	byID     map[int32]*Item
	// aboutToShow rebuilds the menu (QMenu::aboutToShow → start_polling);
	// closed is aboutToHide (stop_polling).
	aboutToShow func()
	closed      func()
}

func (d *dbusMenu) setItems(items []*Item) {
	d.mu.Lock()
	d.root = &Item{ID: 0, Submenu: true, Children: items}
	d.byID = map[int32]*Item{}
	var walk func(*Item)
	walk = func(it *Item) {
		d.byID[it.ID] = it
		for _, c := range it.Children {
			walk(c)
		}
	}
	walk(d.root)
	d.revision++
	rev := d.revision
	conn := d.conn
	d.mu.Unlock()
	if conn != nil {
		_ = conn.Emit(MenuPath, menuIface+".LayoutUpdated", rev, int32(0))
	}
}

func (d *dbusMenu) layoutOf(it *Item, depth int32, names []string) layout {
	l := layout{ID: it.ID, Children: []dbus.Variant{}}
	if it.ID == 0 {
		l.Props = filterProps(map[string]dbus.Variant{"children-display": dbus.MakeVariant("submenu")}, names)
	} else {
		l.Props = filterProps(it.props(), names)
	}
	if depth != 0 {
		for _, c := range it.Children {
			l.Children = append(l.Children, dbus.MakeVariant(d.layoutOf(c, depth-1, names)))
		}
	}
	return l
}

func (d *dbusMenu) GetLayout(parent, depth int32, names []string) (uint32, layout, *dbus.Error) {
	d.mu.Lock()
	defer d.mu.Unlock()
	it := d.byID[parent]
	if it == nil {
		return d.revision, layout{}, dbus.MakeFailedError(errUnknownID)
	}
	return d.revision, d.layoutOf(it, depth, names), nil
}

func (d *dbusMenu) GetGroupProperties(ids []int32, names []string) ([]groupProps, *dbus.Error) {
	d.mu.Lock()
	defer d.mu.Unlock()
	out := []groupProps{}
	for _, id := range ids {
		if it := d.byID[id]; it != nil {
			p := it.props()
			if id == 0 {
				p = map[string]dbus.Variant{"children-display": dbus.MakeVariant("submenu")}
			}
			out = append(out, groupProps{id, filterProps(p, names)})
		}
	}
	return out, nil
}

func (d *dbusMenu) GetProperty(id int32, name string) (dbus.Variant, *dbus.Error) {
	d.mu.Lock()
	defer d.mu.Unlock()
	if it := d.byID[id]; it != nil {
		if v, ok := it.props()[name]; ok {
			return v, nil
		}
	}
	return dbus.MakeVariant(""), dbus.MakeFailedError(errUnknownID)
}

func (d *dbusMenu) event(id int32, eventID string) {
	d.mu.Lock()
	it := d.byID[id]
	d.mu.Unlock()
	switch eventID {
	case "clicked":
		if it != nil && !it.Disabled && it.OnClick != nil {
			go it.OnClick()
		}
	case "closed":
		if id == 0 && d.closed != nil {
			d.closed()
		}
	}
}

func (d *dbusMenu) Event(id int32, eventID string, _ dbus.Variant, _ uint32) *dbus.Error {
	d.event(id, eventID)
	return nil
}

func (d *dbusMenu) EventGroup(events []menuEvent) ([]int32, *dbus.Error) {
	bad := []int32{}
	for _, e := range events {
		d.mu.Lock()
		_, ok := d.byID[e.ID]
		d.mu.Unlock()
		if !ok {
			bad = append(bad, e.ID)
			continue
		}
		d.event(e.ID, e.EventID)
	}
	return bad, nil
}

// AboutToShow on the root is QMenu::aboutToShow: the menu is rebuilt now,
// before the host draws it.
func (d *dbusMenu) AboutToShow(id int32) (bool, *dbus.Error) {
	if id == 0 && d.aboutToShow != nil {
		d.aboutToShow()
		return true, nil
	}
	return false, nil
}

func (d *dbusMenu) AboutToShowGroup(ids []int32) ([]int32, []int32, *dbus.Error) {
	updates := []int32{}
	for _, id := range ids {
		if ok, _ := d.AboutToShow(id); ok {
			updates = append(updates, id)
		}
	}
	return updates, []int32{}, nil
}

type errString string

func (e errString) Error() string { return string(e) }

const errUnknownID = errString("unknown menu item id")

const menuIntrospect = `<interface name="com.canonical.dbusmenu">
  <property name="Version" type="u" access="read"/>
  <property name="TextDirection" type="s" access="read"/>
  <property name="Status" type="s" access="read"/>
  <property name="IconThemePath" type="as" access="read"/>
  <method name="GetLayout"><arg type="i" name="parentId" direction="in"/><arg type="i" name="recursionDepth" direction="in"/><arg type="as" name="propertyNames" direction="in"/><arg type="u" name="revision" direction="out"/><arg type="(ia{sv}av)" name="layout" direction="out"/></method>
  <method name="GetGroupProperties"><arg type="ai" name="ids" direction="in"/><arg type="as" name="propertyNames" direction="in"/><arg type="a(ia{sv})" name="properties" direction="out"/></method>
  <method name="GetProperty"><arg type="i" name="id" direction="in"/><arg type="s" name="name" direction="in"/><arg type="v" name="value" direction="out"/></method>
  <method name="Event"><arg type="i" name="id" direction="in"/><arg type="s" name="eventId" direction="in"/><arg type="v" name="data" direction="in"/><arg type="u" name="timestamp" direction="in"/></method>
  <method name="EventGroup"><arg type="a(isvu)" name="events" direction="in"/><arg type="ai" name="idErrors" direction="out"/></method>
  <method name="AboutToShow"><arg type="i" name="id" direction="in"/><arg type="b" name="needUpdate" direction="out"/></method>
  <method name="AboutToShowGroup"><arg type="ai" name="ids" direction="in"/><arg type="ai" name="updatesNeeded" direction="out"/><arg type="ai" name="idErrors" direction="out"/></method>
  <signal name="ItemsPropertiesUpdated"><arg type="a(ia{sv})" name="updatedProps"/><arg type="a(ias)" name="removedProps"/></signal>
  <signal name="LayoutUpdated"><arg type="u" name="revision"/><arg type="i" name="parent"/></signal>
  <signal name="ItemActivationRequested"><arg type="i" name="id"/><arg type="u" name="timestamp"/></signal>
</interface>`

func (d *dbusMenu) export(conn *dbus.Conn) error {
	d.mu.Lock()
	d.conn = conn
	d.mu.Unlock()
	if err := conn.Export(d, MenuPath, menuIface); err != nil {
		return err
	}
	props := prop.Map{menuIface: {
		"Version":       {Value: uint32(4), Emit: prop.EmitFalse},
		"TextDirection": {Value: "ltr", Emit: prop.EmitFalse},
		"Status":        {Value: "normal", Emit: prop.EmitFalse},
		"IconThemePath": {Value: []string{}, Emit: prop.EmitFalse},
	}}
	if _, err := prop.Export(conn, MenuPath, props); err != nil {
		return err
	}
	return conn.Export(introspect.NewIntrospectable(&introspect.Node{
		Name: string(MenuPath),
		Interfaces: []introspect.Interface{introspect.IntrospectData, prop.IntrospectData,
			mustIface(menuIntrospect)},
	}), MenuPath, "org.freedesktop.DBus.Introspectable")
}
