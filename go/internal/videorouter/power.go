package videorouter

import (
	"context"
	"errors"
	"strings"
	"sync"
	"time"

	"github.com/godbus/dbus/v5"

	"github.com/loteran/arctis-sound-manager/go/internal/pwconf"
	"github.com/loteran/arctis-sound-manager/go/internal/pyfmt"
)

// Port of power_status.py and the router's D-Bus power query.

// HeadsetPower is power_status.HeadsetPower.
type HeadsetPower string

const (
	PowerOn      HeadsetPower = "on"
	PowerOff     HeadsetPower = "off"
	PowerUnknown HeadsetPower = "unknown"
)

// NormalizePowerValue is normalize_power_value.
func NormalizePowerValue(v any) HeadsetPower {
	s, ok := v.(string)
	if !ok {
		return PowerUnknown
	}
	switch strings.ToLower(pyfmt.Strip(s)) {
	case "off", "offline":
		return PowerOff
	case "on", "online", "cable_charging":
		return PowerOn
	}
	return PowerUnknown
}

// ExtractPowerStatus is extract_power_status over a pwconf-decoded GetStatus
// payload: the first category holding headset_power_status decides.
func ExtractPowerStatus(status any) HeadsetPower {
	obj, ok := status.(*pwconf.Object)
	if !ok {
		return PowerUnknown
	}
	for _, k := range obj.Keys {
		cat, ok := obj.M[k].(*pwconf.Object)
		if !ok {
			continue
		}
		if p, ok := cat.Get("headset_power_status", nil).(*pwconf.Object); ok {
			return NormalizePowerValue(p.Get("value", nil))
		}
	}
	return PowerUnknown
}

// PowerFromStatusJSON is the router's `extract_power_status(json.loads(body)
// or {})`; an error is the json.loads failure (logged by the caller).
func PowerFromStatusJSON(body string) (HeadsetPower, error) {
	v, err := pwconf.JSONLoads(body)
	if err != nil {
		return PowerUnknown, err
	}
	return ExtractPowerStatus(v), nil
}

// D-Bus names (constants.py).
const (
	DBusBusName         = "name.giacomofurlan.ArctisManager.Next"
	DBusStatusInterface = DBusBusName + ".Status"
	DBusStatusPath      = "/name/giacomofurlan/ArctisManager/Next/Status"
	// PowerDBusTimeout is _POWER_DBUS_TIMEOUT.
	PowerDBusTimeout = 2.0
	// PowerCacheTTL is _POWER_CACHE_TTL.
	PowerCacheTTL = 3.0
)

// DBusPower asks the daemon for GetStatus on the session bus. The Python
// opens a connection per query; this keeps one and redials after a failure.
type DBusPower struct {
	mu   sync.Mutex
	conn *dbus.Conn
}

// Fetch is _fetch_headset_power_async under asyncio.wait_for(timeout=2 s).
// An error is what the Python logs at debug level before answering UNKNOWN;
// an error reply from the daemon is UNKNOWN without one.
func (d *DBusPower) Fetch() (HeadsetPower, error) {
	d.mu.Lock()
	defer d.mu.Unlock()
	ctx, cancel := context.WithTimeout(context.Background(), time.Duration(PowerDBusTimeout*float64(time.Second)))
	defer cancel()
	if d.conn == nil || !d.conn.Connected() {
		c, err := dbus.ConnectSessionBus(dbus.WithContext(ctx))
		if err != nil {
			return PowerUnknown, err
		}
		d.conn = c
	}
	call := d.conn.Object(DBusBusName, DBusStatusPath).CallWithContext(ctx, DBusStatusInterface+".GetStatus", 0)
	if call.Err != nil {
		var de dbus.Error
		if errors.As(call.Err, &de) {
			return PowerUnknown, nil // ERROR reply
		}
		_ = d.conn.Close()
		d.conn = nil
		return PowerUnknown, call.Err
	}
	var body string
	if err := call.Store(&body); err != nil {
		return PowerUnknown, err
	}
	return PowerFromStatusJSON(body)
}
