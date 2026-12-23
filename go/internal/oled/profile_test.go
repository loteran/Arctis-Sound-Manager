package oled

import (
	"testing"

	"github.com/loteran/arctis-sound-manager/go/internal/profile"
)

// Which bundled profiles get the display manager (and the DAC page).
func TestForProfile(t *testing.T) {
	profiles, errs := profile.LoadAll([]string{"../../../src/arctis_sound_manager/devices"})
	if len(errs) > 0 || len(profiles) == 0 {
		t.Fatalf("profiles: %d, %v", len(profiles), errs)
	}
	screens := 0
	for _, p := range profiles {
		cfg, err := ForProfile(p)
		if err != nil {
			t.Errorf("%s: %v", p.File, err)
		}
		if cfg == nil {
			continue
		}
		screens++
		if cfg.Interface != p.CommandInterface {
			t.Errorf("%s: screen on interface %d, commands on %d: that node is never opened",
				p.File, cfg.Interface, p.CommandInterface)
		}
		if _, err := NewProtocol(cfg); err != nil {
			t.Errorf("%s: %v", p.File, err)
		}
	}
	if screens != 6 {
		t.Errorf("%d profiles with a screen, want 6", screens)
	}
}
