// Package hweq is hardware_eq.py: encoders and decoders for the equaliser
// inside the headset.
package hweq

import (
	"bytes"
	"encoding/binary"
	"fmt"
	"math"
	"strings"
)

const (
	FilterNone      = 0x00
	FilterPeak      = 0x01
	FilterLowPass   = 0x02
	FilterHighPass  = 0x03
	FilterLowShelf  = 0x04
	FilterHighShelf = 0x05
	FilterNotch     = 0x06

	ConnectionWireless  = 0x00
	ConnectionBluetooth = 0x01
	ConnectionMic       = 0x02

	PresetBuiltin = 0x00
	PresetCustom  = 0x01

	GainDecibelSigned = "decibel_signed"
	GainOffsetBinary  = "offset_binary"

	DefaultQ = 1.41
)

var DefaultBandFrequencies = []int{31, 62, 125, 250, 500, 1000, 2000, 4000, 8000, 16000}

// Band is one parametric band.
type Band struct {
	Frequency  int     `json:"frequency"`
	GainDB     float64 `json:"gain_db"`
	Q          float64 `json:"q"`
	FilterType int     `json:"filter_type"`
}

// pyRound is Python's round(): half to even.
func pyRound(x float64) int { return int(math.RoundToEven(x)) }

func clamp(v, lo, hi int) int { return max(lo, min(hi, v)) }

// EncodeBand: frequency (LE16), filter type, gain, Q in thousandths (LE16).
func EncodeBand(b Band, gainEncoding string) ([]byte, error) {
	freq := clamp(pyRound(float64(b.Frequency)), 20, 20000)
	var gain byte
	switch gainEncoding {
	case GainOffsetBinary:
		gain = byte(clamp(int(2*(10+b.GainDB)), 0, 40))
	case GainDecibelSigned, "":
		gain = byte(int8(clamp(pyRound(b.GainDB*10), -128, 127)))
	default:
		return nil, fmt.Errorf("unknown gain encoding %q", gainEncoding)
	}
	q := clamp(pyRound(b.Q*1000), 200, 10000)
	out := make([]byte, 6)
	binary.LittleEndian.PutUint16(out[0:], uint16(freq))
	out[2] = byte(b.FilterType)
	out[3] = gain
	binary.LittleEndian.PutUint16(out[4:], uint16(q))
	return out, nil
}

func BandsFromGains(gains []float64, freqs []int, q float64) []Band {
	var out []Band
	for i := 0; i < len(gains) && i < len(freqs); i++ {
		out = append(out, Band{Frequency: freqs[i], GainDB: gains[i], Q: q, FilterType: FilterPeak})
	}
	return out
}

var ggShelvingFrequencies = []int{32, 64, 125, 250, 500, 1000, 2000, 4000, 8000, 16000}

const ggShelvingQ = 1.414

func ShelvingBandsFromGains(gains []float64) []Band {
	bands := BandsFromGains(gains, ggShelvingFrequencies, ggShelvingQ)
	if len(bands) > 0 {
		bands[0].FilterType = FilterLowShelf
		bands[len(bands)-1].FilterType = FilterHighShelf
	}
	return bands
}

// BandLayouts is BAND_LAYOUTS.
var BandLayouts = map[string]func([]float64) []Band{
	"graphic":  func(g []float64) []Band { return BandsFromGains(g, DefaultBandFrequencies, DefaultQ) },
	"shelving": ShelvingBandsFromGains,
}

// Options are the profile's hardware_eq options passed to an encoder.
type Options map[string]any

func (o Options) int(k string, def int) int {
	if v, ok := o[k]; ok && v != nil {
		switch x := v.(type) {
		case int:
			return x
		case int64:
			return int(x)
		case uint64:
			return int(x)
		case float64:
			return int(x)
		}
	}
	return def
}

func (o Options) has(k string) bool { v, ok := o[k]; return ok && v != nil }

