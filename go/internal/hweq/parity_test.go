package hweq

import (
	"encoding/json"
	"math"
	"os"
	"reflect"
	"testing"
)

// TestParityWithPython compares the encoders with hardware_eq.py's output
// (testdata/parity.json, from testdata/gen_parity.py).
func TestParityWithPython(t *testing.T) {
	raw, err := os.ReadFile("testdata/parity.json")
	if err != nil {
		t.Skip("testdata/parity.json missing")
	}
	var data struct {
		Cases []struct {
			Gains    []float64
			Layout   string
			Opts     map[string]any
			Frames   [][]int
			Elite    [][]int
			Raw      []int
			Encoding string
			Decoded  []struct {
				Frequency  int     `json:"frequency"`
				GainDB     float64 `json:"gain_db"`
				Q          float64 `json:"q"`
				FilterType int     `json:"filter_type"`
			}
		}
		TenBand []struct {
			Kind  string
			Slot  int
			Frame []int
		} `json:"ten_band"`
	}
	if err := json.Unmarshal(raw, &data); err != nil {
		t.Fatal(err)
	}
	ints := func(fs [][]byte) [][]int {
		var out [][]int
		for _, f := range fs {
			r := make([]int, len(f))
			for i, b := range f {
				r[i] = int(b)
			}
			out = append(out, r)
		}
		return out
	}
	for i, c := range data.Cases {
		bands := BandLayouts[c.Layout](c.Gains)
		fr, err := EncodeParametric(bands, Options(c.Opts))
		if err != nil {
			t.Fatal(err)
		}
		if got := ints(fr); !reflect.DeepEqual(got, c.Frames) {
			t.Errorf("case %d parametric:\n go %v\n py %v", i, got, c.Frames)
		}
		el, _ := EncodeEliteParametric(BandLayouts[c.Layout](c.Gains), nil)
		if got := ints(el); !reflect.DeepEqual(got, c.Elite) {
			t.Errorf("case %d elite differs", i)
		}
		rb := make([]byte, len(c.Raw))
		for j, b := range c.Raw {
			rb[j] = byte(b)
		}
		dec, err := DecodePresetData(rb, 2, c.Encoding)
		if err != nil {
			t.Fatal(err)
		}
		for j, d := range c.Decoded {
			g := dec[j]
			if g.Frequency != d.Frequency || g.FilterType != d.FilterType ||
				math.Abs(g.GainDB-d.GainDB) > 1e-9 || math.Abs(g.Q-d.Q) > 1e-9 {
				t.Errorf("case %d band %d decode: go %+v py %+v", i, j, g, d)
			}
		}
	}
	for _, tb := range data.TenBand {
		for _, p := range OnboardPresets[tb.Kind] {
			if p.Slot != tb.Slot {
				continue
			}
			if got := ints([][]byte{EncodeTenBand(0x1D, p, 1)})[0]; !reflect.DeepEqual(got, tb.Frame) {
				t.Errorf("ten band %s/%d differs", tb.Kind, tb.Slot)
			}
		}
	}
	t.Logf("%d cases", len(data.Cases))
}
