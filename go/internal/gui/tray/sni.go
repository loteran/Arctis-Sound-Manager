package tray

import (
	"encoding/xml"
	"fmt"
	"os"
	"sync"

	"github.com/godbus/dbus/v5"
	"github.com/godbus/dbus/v5/introspect"
	"github.com/godbus/dbus/v5/prop"
)

// org.kde.StatusNotifierItem, the way Qt's QDBusTrayIcon registers a
// QSystemTrayIcon: service org.kde.StatusNotifierItem-<pid>-<n>, object
// /StatusNotifierItem, menu at /MenuBar, registered with the watcher.

const (
	sniIface    = "org.kde.StatusNotifierItem"
	sniPath     = dbus.ObjectPath("/StatusNotifierItem")
	watcherName = "org.kde.StatusNotifierWatcher"
	watcherPath = dbus.ObjectPath("/StatusNotifierWatcher")
)

// Pixmap is one (iiay) entry of IconPixmap.
type Pixmap struct {
	W, H int32
	Data []byte
}

type toolTip struct {
	IconName string
	Icon     []Pixmap
	Title    string
	Text     string
}

var instanceCount int

// SNI is the exported item.
type SNI struct {
	conn    *dbus.Conn
	Service string
	props   *prop.Properties
	mu      sync.Mutex
	token   string

	// OnActivate is a left click (QSystemTrayIcon::Trigger), with the xdg
	// activation token the host handed over just before, if any.
	OnActivate func(token string)
}

func (s *SNI) ContextMenu(x, y int32) *dbus.Error { return nil }

func (s *SNI) Activate(x, y int32) *dbus.Error {
	s.mu.Lock()
	tok := s.token
	s.token = ""
	s.mu.Unlock()
	if s.OnActivate != nil {
		go s.OnActivate(tok)
	}
	return nil
}

func (s *SNI) SecondaryActivate(x, y int32) *dbus.Error { return nil }

func (s *SNI) Scroll(delta int32, orientation string) *dbus.Error { return nil }

func (s *SNI) ProvideXdgActivationToken(token string) *dbus.Error {
	s.mu.Lock()
	s.token = token
	s.mu.Unlock()
	return nil
}

const sniIntrospect = `<interface name="org.kde.StatusNotifierItem">
  <property name="Category" type="s" access="read"/>
  <property name="Id" type="s" access="read"/>
  <property name="Title" type="s" access="read"/>
  <property name="Status" type="s" access="read"/>
  <property name="WindowId" type="i" access="read"/>
  <property name="IconThemePath" type="s" access="read"/>
  <property name="Menu" type="o" access="read"/>
  <property name="ItemIsMenu" type="b" access="read"/>
  <property name="IconName" type="s" access="read"/>
  <property name="IconPixmap" type="a(iiay)" access="read"/>
  <property name="OverlayIconName" type="s" access="read"/>
  <property name="OverlayIconPixmap" type="a(iiay)" access="read"/>
  <property name="AttentionIconName" type="s" access="read"/>
  <property name="AttentionIconPixmap" type="a(iiay)" access="read"/>
  <property name="AttentionMovieName" type="s" access="read"/>
  <property name="ToolTip" type="(sa(iiay)ss)" access="read"/>
  <method name="ProvideXdgActivationToken"><arg name="token" type="s" direction="in"/></method>
  <method name="ContextMenu"><arg name="x" type="i" direction="in"/><arg name="y" type="i" direction="in"/></method>
  <method name="Activate"><arg name="x" type="i" direction="in"/><arg name="y" type="i" direction="in"/></method>
  <method name="SecondaryActivate"><arg name="x" type="i" direction="in"/><arg name="y" type="i" direction="in"/></method>
  <method name="Scroll"><arg name="delta" type="i" direction="in"/><arg name="orientation" type="s" direction="in"/></method>
  <signal name="NewTitle"/>
  <signal name="NewIcon"/>
  <signal name="NewAttentionIcon"/>
  <signal name="NewOverlayIcon"/>
  <signal name="NewToolTip"/>
  <signal name="NewStatus"><arg name="status" type="s"/></signal>
</interface>`

func mustIface(x string) introspect.Interface {
	var i introspect.Interface
	if err := xml.Unmarshal([]byte(x), &i); err != nil {
		panic(err)
	}
	return i
}

