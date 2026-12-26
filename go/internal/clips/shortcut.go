package clips

// clip_shortcut.py — the save-clip shortcut through the GlobalShortcuts portal.

import (
	"fmt"
	"log/slog"
	"os"
	"sync"

	"github.com/godbus/dbus/v5"
)

const (
	shortcutsIf     = "org.freedesktop.portal.GlobalShortcuts"
	ShortcutID      = "save-clip"
	DefaultTrigger  = "ALT+f"
	shortcutDescrip = "Save the last seconds as a clip"
)

// ClipShortcut binds one global shortcut and calls OnActivate when it fires.
type ClipShortcut struct {
	OnActivate func()
	// OnChanged runs when the compositor reports a new binding.
	OnChanged   func()
	trigger     string
	description string

	mu        sync.Mutex
	bus       *portalBus
	session   dbus.ObjectPath
	available bool
	shortcuts map[string]string
	token     int
	subs      []int
}

// NewClipShortcut is ClipShortcut(on_activate).
func NewClipShortcut(onActivate func()) *ClipShortcut {
	s := &ClipShortcut{OnActivate: onActivate, trigger: DefaultTrigger, description: shortcutDescrip, shortcuts: map[string]string{}}
	b, err := getBus()
	if err != nil {
		slog.Warn("no session bus for global shortcuts", "err", err)
	} else {
		s.bus = b
	}
	return s
}

// Available is whether the binding succeeded.
func (s *ClipShortcut) Available() bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.available
}

func (s *ClipShortcut) call(method string, args ...any) (map[string]dbus.Variant, error) {
	s.token++
	token := fmt.Sprintf("asm_sc_%d_%d", os.Getpid(), s.token)
	opts := args[len(args)-1].(map[string]dbus.Variant)
	opts["handle_token"] = dbus.MakeVariant(token)
	res, err := s.bus.request(shortcutsIf, method, token, 0, args...)
	if pc, ok := err.(*portalCode); ok {
		return nil, fmt.Errorf("%s", pc.msg)
	}
	return res, err
}

type shortcutSpec struct {
	ID    string
	Props map[string]dbus.Variant
}

// Bind creates the session and binds the shortcut.
func (s *ClipShortcut) Bind() bool {
	if s.bus == nil {
		return false
	}
	res, err := s.call("CreateSession", map[string]dbus.Variant{
		"session_handle_token": dbus.MakeVariant(fmt.Sprintf("asm_sc_%d", os.Getpid()))})
	if err == nil {
		var handle string
		if v, ok := res["session_handle"]; ok {
			switch x := v.Value().(type) {
			case string:
				handle = x
			case dbus.ObjectPath:
				handle = string(x)
			}
		}
		s.mu.Lock()
		s.session = dbus.ObjectPath(handle)
		s.mu.Unlock()
		id1, _ := s.bus.subscribe(s.onSignal, dbus.WithMatchInterface(shortcutsIf), dbus.WithMatchMember("Activated"))
		id2, _ := s.bus.subscribe(func(*dbus.Signal) {}, dbus.WithMatchInterface(shortcutsIf), dbus.WithMatchMember("ShortcutsChanged"))
		s.subs = append(s.subs, id1, id2)
		spec := []shortcutSpec{{ShortcutID, map[string]dbus.Variant{
			"description":       dbus.MakeVariant(s.description),
			"preferred_trigger": dbus.MakeVariant(s.trigger)}}}
		res, err = s.call("BindShortcuts", s.session, spec, "", map[string]dbus.Variant{})
	}
	if err != nil {
		slog.Warn("could not bind the clip shortcut", "err", err)
		s.mu.Lock()
		s.available = false
		s.mu.Unlock()
		return false
	}
	if v, ok := res["shortcuts"]; ok {
		s.remember(v.Value())
	}
	s.mu.Lock()
	s.available = true
	s.mu.Unlock()
	t := s.CurrentTrigger()
	if t == "" {
		t = "(pending)"
	}
	slog.Info("clip shortcut bound: " + t)
	return true
}

func (s *ClipShortcut) remember(v any) {
	entries, _ := v.([][]any)
	if entries == nil {
		if l, ok := v.([]any); ok {
			for _, e := range l {
				if ee, ok := e.([]any); ok {
					entries = append(entries, ee)
				}
			}
		}
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	for _, e := range entries {
		if len(e) < 2 {
			continue
		}
		sid, _ := e[0].(string)
		props, _ := e[1].(map[string]dbus.Variant)
		var trig any
		if p, ok := props["trigger_description"]; ok {
			if str, _ := p.Value().(string); str != "" {
				trig = str
			}
		}
		if trig == nil {
			if p, ok := props["trigger"]; ok {
				trig = p.Value()
			}
		}
		if str, ok := trig.(string); ok {
			s.shortcuts[sid] = str
		}
	}
}

func (s *ClipShortcut) onSignal(sig *dbus.Signal) {
	s.mu.Lock()
	session := s.session
	s.mu.Unlock()
	switch sig.Name {
	case shortcutsIf + ".Activated":
		if len(sig.Body) < 2 {
			return
		}
		sess, _ := sig.Body[0].(dbus.ObjectPath)
		id, _ := sig.Body[1].(string)
		if session != "" && sess != session {
			return
		}
		if id != ShortcutID {
			return
		}
		func() {
			defer func() {
				if r := recover(); r != nil {
					slog.Error("clip shortcut handler failed", "err", r)
				}
			}()
			if s.OnActivate != nil {
				s.OnActivate()
			}
		}()
	case shortcutsIf + ".ShortcutsChanged":
		if len(sig.Body) < 2 {
			return
		}
		sess, _ := sig.Body[0].(dbus.ObjectPath)
		if session != "" && sess != session {
			return
		}
		s.remember(sig.Body[1])
		slog.Info("clip shortcut rebound to " + s.CurrentTrigger())
		if s.OnChanged != nil {
			s.OnChanged()
		}
	}
}

// CurrentTrigger is what the compositor bound, "" if it has not said.
func (s *ClipShortcut) CurrentTrigger() string {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.shortcuts[ShortcutID]
}

// Configure opens the desktop's shortcut editor for this session.
func (s *ClipShortcut) Configure() bool {
	s.mu.Lock()
	session := s.session
	s.mu.Unlock()
	if s.bus == nil || session == "" {
		return false
	}
	err := s.bus.conn.Object(portalName, portalPath).Call(shortcutsIf+".ConfigureShortcuts", 0,
		session, "", map[string]dbus.Variant{}).Err
	if err != nil {
		slog.Warn("could not open the shortcut editor", "err", err)
		return false
	}
	return true
}

// Close closes the session.
func (s *ClipShortcut) Close() {
	s.mu.Lock()
	session := s.session
	s.mu.Unlock()
	if s.bus == nil || session == "" {
		return
	}
	_ = s.bus.conn.Object(portalName, session).Call(sessionIf+".Close", 0).Err
	for _, id := range s.subs {
		s.bus.mu.Lock()
		delete(s.bus.subs, id)
		s.bus.mu.Unlock()
	}
	s.subs = nil
	s.mu.Lock()
	s.session = ""
	s.available = false
	s.mu.Unlock()
}
