// Package assets finds the data shipped with ASM (device profiles, HRIR
// WAVs, language files, GUI images): $ENV override, the repository next to
// the binary, the installed Python package, then /usr/share.
package assets

import (
	"os"
	"path/filepath"
)

// Dir returns the data directory name, honouring the env override.
func Dir(env, name string) string {
	if env != "" {
		if d := os.Getenv(env); d != "" {
			return d
		}
	}
	exe, _ := os.Executable()
	cand := filepath.Join(filepath.Dir(exe), "..", "..", "src", "arctis_sound_manager", name)
	if st, err := os.Stat(cand); err == nil && st.IsDir() {
		return cand
	}
	matches, _ := filepath.Glob("/usr/lib/python3*/site-packages/arctis_sound_manager/" + name)
	if len(matches) > 0 {
		return matches[len(matches)-1]
	}
	return filepath.Join("/usr/share/arctis-sound-manager", name)
}

// Devices is the bundled device profile folder.
func Devices() string { return Dir("ASM_DEVICES_DIR", "devices") }

// ConfigDir is ~/.config/arctis_manager.
func ConfigDir() string {
	home, _ := os.UserHomeDir()
	return filepath.Join(home, ".config", "arctis_manager")
}
