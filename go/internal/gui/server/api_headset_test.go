package server

import (
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
)

// testdata/headset/parity.json comes from gen_parity.py: the PySide6
// widgets themselves (offscreen) fed the same payloads.
type hsParity struct {
	HeadsetCardsResult []struct {
		Settings             json.RawMessage `json:"settings"`
		Groups               json.RawMessage `json:"groups"`
		TransparencyFallback bool            `json:"transparency_fallback"`
		ANCVisible           bool            `json:"anc_visible"`
	} `json:"cards"`
	HeadsetTilesResult []struct {
		Status             json.RawMessage `json:"status"`
		HeadsetTilesResult []struct {
			Caption string `json:"caption"`
			Value   string `json:"value"`
			Icon    string `json:"icon"`
			Bar     *int   `json:"bar"`
		} `json:"tiles"`
		Columns *int   `json:"columns"`
		ChatMix *int   `json:"chatmix"`
		Visible bool   `json:"visible"`
		Power   string `json:"power"`
	} `json:"tiles"`
	Columns []int `json:"columns"`
	Probe   []struct {
		Raw      string  `json:"raw"`
		Summary  [][]any `json:"summary"`
		Hint     *string `json:"hint"`
		Markdown string  `json:"markdown"`
	} `json:"probe"`
	Holders struct {
		Spec []struct {
			PID     any      `json:"pid"`
			Comm    *string  `json:"comm"`
			Cmdline []string `json:"cmdline"`
			FDs     []string `json:"fds"`
		} `json:"spec"`
		Own     []int   `json:"own"`
		Holders [][]any `json:"holders"`
		Names   string  `json:"names"`
	} `json:"holders"`
}

func loadHeadsetParity(t *testing.T) *hsParity {
	raw, err := os.ReadFile("testdata/headset/parity.json")
	if err != nil {
		t.Skip("testdata/headset/parity.json missing; run gen_parity.py")
	}
	var p hsParity
	if err := json.Unmarshal(raw, &p); err != nil {
		t.Fatal(err)
	}
	return &p
}

func hsJSONEq(a, b []byte) bool {
	var x, y any
	_ = json.Unmarshal(a, &x)
	_ = json.Unmarshal(b, &y)
	return reflect.DeepEqual(x, y)
}

func TestHeadsetCardsParity(t *testing.T) {
	p := loadHeadsetParity(t)
	for i, c := range p.HeadsetCardsResult {
		v, err := hsDecode(c.Settings)
		if err != nil {
			t.Fatal(err)
		}
		got := HeadsetCards(v)
		gb, _ := json.Marshal(got.Groups)
		if !hsJSONEq(gb, c.Groups) {
			t.Errorf("case %d groups:\n go %s\n py %s", i, gb, c.Groups)
		}
		if got.TransparencyFallback != c.TransparencyFallback {
			t.Errorf("case %d transparency fallback: go %v py %v", i, got.TransparencyFallback, c.TransparencyFallback)
		}
		// A fresh page keeps the card hidden until a config says otherwise.
		vis := got.ANCVisible != nil && *got.ANCVisible
		if vis != c.ANCVisible {
			t.Errorf("case %d anc visible: go %v py %v", i, vis, c.ANCVisible)
		}
	}
	t.Logf("%d card cases", len(p.HeadsetCardsResult))
}

func TestHeadsetTilesParity(t *testing.T) {
	p := loadHeadsetParity(t)
	for i, c := range p.HeadsetTilesResult {
		v, err := hsDecode(c.Status)
		if err != nil {
			t.Fatal(err)
		}
		got := HeadsetTiles(v)
		if len(got.HeadsetTilesResult) != len(c.HeadsetTilesResult) {
			t.Errorf("case %d: go %d tiles py %d (%s)", i, len(got.HeadsetTilesResult), len(c.HeadsetTilesResult), c.Status)
			continue
		}
		for j, tl := range got.HeadsetTilesResult {
			want := c.HeadsetTilesResult[j]
			// The page's caption and value (headset.js): key here, the
			// value with % for a percentage.
			val := tl.Str
			if tl.Type == "percentage" {
				val += "%"
			}
			if tl.Key != want.Caption || val != want.Value || tl.Icon != want.Icon || !reflect.DeepEqual(tl.Bar, want.Bar) {
				t.Errorf("case %d tile %d: go %s %q %s %v py %+v", i, j, tl.Key, val, tl.Icon, hsPtr(tl.Bar), want)
			}
		}
		if c.Columns != nil && got.Columns != *c.Columns {
			t.Errorf("case %d columns: go %d py %d", i, got.Columns, *c.Columns)
		}
		if !reflect.DeepEqual(got.ChatMix, c.ChatMix) {
			t.Errorf("case %d chatmix: go %v py %v", i, hsPtr(got.ChatMix), hsPtr(c.ChatMix))
		}
		if got.Visible != c.Visible {
			t.Errorf("case %d visible: go %v py %v", i, got.Visible, c.Visible)
		}
		if pw := HeadsetPower(v); pw != c.Power {
			t.Errorf("case %d power: go %s py %s", i, pw, c.Power)
		}
	}
	for n, want := range p.Columns {
		if got := HeadsetTileColumns(n); got != want {
			t.Errorf("tile_columns(%d): go %d py %d", n, got, want)
		}
	}
	t.Logf("%d tile cases", len(p.HeadsetTilesResult))
}