// AppName is QCoreApplication::applicationName() (gui.py sets it).
const AppName = "Arctis Sound Manager"

// exportSNI exports the item with icon and tooltip, and takes its name.
func exportSNI(conn *dbus.Conn, icon Pixmap, tip string) (*SNI, error) {
	instanceCount++
	s := &SNI{conn: conn, Service: fmt.Sprintf("org.kde.StatusNotifierItem-%d-%d", os.Getpid(), instanceCount)}
	if err := conn.ExportMethodTable(map[string]any{
		"ContextMenu":               s.ContextMenu,
		"Activate":                  s.Activate,
		"SecondaryActivate":         s.SecondaryActivate,
		"Scroll":                    s.Scroll,
		"ProvideXdgActivationToken": s.ProvideXdgActivationToken,
	}, sniPath, sniIface); err != nil {
		return nil, err
	}
	none := []Pixmap{}
	props, err := prop.Export(conn, sniPath, prop.Map{sniIface: {
		"Category":            {Value: "ApplicationStatus", Emit: prop.EmitFalse},
		"Id":                  {Value: AppName, Emit: prop.EmitFalse},
		"Title":               {Value: AppName, Emit: prop.EmitFalse},
		"Status":              {Value: "Active", Emit: prop.EmitFalse},
		"WindowId":            {Value: int32(0), Emit: prop.EmitFalse},
		"IconThemePath":       {Value: "", Emit: prop.EmitFalse},
		"Menu":                {Value: MenuPath, Emit: prop.EmitFalse},
		"ItemIsMenu":          {Value: false, Emit: prop.EmitFalse},
		"IconName":            {Value: "", Emit: prop.EmitFalse},
		"IconPixmap":          {Value: []Pixmap{icon}, Emit: prop.EmitFalse},
		"OverlayIconName":     {Value: "", Emit: prop.EmitFalse},
		"OverlayIconPixmap":   {Value: none, Emit: prop.EmitFalse},
		"AttentionIconName":   {Value: "", Emit: prop.EmitFalse},
		"AttentionIconPixmap": {Value: none, Emit: prop.EmitFalse},
		"AttentionMovieName":  {Value: "", Emit: prop.EmitFalse},
		"ToolTip":             {Value: toolTip{Icon: none, Title: tip}, Emit: prop.EmitFalse},
	}})
	if err != nil {
		return nil, err
	}
	s.props = props
	if err := conn.Export(introspect.NewIntrospectable(&introspect.Node{
		Name:       string(sniPath),
		Interfaces: []introspect.Interface{introspect.IntrospectData, prop.IntrospectData, mustIface(sniIntrospect)},
	}), sniPath, "org.freedesktop.DBus.Introspectable"); err != nil {
		return nil, err
	}
	reply, err := conn.RequestName(s.Service, dbus.NameFlagDoNotQueue)
	if err != nil {
		return nil, err
	}
	if reply != dbus.RequestNameReplyPrimaryOwner {
		return nil, fmt.Errorf("name %s already taken", s.Service)
	}
	return s, nil
}

// Register is RegisterStatusNotifierItem with the watcher (false when no
// watcher runs: no tray host on this desktop yet).
func (s *SNI) Register() error {
	return s.conn.Object(watcherName, watcherPath).Call(watcherName+".RegisterStatusNotifierItem", 0, s.Service).Err
}

// SetIcon is QSystemTrayIcon::setIcon.
func (s *SNI) SetIcon(p Pixmap) {
	s.props.SetMust(sniIface, "IconPixmap", []Pixmap{p})
	_ = s.conn.Emit(sniPath, sniIface+".NewIcon")
}

// SetToolTip is QSystemTrayIcon::setToolTip.
func (s *SNI) SetToolTip(text string) {
	cur, _ := s.props.Get(sniIface, "ToolTip")
	if t, ok := cur.Value().(toolTip); ok && t.Title == text {
		return
	}
	s.props.SetMust(sniIface, "ToolTip", toolTip{Icon: []Pixmap{}, Title: text})
	_ = s.conn.Emit(sniPath, sniIface+".NewToolTip")
}

// ToolTip is the current tooltip text.
func (s *SNI) ToolTip() string {
	cur, err := s.props.Get(sniIface, "ToolTip")
	if err != nil {
		return ""
	}
	t, _ := cur.Value().(toolTip)
	return t.Title
}
