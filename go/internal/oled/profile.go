package oled

import (
	"sync"

	"github.com/loteran/arctis-sound-manager/go/internal/profile"
)

type loadedConfig struct {
	cfg *Config
	err error
}

var profileConfigs sync.Map // *profile.Profile -> loadedConfig

// ForProfile is the screen ASM may draw on: nil for a headset without one,
// or whose pixel layout is not confirmed (has_oled in core.py, has_dac in
// dbus_service.py). Read once per loaded profile.
func ForProfile(p *profile.Profile) (*Config, error) {
	if p == nil || p.Status == nil {
		return nil, nil
	}
	if _, ok := p.Status.Representation["gamedac"]; !ok {
		return nil, nil
	}
	v, ok := profileConfigs.Load(p)
	if !ok {
		cfg, err := LoadConfig(p.File)
		if cfg != nil && !cfg.Verified {
			cfg = nil
		}
		v, _ = profileConfigs.LoadOrStore(p, loadedConfig{cfg, err})
	}
	l := v.(loadedConfig)
	return l.cfg, l.err
}
