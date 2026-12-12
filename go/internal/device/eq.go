package device

import (
	"encoding/json"
	"fmt"
	"log/slog"
	"math"
	"os"
	"path/filepath"
	"strings"
	"time"

	"github.com/loteran/arctis-sound-manager/go/internal/hweq"
	"github.com/loteran/arctis-sound-manager/go/internal/pyfmt"
)

const (
	eqBandCount = 10
	eqBandZero  = 20
)

func configDir() string {
	home, _ := os.UserHomeDir()
	return filepath.Join(home, ".config", "arctis_manager")
}

// EqBandsFile is ~/.config/arctis_manager/eq_bands.json.
func EqBandsFile() string { return filepath.Join(configDir(), "eq_bands.json") }

// EqModeIsSonar is _read_eq_mode_is_sonar: safe mode forces custom.
func EqModeIsSonar() bool {
	if _, err := os.Stat(filepath.Join(configDir(), "filter_chain_safe_mode.json")); err == nil {
		return false
	}
	b, err := os.ReadFile(filepath.Join(configDir(), ".eq_mode"))
	return err == nil && string(trimSpace(b)) == "sonar"
}

func trimSpace(b []byte) []byte {
	for len(b) > 0 && (b[0] == ' ' || b[0] == '\n' || b[0] == '\t' || b[0] == '\r') {
		b = b[1:]
	}
	for len(b) > 0 && (b[len(b)-1] == ' ' || b[len(b)-1] == '\n' || b[len(b)-1] == '\t' || b[len(b)-1] == '\r') {
		b = b[:len(b)-1]
	}
	return b
}

// SanitiseEqBands is sanitise_eq_bands: ten in-domain integers, or false.
func (e *Engine) SanitiseEqBands(bands []any) ([]int, bool) {
	if len(bands) != eqBandCount {
		e.log.Warn("custom EQ: expected 10 bands — not sending", "bands", bands)
		return nil, false
	}
	r := e.Profile.HardwareEqRangeDB()
	lo, hi := eqBandZero-2*r, eqBandZero+2*r
	out := make([]int, 0, eqBandCount)
	clamped := false
	for _, b := range bands {
		var f float64
		switch x := b.(type) {
		case float64:
			f = x
		case int:
			f = float64(x)
		case json.Number:
			v, err := x.Float64()
			if err != nil {
				return nil, false
			}
			f = v
		default:
			e.log.Warn("custom EQ: band value is not a number — not sending", "value", b)
			return nil, false
		}
		v := int(math.RoundToEven(f))
		if v < lo || v > hi {
			clamped = true
			v = max(lo, min(hi, v))
		}
		out = append(out, v)
	}
	if clamped {
		e.log.Warn(fmt.Sprintf("custom EQ: band values outside %d-%d were clamped before reaching the headset", lo, hi), "got", bands)
	}
	return out, true
}

func intsAny(v []int) []any {
	out := make([]any, len(v))
	for i, x := range v {
		out[i] = x
	}
	return out
}

func (e *Engine) eqInt(key string, def int) int {
	if v, ok := e.Profile.HardwareEq[key]; ok && v != nil {
		if n, ok := intOf(v); ok {
			return n
		}
	}
	return def
}

func (e *Engine) eqBytes(key string) []int {
	l, ok := e.Profile.HardwareEq[key].([]any)
	if !ok {
		return nil
	}
	var out []int
	for _, x := range l {
		n, _ := intOf(x)
		out = append(out, n)
	}
	return out
}

// eqOptions is hardware_eq_options: *_command, frame_delay_ms, report_id,
// bands_carry_connection, gain_encoding.
func (e *Engine) eqOptions() hweq.Options {
	o := hweq.Options{}
	for k, v := range e.Profile.HardwareEq {
		if v == nil {
			continue
		}
		if len(k) > 8 && k[len(k)-8:] == "_command" || k == "frame_delay_ms" || k == "report_id" {
			n, _ := intOf(v)
			o[k] = n
		}
	}
	if v, ok := e.Profile.HardwareEq["bands_carry_connection"]; ok {
		b, _ := v.(bool)
		o["bands_carry_connection"] = b
	}
	if v, ok := e.Profile.HardwareEq["gain_encoding"]; ok {
		o["gain_encoding"] = fmt.Sprint(v)
	}
	return o
}