// EncodeParametric is encode_parametric_eq (Nova 7 Gen 2, Nova 5, GameBuds).
func EncodeParametric(bands []Band, o Options) ([][]byte, error) {
	if len(bands) != 10 {
		return nil, fmt.Errorf("expected 10 bands, got %d", len(bands))
	}
	for k := range o {
		switch k {
		case "name_command", "band_command", "commit_command", "bands_carry_connection", "gain_encoding":
		default:
			return nil, fmt.Errorf("encode_parametric_eq() got an unexpected keyword argument %q", k)
		}
	}
	name := "Custom"
	connection := ConnectionWireless
	nameCmd := o.int("name_command", 0xA7)
	bandCmd := o.int("band_command", 0x33)
	carry := true
	if v, ok := o["bands_carry_connection"].(bool); ok {
		carry = v
	}
	enc, _ := o["gain_encoding"].(string)
	var payload []byte
	for _, b := range bands {
		e, err := EncodeBand(b, enc)
		if err != nil {
			return nil, err
		}
		payload = append(payload, e...)
	}
	nameBytes := asciiOnly(name, 32)
	bandFrame := []byte{byte(bandCmd)}
	if carry {
		bandFrame = append(bandFrame, byte(connection))
	}
	frames := [][]byte{
		append([]byte{byte(nameCmd), byte(connection), PresetCustom}, nameBytes...),
		append(bandFrame, payload...),
	}
	if o.has("commit_command") {
		frames = append(frames, []byte{byte(o.int("commit_command", 0))})
	}
	return frames, nil
}

func asciiOnly(s string, n int) []byte {
	var out []byte
	for _, r := range s {
		if r < 0x80 {
			out = append(out, byte(r))
		}
	}
	if len(out) > n {
		out = out[:n]
	}
	return out
}

func fixedASCII(s string, n int) []byte {
	out := asciiOnly(s, n)
	return append(out, make([]byte, n-len(out))...)
}

const (
	eliteCustomSlot  = 4
	eliteAliasLength = 6
	eliteNameLength  = 61
)

// EncodeEliteParametric is encode_elite_parametric_eq: one 1036-byte feature frame.
func EncodeEliteParametric(bands []Band, o Options) ([][]byte, error) {
	if len(bands) != 10 {
		return nil, fmt.Errorf("expected 10 bands, got %d", len(bands))
	}
	for k := range o {
		switch k {
		case "report_id", "eq_command":
		default:
			return nil, fmt.Errorf("encode_elite_parametric_eq() got an unexpected keyword argument %q", k)
		}
	}
	name := "Custom"
	frame := []byte{byte(o.int("report_id", 0x01)), byte(o.int("eq_command", 0x1B)), eliteCustomSlot}
	frame = append(frame, fixedASCII(name, eliteAliasLength)...)
	frame = append(frame, fixedASCII(name, eliteNameLength)...)
	for _, b := range bands {
		e, err := EncodeBand(b, GainDecibelSigned)
		if err != nil {
			return nil, err
		}
		frame = append(frame, e...)
	}
	return [][]byte{frame}, nil
}

// Encoders is ENCODERS.
var Encoders = map[string]func([]Band, Options) ([][]byte, error){
	"parametric":       EncodeParametric,
	"elite_parametric": EncodeEliteParametric,
}

// OnboardPreset is a microphone / Bluetooth preset the firmware has no
// select command for.
type OnboardPreset struct {
	Slot  int
	Name  string
	Alias string
	Gains []float64
}

var micFlat = []float64{0, 0, 0, 0, 0, 0, 0, 0, 0, 0}

var OnboardPresets = map[string][]OnboardPreset{
	"microphone": {
		{0, "Flat", "FLAT", micFlat},
		{1, "Balanced", "BAL", []float64{-12, 0, 0, -3, -2, 0, 2, 3, 1, 0}},
		{2, "Broadcast High Pitch", "BC HI", []float64{-12, -12, -3, 6, 3, -2.5, 0, 3, 4, 4}},
		{3, "Broadcast Low Pitch", "BC LO", []float64{-12, 2, 5, 2, -3, -2, 0, 3, 4, 4}},
		{4, "Clarity Low Pitch", "CT LO", []float64{-12, -3, -2.5, 0, 0, 0, 3, 4, 4, 4}},
		{5, "Clarity High Pitch", "CT HI", []float64{-12, -12, -4, -4, 0, 0, 3, 4, 4, 4}},
		{6, "Deep Voice", "DEEP", []float64{-12, 4, 4, 3, 0, -3, -1, 0, 0, 0}},
		{7, "Less Nasal", "NASAL-", []float64{-12, 0, 0, 0, -2, -4, -2, 2, 4, 0}},
		{9, "Walkie Talkie", "WKTK", []float64{-12, -12, -12, -12, 5, 6, 6, 5, -12, -12}},
	},
	"bluetooth": {
		{0, "Flat", "FLAT", []float64{0, 0, 0, 0, 0, 0, 0, 0, 0, 0}},
		{1, "Bass Boost", "BASS", []float64{3.5, 5.5, 4, 1, -1.5, -1.5, -1, -1, -1, -1}},
		{2, "Focus", "FOCUS", []float64{-5, -3.5, -1, -3.5, -2.5, 4, 6, 3.5, -3.5, 0}},
		{3, "Smiley", "SMILEY", []float64{3, 3.5, 1.5, -1.5, -4, -4, -2.5, 1.5, 3, 4}},
	},
}

