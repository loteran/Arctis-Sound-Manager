package oled

import (
	"bytes"
	"compress/gzip"
	_ "embed"
	"fmt"
	"io"
	"sync"
)

// The renderer's icons are Pillow ellipses, wide lines and rounded
// rectangles. assets/gen_assets.py draws each with oled_renderer.py itself,
// for every parameter value the renderer can pass, and records the pixels it
// set and the pixels it cleared relative to the icon's (x, y), after checking
// the drawing does not depend on where it is placed. Stamping them back is
// then exactly what Pillow would draw.

//go:embed assets/stamps.bin.gz
var stampsGz []byte

type stamp struct {
	x0, y0, w, h int
	set, clear   []bool
}

var (
	stampOnce sync.Once
	stamps    map[string]*stamp
	stampErr  error
)

func loadStamps() {
	zr, err := gzip.NewReader(bytes.NewReader(stampsGz))
	if err != nil {
		stampErr = err
		return
	}
	raw, err := io.ReadAll(zr)
	if err != nil {
		stampErr = err
		return
	}
	r := &reader{b: raw}
	if string(r.next(8)) != "ASMSTMP1" {
		stampErr = fmt.Errorf("oled: bad stamp asset")
		return
	}
	stamps = map[string]*stamp{}
	n := int(r.u16())
	for i := 0; i < n; i++ {
		key := string(r.next(int(r.u16())))
		s := &stamp{x0: int(r.i16()), y0: int(r.i16()), w: int(r.u16()), h: int(r.u16())}
		s.set = r.bits(s.w, s.h)
		s.clear = r.bits(s.w, s.h)
		stamps[key] = s
	}
	stampErr = r.err
}

// Stamp draws the named icon at (x, y). It reports false for an unknown key.
func (c *Canvas) Stamp(key string, x, y int) bool {
	stampOnce.Do(loadStamps)
	if stampErr != nil {
		panic(stampErr)
	}
	s, ok := stamps[key]
	if !ok {
		return false
	}
	for sy := 0; sy < s.h; sy++ {
		for sx := 0; sx < s.w; sx++ {
			i := sy*s.w + sx
			if s.set[i] {
				c.Set(x+s.x0+sx, y+s.y0+sy, true)
			} else if s.clear[i] {
				c.Set(x+s.x0+sx, y+s.y0+sy, false)
			}
		}
	}
	return true
}