// sendFeature is send_feature_report: frame padded/truncated to size.
func (e *Engine) sendFeature(frame []byte, size int) error {
	data := make([]byte, size)
	copy(data, frame)
	e.mu.Lock()
	defer e.mu.Unlock()
	if e.dev == nil {
		return errGone()
	}
	if gap := time.Duration(e.Profile.TimeBetweenCommandsMs) * time.Millisecond; gap > 0 {
		if wait := gap - time.Since(e.lastSend); wait > 0 {
			time.Sleep(wait)
		}
	}
	err := e.dev.SetFeature(data)
	e.lastSend = time.Now()
	return err
}

func bytesToInts(b []byte) []int {
	out := make([]int, len(b))
	for i, x := range b {
		out[i] = int(x)
	}
	return out
}

// SendEq is send_eq_command. False when the headset has no EQ to drive.
func (e *Engine) SendEq(raw []int) bool {
	bands, ok := e.SanitiseEqBands(intsAny(raw))
	if !ok {
		return false
	}
	if format, _ := e.Profile.HardwareEq["format"].(string); format != "" {
		enc := hweq.Encoders[format]
		if enc == nil {
			e.log.Error("Unknown hardware EQ format", "format", format, "device", e.Profile.Name)
			return false
		}
		opts := e.eqOptions()
		delay := time.Duration(0)
		if v, ok := opts["frame_delay_ms"]; ok {
			delay = time.Duration(v.(int)) * time.Millisecond
			delete(opts, "frame_delay_ms")
		}
		layoutName := "graphic"
		if v, ok := e.Profile.HardwareEq["band_layout"]; ok {
			layoutName = fmt.Sprint(v)
		}
		layout := hweq.BandLayouts[layoutName]
		if layout == nil {
			e.log.Error("Unknown hardware EQ band layout", "layout", layoutName, "device", e.Profile.Name)
			return false
		}
		gains := make([]float64, len(bands))
		for i, b := range bands {
			gains[i] = float64(b-20) / 2
		}
		frames, err := enc(layout(gains), opts)
		if err != nil {
			e.log.Error("hardware EQ encoding failed", "err", err)
			return false
		}
		size := e.eqInt("feature_report_size", 0)
		for i, f := range frames {
			if i > 0 && delay > 0 {
				time.Sleep(delay)
			}
			if size > 0 {
				err = e.sendFeature(f, size)
			} else {
				err = e.send(bytesToInts(f))
			}
			if err != nil {
				e.log.Warn("Error sending EQ frame", "err", err)
			}
		}
		e.selectCustomPreset()
		return true
	}
	cmd := e.eqBytes("command")
	if len(cmd) == 0 {
		e.log.Info(e.Profile.Name + " has no on-device equaliser ASM can drive — custom EQ not sent.")
		return false
	}
	shift := e.eqInt("zero_at", 20) - 20
	frame := append([]int{}, cmd...)
	for _, b := range bands {
		frame = append(frame, b+shift)
	}
	if err := e.send(frame); err != nil {
		e.log.Warn("Error sending command", "err", err)
	}
	e.selectCustomPreset()
	return true
}

func (e *Engine) selectCustomPreset() {
	sel := e.eqBytes("preset_select")
	if len(sel) == 0 || EqModeIsSonar() {
		return
	}
	e.send(append(sel, e.eqInt("custom_preset_id", 0x04)))
}

func (e *Engine) flattenEq() bool {
	if !e.Profile.HasHardwareEq() {
		return false
	}
	if sel := e.eqBytes("preset_select"); len(sel) > 0 {
		e.send(append(sel, e.eqInt("flat_preset_id", 0x00)))
		return true
	}
	return e.SendEq([]int{20, 20, 20, 20, 20, 20, 20, 20, 20, 20})
}

func (e *Engine) applyStoredEq() bool {
	b, err := os.ReadFile(EqBandsFile())
	if err != nil {
		return false
	}
	var bands []any
	if err := json.Unmarshal(b, &bands); err != nil || len(bands) != 10 {
		if err != nil {
			e.log.Warn("Failed to apply stored EQ", "err", err)
		}
		return false
	}
	vals := make([]int, 10)
	for i, x := range bands {
		f, ok := x.(float64)
		if !ok {
			e.log.Warn("Failed to apply stored EQ: not a number", "value", x)
			return false
		}
		vals[i] = int(f)
	}
	if e.SendEq(vals) {
		e.log.Info("Custom EQ applied from eq_bands.json")
		return true
	}
	return false
}