// EncodeTenBand is encode_ten_band_eq.
func EncodeTenBand(command int, p OnboardPreset, reportID int) []byte {
	frame := []byte{byte(reportID), byte(command), byte(p.Slot)}
	frame = append(frame, fixedASCII(p.Alias, eliteAliasLength)...)
	frame = append(frame, fixedASCII(p.Name, eliteNameLength)...)
	for _, g := range p.Gains {
		g = math.Min(math.Max(g, -12), 12)
		frame = append(frame, byte(pyRound(g*10)&0xff))
	}
	return frame
}

// DecodeBand is decode_band.
func DecodeBand(d []byte, gainEncoding string) (Band, error) {
	if len(d) < 6 {
		return Band{}, fmt.Errorf("eq band frame too short: %d bytes (need 6)", len(d))
	}
	b := Band{Frequency: int(binary.LittleEndian.Uint16(d[0:])), FilterType: int(d[2])}
	switch gainEncoding {
	case GainOffsetBinary:
		b.GainDB = float64(d[3])/2 - 10
	case GainDecibelSigned, "":
		b.GainDB = float64(int8(d[3])) / 10
	default:
		return Band{}, fmt.Errorf("unknown gain encoding %q", gainEncoding)
	}
	b.Q = float64(binary.LittleEndian.Uint16(d[4:])) / 1000
	return b, nil
}

// DecodePresetData is decode_eq_preset_data.
func DecodePresetData(resp []byte, bandStart int, gainEncoding string) ([]Band, error) {
	need := bandStart + 60
	if len(resp) < need {
		return nil, fmt.Errorf("get_eq_preset_data reply too short: got %d bytes, need %d.", len(resp), need)
	}
	var out []Band
	for i := 0; i < 10; i++ {
		b, err := DecodeBand(resp[bandStart+i*6:bandStart+(i+1)*6], gainEncoding)
		if err != nil {
			return nil, err
		}
		out = append(out, b)
	}
	return out, nil
}

// DecodePresetName is decode_eq_preset_name.
func DecodePresetName(resp []byte) (string, int, error) {
	if len(resp) < 3+61 {
		return "", 0, fmt.Errorf("read_eq_preset_name reply too short: got %d bytes, need %d.", len(resp), 64)
	}
	name := resp[3 : 3+61]
	if i := bytes.IndexByte(name, 0); i >= 0 {
		name = name[:i]
	}
	return strings.ToValidUTF8(string(name), "�"), int(resp[2]), nil
}

// DecodeEliteSettings is decode_elite_eq_settings.
func DecodeEliteSettings(resp []byte) (slot int, name string, bands []Band, err error) {
	start := -1
	for _, s := range []int{0, 1} {
		if len(resp) > s && resp[s] == 0x1A {
			start = s
			break
		}
	}
	if start < 0 {
		return 0, "", nil, fmt.Errorf("no 0x1A echo at offset 0 or 1")
	}
	nameAt := start + 2 + eliteAliasLength
	bandsAt := nameAt + eliteNameLength
	if len(resp) < bandsAt+60 {
		return 0, "", nil, fmt.Errorf("0x1A reply too short: %d bytes", len(resp))
	}
	n := resp[nameAt:bandsAt]
	if i := bytes.IndexByte(n, 0); i >= 0 {
		n = n[:i]
	}
	for i := 0; i < 10; i++ {
		b, _ := DecodeBand(resp[bandsAt+i*6:bandsAt+(i+1)*6], GainDecibelSigned)
		bands = append(bands, b)
	}
	return int(resp[start+1]), strings.ToValidUTF8(string(n), "�"), bands, nil
}
