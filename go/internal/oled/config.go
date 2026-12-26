package oled

import (
	"fmt"
	"os"

	"gopkg.in/yaml.v3"
)

// Config is config.OledConfig: the profile's `device.oled` block, with the
// Nova Pro Wireless defaults for missing keys.
type Config struct {
	Interface         int
	ReportID          int
	WValue            int
	Width, Height     int
	FrameReportSize   int
	ControlReportSize int
	MinBrightness     int
	YOffset           int
	ReloadOnExit      bool
	Transpose         bool
	Protocol          string // "nova" or "siberia_840"
	Packing           string
	Verified          bool
	Keepalive         bool
}

// DefaultConfig is OledConfig() — also what a device without an `oled:`
// block is driven with, should a manager be built for it.
func DefaultConfig() Config {
	return Config{Interface: 4, ReportID: 0x06, WValue: 0x0300, Width: 128, Height: 64,
		FrameReportSize: 1024, ControlReportSize: 64, Protocol: "nova", Packing: "column_msb",
		Verified: true, Keepalive: true}
}

// LoadConfig reads the `oled:` block of a device profile (profile.Profile.File).
// It returns nil, nil for a profile without one (a screenless device).
func LoadConfig(profilePath string) (*Config, error) {
	raw, err := os.ReadFile(profilePath)
	if err != nil {
		return nil, err
	}
	return ParseConfig(raw)
}

// ParseConfig is LoadConfig on the profile's YAML text.
func ParseConfig(raw []byte) (*Config, error) {
	var doc struct {
		Device map[string]any `yaml:"device"`
	}
	if err := yaml.Unmarshal(raw, &doc); err != nil {
		return nil, err
	}
	o, ok := doc.Device["oled"]
	if !ok || o == nil {
		return nil, nil
	}
	m, ok := o.(map[string]any)
	if !ok {
		return nil, fmt.Errorf("oled: not a mapping")
	}
	c := DefaultConfig()
	var errs []error
	intKey := func(k string, dst *int) {
		if v, ok := m[k]; ok {
			switch x := v.(type) {
			case int:
				*dst = x
			case bool: // Python: int(True) == 1
				*dst = map[bool]int{false: 0, true: 1}[x]
			default:
				errs = append(errs, fmt.Errorf("oled.%s: not an integer: %v", k, v))
			}
		}
	}
	boolKey := func(k string, dst *bool) {
		if v, ok := m[k]; ok {
			*dst = truthy(v)
		}
	}
	strKey := func(k string, dst *string) {
		if v, ok := m[k]; ok {
			s, ok := v.(string)
			if !ok {
				errs = append(errs, fmt.Errorf("oled.%s: not a string: %v", k, v))
				return
			}
			*dst = s
		}
	}
	intKey("interface", &c.Interface)
	intKey("report_id", &c.ReportID)
	intKey("wvalue", &c.WValue)
	intKey("width", &c.Width)
	intKey("height", &c.Height)
	intKey("frame_report_size", &c.FrameReportSize)
	intKey("control_report_size", &c.ControlReportSize)
	intKey("min_brightness", &c.MinBrightness)
	intKey("y_offset", &c.YOffset)
	boolKey("reload_on_exit", &c.ReloadOnExit)
	boolKey("transpose", &c.Transpose)
	strKey("protocol", &c.Protocol)
	strKey("packing", &c.Packing)
	boolKey("verified", &c.Verified)
	boolKey("keepalive", &c.Keepalive)
	if len(errs) > 0 {
		return nil, errs[0]
	}
	return &c, nil
}

// NewProtocol is OledManager.__init__'s protocol choice. cfg nil = no
// `oled:` block: OledProtocol with only report id and size.
func NewProtocol(cfg *Config) (Protocol, error) {
	if cfg == nil {
		d := DefaultConfig()
		p := NewNovaProtocol()
		p.ReportID, p.Width, p.Height = d.ReportID, d.Width, d.Height
		return p, nil
	}
	base := NovaProtocol{ReportID: cfg.ReportID, Width: cfg.Width, Height: cfg.Height,
		FrameReportSize: cfg.FrameReportSize, ControlReportSize: cfg.ControlReportSize,
		MinBrightness: cfg.MinBrightness}
	if cfg.Protocol == "siberia_840" {
		return NewSiberiaProtocol(base, cfg.Packing)
	}
	base.Transpose, base.YOffset = cfg.Transpose, cfg.YOffset
	return &base, nil
}

// truthy is Python's bool(v) for a YAML / settings value.
func truthy(v any) bool {
	switch x := v.(type) {
	case nil:
		return false
	case bool:
		return x
	case int:
		return x != 0
	case int64:
		return x != 0
	case float64:
		return x != 0
	case string:
		return x != ""
	case []any:
		return len(x) > 0
	case map[string]any:
		return len(x) > 0
	}
	return true
}