func hsPtr(p *int) any {
	if p == nil {
		return nil
	}
	return *p
}

func TestHeadsetProbeParity(t *testing.T) {
	p := loadHeadsetParity(t)
	for i, c := range p.Probe {
		v, err := hsDecode([]byte(c.Raw))
		if err != nil {
			t.Fatal(err)
		}
		var sum [][]any
		for _, e := range HeadsetSummarizeProbe(v) {
			sum = append(sum, []any{e.Name, e.Answered})
		}
		if len(sum)+len(c.Summary) > 0 && !reflect.DeepEqual(sum, c.Summary) {
			t.Errorf("case %d summary: go %v py %v", i, sum, c.Summary)
		}
		hint := HeadsetProbeHintKey(v)
		want := ""
		if c.Hint != nil {
			want = *c.Hint
		}
		if hint != want {
			t.Errorf("case %d hint: go %q py %q", i, hint, want)
		}
		if md := HeadsetProbeMarkdown(v, []byte(c.Raw)); md != c.Markdown {
			t.Errorf("case %d markdown:\n go %s\n py %s", i, md, c.Markdown)
		}
	}
	t.Logf("%d probe cases", len(p.Probe))
}

func TestHeadsetHidrawHoldersParity(t *testing.T) {
	p := loadHeadsetParity(t)
	root := t.TempDir()
	for _, s := range p.Holders.Spec {
		pid := fmt.Sprint(s.PID)
		if f, ok := s.PID.(float64); ok {
			pid = fmt.Sprint(int(f))
		}
		d := filepath.Join(root, pid)
		if err := os.Mkdir(d, 0o755); err != nil {
			t.Fatal(err)
		}
		if s.Comm != nil {
			os.WriteFile(filepath.Join(d, "comm"), []byte(*s.Comm+"\n"), 0o644)
		}
		os.WriteFile(filepath.Join(d, "cmdline"), []byte(strings.Join(s.Cmdline, "\x00")+"\x00"), 0o644)
		if s.FDs != nil {
			os.Mkdir(filepath.Join(d, "fd"), 0o755)
			for i, tg := range s.FDs {
				os.Symlink(tg, filepath.Join(d, "fd", fmt.Sprint(i)))
			}
		}
	}
	own := map[int]bool{}
	for _, o := range p.Holders.Own {
		own[o] = true
	}
	got := HeadsetScanHidrawHolders(root, own)
	var gl [][]any
	for _, h := range got {
		gl = append(gl, []any{float64(h.PID), h.Name, h.Node})
	}
	if !reflect.DeepEqual(gl, p.Holders.Holders) {
		t.Errorf("holders: go %v py %v", gl, p.Holders.Holders)
	}
	if n := HeadsetHoldersText(got); n != p.Holders.Names {
		t.Errorf("names: go %q py %q", n, p.Holders.Names)
	}
}

func TestHeadsetHandlersRegistered(t *testing.T) {
	names := strings.Join(Names(), " ")
	for _, n := range []string{"headset.cards", "headset.tiles", "headset.probe", "headset.probe_holders", "headset.probe_power", "dac.weather"} {
		if !strings.Contains(" "+names+" ", " "+n+" ") {
			t.Errorf("%s not registered", n)
		}
	}
}

func TestHeadsetUnescapeJSONStrings(t *testing.T) {
	in := `"\u00fc\ud83d\ude00 \u003c \u0022 \u005c \u0001 \u000a"`
	want := `"ü😀 < \" \\ \u0001 \n"`
	if got := hsUnescapeJSONStrings(in); got != want {
		t.Errorf("got %s want %s", got, want)
	}
}
