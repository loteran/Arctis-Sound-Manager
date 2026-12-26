package autostart

import (
	"os"
	"path/filepath"
)

// declinedFile exists while "start at login" was switched off by the user.
// The GUI enables the daemon's unit when it starts; this is what stops it
// from switching autostart back on behind the user's back.
func (e *Env) declinedFile() string {
	return filepath.Join(e.Home, ".config", "arctis_manager", "autostart_off")
}

// Declined is whether the user switched "start at login" off.
func (e *Env) Declined() bool { return exists(e.declinedFile()) }

// Choose is Set for the user's own switch: the choice is remembered, and off
// covers the packaged tray unit as well (Set only knows the user's copy).
func (e *Env) Choose(enabled bool) {
	if enabled {
		_ = os.Remove(e.declinedFile())
		e.Set(true)
		return
	}
	_ = os.MkdirAll(filepath.Dir(e.declinedFile()), 0o755)
	if err := os.WriteFile(e.declinedFile(), nil, 0o644); err != nil {
		e.Log.Warn("autostart: could not remember the choice: " + err.Error())
	}
	e.Set(false)
	if (systemdBackend{e}).IsAvailable() && e.SC.IsEnabled("arctis-gui") {
		e.SC.Disable("arctis-gui")
	}
}
