package server

import (
	"encoding/json"
	"fmt"
	"sync"
	"time"

	"github.com/godbus/dbus/v5"
)

// Daemon D-Bus coordinates (constants.py).
const (
	BusName  = "name.giacomofurlan.ArctisManager.Next"
	basePath = "/name/giacomofurlan/ArctisManager/Next"
)

var (
	busMu sync.Mutex
	bus   *dbus.Conn
)

func session() (*dbus.Conn, error) {
	busMu.Lock()
	defer busMu.Unlock()
	if bus != nil && bus.Connected() {
		return bus, nil
	}
	c, err := dbus.ConnectSessionBus()
	if err != nil {
		return nil, err
	}
	bus = c
	return c, nil
}

// CallDaemon calls iface ("Settings", "Status", "Config") member with args
// and returns the first reply value (all ASM methods return one value).
func CallDaemon(iface, member string, timeout time.Duration, args ...any) (any, error) {
	c, err := session()
	if err != nil {
		return nil, err
	}
	obj := c.Object(BusName, dbus.ObjectPath(basePath+"/"+iface))
	ch := make(chan *dbus.Call, 1)
	call := obj.Go(BusName+"."+iface+"."+member, 0, ch, args...)
	select {
	case <-call.Done:
	case <-time.After(timeout):
		return nil, fmt.Errorf("%s.%s timed out after %s", iface, member, timeout)
	}
	if call.Err != nil {
		return nil, call.Err
	}
	if len(call.Body) == 0 {
		return nil, nil
	}
	return call.Body[0], nil
}

// CallDaemonJSON is CallDaemon for the methods returning a JSON string.
func CallDaemonJSON(iface, member string, timeout time.Duration, args ...any) (any, error) {
	v, err := CallDaemon(iface, member, timeout, args...)
	if err != nil {
		return nil, err
	}
	s, ok := v.(string)
	if !ok {
		return v, nil
	}
	var out any
	if err := json.Unmarshal([]byte(s), &out); err != nil {
		return nil, fmt.Errorf("%s.%s: bad JSON reply: %w", iface, member, err)
	}
	return out, nil
}

type dbusArgs struct {
	Iface   string  `json:"iface"`
	Method  string  `json:"method"`
	Args    []any   `json:"args"`
	JSON    bool    `json:"json"`
	Timeout float64 `json:"timeout"`
}

func init() {
	// dbus: {iface, method, args, json, timeout} → the daemon's reply.
	Handle("dbus", func(s *Server, raw json.RawMessage) (any, error) {
		var a dbusArgs
		if err := json.Unmarshal(raw, &a); err != nil {
			return nil, err
		}
		switch a.Iface {
		case "Settings", "Status", "Config":
		default:
			return nil, fmt.Errorf("unknown interface %q", a.Iface)
		}
		to := 5 * time.Second
		if a.Timeout > 0 {
			to = time.Duration(a.Timeout * float64(time.Second))
		}
		args := make([]any, len(a.Args))
		for i, v := range a.Args {
			// JSON numbers arrive as float64; D-Bus signatures of ASM take
			// strings, bools and int arrays only.
			if f, ok := v.(float64); ok && f == float64(int32(f)) {
				args[i] = int32(f)
			} else if l, ok := v.([]any); ok {
				ints := make([]int32, len(l))
				for j, x := range l {
					f, _ := x.(float64)
					ints[j] = int32(f)
				}
				args[i] = ints
			} else {
				args[i] = v
			}
		}
		if a.JSON {
			return CallDaemonJSON(a.Iface, a.Method, to, args...)
		}
		return CallDaemon(a.Iface, a.Method, to, args...)
	})
}

// WatchDaemon forwards StatusChanged / HealthChanged to the pages as
// "status" / "health" events, and "daemon" {up} when the name owner changes.
func (s *Server) WatchDaemon() {
	c, err := dbus.ConnectSessionBus()
	if err != nil {
		s.Log.Warn("cannot watch the daemon", "err", err)
		return
	}
	for _, m := range []string{"StatusChanged", "HealthChanged"} {
		_ = c.AddMatchSignal(dbus.WithMatchInterface(BusName+".Status"), dbus.WithMatchMember(m))
	}
	_ = c.AddMatchSignal(dbus.WithMatchInterface("org.freedesktop.DBus"), dbus.WithMatchMember("NameOwnerChanged"),
		dbus.WithMatchArg(0, BusName))
	ch := make(chan *dbus.Signal, 32)
	c.Signal(ch)
	go func() {
		for sig := range ch {
			switch sig.Name {
			case BusName + ".Status.StatusChanged", BusName + ".Status.HealthChanged":
				if len(sig.Body) != 1 {
					continue
				}
				str, _ := sig.Body[0].(string)
				var v any
				if json.Unmarshal([]byte(str), &v) != nil {
					continue
				}
				name := "status"
				if sig.Name == BusName+".Status.HealthChanged" {
					name = "health"
				}
				s.Publish(name, v)
			case "org.freedesktop.DBus.NameOwnerChanged":
				if len(sig.Body) == 3 {
					newOwner, _ := sig.Body[2].(string)
					s.Publish("daemon", map[string]bool{"up": newOwner != ""})
				}
			}
		}
	}()
}
