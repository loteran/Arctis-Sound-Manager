package autostart

import (
	"fmt"
	"os"
	"path/filepath"
	"strings"
)

// PackagedUnitDir is _PACKAGED_UNIT_DIR.
var PackagedUnitDir = "/usr/lib/systemd/user"

// findLegacyWant is _find_legacy_want: the leftover .wants link for the old
// tray unit, broken links included.
func (e *Env) findLegacyWant() string {
	ents, err := os.ReadDir(e.userUnits())
	if err != nil {
		return ""
	}
	for _, d := range ents {
		dir := filepath.Join(e.userUnits(), d.Name())
		if !strings.HasSuffix(d.Name(), ".target.wants") {
			continue
		}
		if st, err := os.Stat(dir); err != nil || !st.IsDir() {
			continue
		}
		inner, err := os.ReadDir(dir)
		if err != nil {
			continue
		}
		for _, f := range inner {
			if f.Name() == legacyGUIService {
				return filepath.Join(dir, f.Name())
			}
		}
	}
	return ""
}

func isSymlink(p string) bool {
	st, err := os.Lstat(p)
	return err == nil && st.Mode()&os.ModeSymlink != 0
}

// MigrateLegacyGUIAutostart is migrate_legacy_gui_autostart (#191): carry
// an enabled arctis-gui.service across to app-ArctisManager.service.
func (e *Env) MigrateLegacyGUIAutostart() (changed bool) {
	legacyEnabled := e.SC.IsEnabled(legacyGUIService)
	legacyFile := filepath.Join(e.userUnits(), legacyGUIService)
	want := e.findLegacyWant()
	if !legacyEnabled && want == "" {
		return false
	}
	e.Log.Info(fmt.Sprintf("autostart: found the pre-1.3.0 tray unit still enabled — moving it to %s (#191)", guiService))
	packaged := filepath.Join(PackagedUnitDir, guiService)
	userUnit := filepath.Join(e.userUnits(), guiService)
	fail := func(err error) bool {
		e.Log.Warn(fmt.Sprintf("autostart: could not migrate the tray unit: %v", err))
		return changed
	}
	if !exists(packaged) && !exists(userUnit) {
		if gui := e.Which("asm-gui"); gui != "" {
			if err := os.MkdirAll(filepath.Dir(userUnit), 0o755); err != nil {
				return fail(err)
			}
			if err := os.WriteFile(userUnit, []byte(strings.ReplaceAll(GUIServiceTemplate, "{asm_gui}", gui)), 0o644); err != nil {
				return fail(err)
			}
			e.SC.DaemonReload()
		}
	}
	if exists(packaged) || exists(userUnit) {
		e.SC.Enable("arctis-gui", false)
		changed = true
	} else {
		e.Log.Warn(fmt.Sprintf("autostart: neither %s nor a user copy exists — cannot restore "+
			"the tray autostart; asm-gui was not found on PATH", guiService))
	}
	if changed {
		e.SC.Disable(legacyGUIService)
		if exists(legacyFile) {
			if err := os.Remove(legacyFile); err != nil {
				return fail(err)
			}
		}
		if want != "" && isSymlink(want) {
			os.Remove(want)
		}
		e.SC.DaemonReload()
		e.Log.Info("autostart: tray autostart restored as " + guiService)
	}
	return changed
}
