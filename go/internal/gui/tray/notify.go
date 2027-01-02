package tray

import (
	"github.com/godbus/dbus/v5"
)

// MessageIcon is QSystemTrayIcon::MessageIcon.
type MessageIcon int

const (
	NoIcon MessageIcon = iota
	Information
	Warning
	Critical
)

// ShowMessage is QSystemTrayIcon::showMessage on a D-Bus tray (Qt's
// QDBusTrayIcon): org.freedesktop.Notifications.Notify with the icon type
// as a themed icon name and urgency, timeout in ms.
func ShowMessage(conn *dbus.Conn, title, msg string, icon MessageIcon, msecs int32) {
	if conn == nil {
		return
	}
	name := ""
	switch icon {
	case Information:
		name = "dialog-information"
	case Warning:
		name = "dialog-warning"
	case Critical:
		name = "dialog-error"
	}
	urgency := int(icon) - 1
	if urgency < 0 {
		urgency = 1
	}
	hints := map[string]dbus.Variant{"urgency": dbus.MakeVariant(byte(urgency))}
	obj := conn.Object("org.freedesktop.Notifications", "/org/freedesktop/Notifications")
	obj.Go("org.freedesktop.Notifications.Notify", 0, nil,
		AppName, uint32(0), name, title, msg, []string{"default", ""}, hints, msecs)
}