// ResetEqMode makes the next ReconcileEq write again (init, replay).
func (e *Engine) ResetEqMode() {
	e.eqMu.Lock()
	e.appliedEqMode = ""
	e.eqMu.Unlock()
}

// ReconcileEq is reconcile_hardware_eq_mode: the on-device EQ follows the
// EQ mode (flat under Sonar, the stored curve otherwise). Writes only on a
// change.
func (e *Engine) ReconcileEq() bool {
	if !e.Profile.HasHardwareEq() {
		return false
	}
	mode := "custom"
	if EqModeIsSonar() {
		mode = "sonar"
	}
	e.eqMu.Lock()
	if mode == e.appliedEqMode {
		e.eqMu.Unlock()
		return false
	}
	e.eqMu.Unlock()
	var applied bool
	if mode == "sonar" {
		applied = e.flattenEq()
	} else {
		applied = e.applyStoredEq()
	}
	e.eqMu.Lock()
	e.appliedEqMode = mode
	e.eqMu.Unlock()
	if applied {
		e.log.Info("On-device EQ set for " + mode + " mode")
	}
	return applied
}

// sendTenBand is _send_ten_band_preset: an onboard mic / Bluetooth preset,
// written as the whole ten-band frame (there is no select command).
func (e *Engine) sendTenBand(name string, spec any, value int) error {
	get := func(k string, def int) int {
		if m, ok := spec.(interface{ Get(string) (any, bool) }); ok {
			if v, ok := m.Get(k); ok {
				if n, ok := intOf(v); ok {
					return n
				}
			}
		}
		return def
	}
	presets := ""
	if m, ok := spec.(interface{ Get(string) (any, bool) }); ok {
		if v, ok := m.Get("presets"); ok {
			presets = fmt.Sprint(v)
		}
	}
	for _, p := range hweq.OnboardPresets[presets] {
		if p.Slot == value {
			frame := hweq.EncodeTenBand(get("command", 0), p, get("report_id", 0x01))
			e.log.Info(fmt.Sprintf("send_feature_report: %s=%d (%s)", name, value, p.Name))
			return e.sendFeature(frame, get("size", 1036))
		}
	}
	e.log.Warn(fmt.Sprintf("%s: no onboard preset in slot %d", name, value))
	return nil
}

// pyFloat marshals like Python's json (1.0, not 1).
type pyFloat float64

func (f pyFloat) MarshalJSON() ([]byte, error) {
	b, err := json.Marshal(float64(f))
	if err == nil && !strings.ContainsAny(string(b), ".eE") {
		b = append(b, '.', '0')
	}
	return b, err
}

// WithLog sets the logger of a bare Engine (validation without a device).
func (e *Engine) WithLog(l *slog.Logger) *Engine { e.log = l; return e }

// UpdateEqBandFile is _update_eq_band_file: the on-device EQ wheel moved a band.
func (e *Engine) UpdateEqBandFile(index, raw int) {
	path := EqBandsFile()
	var bands []any
	if b, err := os.ReadFile(path); err == nil {
		d := json.NewDecoder(strings.NewReader(string(b)))
		d.UseNumber()
		if err := d.Decode(&bands); err != nil {
			e.log.Warn(fmt.Sprintf("Failed to update EQ band file: %v", err))
			return
		}
	} else if os.IsNotExist(err) {
		for i := 0; i < 10; i++ {
			bands = append(bands, 20)
		}
	} else {
		e.log.Warn(fmt.Sprintf("Failed to update EQ band file: %v", err))
		return
	}
	if index < 0 || index > 9 {
		return
	}
	if index >= len(bands) {
		e.log.Warn("Failed to update EQ band file: list assignment index out of range")
		return
	}
	bands[index] = raw
	if err := os.WriteFile(path, []byte(pyfmt.Dumps(bands)), 0o644); err != nil {
		e.log.Warn(fmt.Sprintf("Failed to update EQ band file: %v", err))
		return
	}
	e.log.Info(fmt.Sprintf("EQ band %d updated to raw=%d (%+.1f dB)", index, raw, float64(raw-20)*0.5))
}
