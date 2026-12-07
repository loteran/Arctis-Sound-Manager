package oled

import (
	"bytes"
	"compress/gzip"
	_ "embed"
	"encoding/binary"
	"fmt"
	"io"
	"strings"
	"sync"
)

// The face oled_renderer.py draws with is Pillow's ImageFont.load_default(
// size): a cut-down Aileron Regular (113 characters), basic layout, no
// kerning table. Text on the mode-1 panel image is FreeType's hinted
// monochrome rendering of it. Rather than re-implement FreeType's TrueType
// hinting interpreter, assets/gen_assets.py records what FreeType produced
// for every glyph at every size 1-64 (the bitmaps, their left/top, the
// advances and outline cboxes Pillow lays text out with); this file then
// does exactly what Pillow's font_render / bounding_box_and_anchors do with
// them. The result is bit-identical to Pillow (see parity_test.go).

//go:embed assets/font.bin.gz
var fontGz []byte

// metric is one glyph in one of Pillow's font modes: "" (what getlength /
// getbbox measure with, FT_LOAD_DEFAULT) or "1" (draw.text on a mode-1
// image, FT_LOAD_TARGET_MONO).
type metric struct {
	adv                    int // pixels; hinted advances are whole pixels
	xMin, yMin, xMax, yMax int // FT_GLYPH_BBOX_PIXELS cbox, y up
}

type glyph struct {
	m      [2]metric // [0] mode "", [1] mode "1"
	left   int       // mono bitmap_left
	top    int       // mono bitmap_top
	w, h   int
	pixels []bool // h rows of w
}

// Font is load_default(size) at one size.
type Font struct {
	Size    int
	Ascent  int // getmetrics()[0]: PIXEL(size->metrics.ascender)
	Descent int
	glyphs  map[rune]*glyph
	notdef  *glyph
}

const minFontSize, maxFontSize = 1, 64

var (
	fontOnce sync.Once
	fonts    map[int]*Font
	fontErr  error
)

func loadFonts() {
	fonts, fontErr = parseFonts(fontGz)
}

func parseFonts(gz []byte) (map[int]*Font, error) {
	zr, err := gzip.NewReader(bytes.NewReader(gz))
	if err != nil {
		return nil, err
	}
	raw, err := io.ReadAll(zr)
	if err != nil {
		return nil, err
	}
	r := &reader{b: raw}
	if string(r.next(8)) != "ASMFONT2" {
		return nil, fmt.Errorf("oled: bad font asset")
	}
	nc := int(r.u16())
	cps := make([]rune, nc)
	for i := range cps {
		cps[i] = rune(r.u32())
	}
	out := map[int]*Font{}
	ns := int(r.u16())
	for s := 0; s < ns; s++ {
		f := &Font{Size: int(r.u16()), Ascent: int(r.i16()), Descent: int(r.i16()), glyphs: map[rune]*glyph{}}
		for i := -1; i < nc; i++ {
			g := &glyph{}
			for m := 0; m < 2; m++ {
				g.m[m] = metric{adv: int(r.i16()), xMin: int(r.i16()), yMin: int(r.i16()), xMax: int(r.i16()), yMax: int(r.i16())}
			}
			g.left, g.top = int(r.i16()), int(r.i16())
			g.w, g.h = int(r.u16()), int(r.u16())
			g.pixels = r.bits(g.w, g.h)
			if i < 0 {
				f.notdef = g
			} else {
				f.glyphs[cps[i]] = g
			}
		}
		out[f.Size] = f
	}
	if r.err != nil {
		return nil, r.err
	}
	return out, nil
}

type reader struct {
	b   []byte
	err error
}

func (r *reader) next(n int) []byte {
	if r.err != nil || len(r.b) < n {
		r.err = io.ErrUnexpectedEOF
		return make([]byte, n)
	}
	v := r.b[:n]
	r.b = r.b[n:]
	return v
}
func (r *reader) u16() uint16 { return binary.LittleEndian.Uint16(r.next(2)) }
func (r *reader) i16() int16  { return int16(r.u16()) }
func (r *reader) u32() uint32 { return binary.LittleEndian.Uint32(r.next(4)) }

// bits reads h rows of w MSB-first bits, each row padded to a byte.
func (r *reader) bits(w, h int) []bool {
	stride := (w + 7) / 8
	data := r.next(stride * h)
	px := make([]bool, w*h)
	for y := 0; y < h; y++ {
		for x := 0; x < w; x++ {
			px[y*w+x] = data[y*stride+x/8]&(0x80>>(x%8)) != 0
		}
	}
	return px
}

// LoadFont is oled_renderer._load_font(size). Sizes outside 1-64 (only a
// splash on a panel taller than 88 rows would ask) are clamped.
func LoadFont(size int) *Font {
	fontOnce.Do(loadFonts)
	if fontErr != nil {
		panic(fontErr)
	}
	size = max(minFontSize, min(maxFontSize, size))
	return fonts[size]
}

func (f *Font) glyph(r rune) *glyph {
	if g, ok := f.glyphs[r]; ok {
		return g
	}
	return f.notdef // FT_Get_Char_Index 0
}

func modeIdx(mode string) int {
	if mode == "1" {
		return 1
	}
	return 0
}

// GetLength is FreeTypeFont.getlength(text, mode): the sum of the hinted
// advances (whole pixels for this face).
func (f *Font) GetLength(text, mode string) int {
	m := modeIdx(mode)
	n := 0
	for _, r := range text {
		n += f.glyph(r).m[m].adv
	}
	return n
}

// box is bounding_box_and_anchors for anchor "la": the mask's size and its
// offset from the drawing point.
func (f *Font) box(text string, m int) (width, height, xOff, yOff int) {
	pos, xMin, xMax, yMin, yMax := 0, 0, 0, 0, 0
	count := 0
	for _, r := range text {
		count++
		g := f.glyph(r).m[m]
		px := pos
		pos += g.adv
		xMax = max(xMax, pos, g.xMax+px)
		xMin = min(xMin, g.xMin+px)
		yMax = max(yMax, g.yMax)
		yMin = min(yMin, g.yMin)
	}
	yAnchor := 0
	if count > 0 {
		yAnchor = f.Ascent
	}
	return xMax - xMin, yMax - yMin, xMin, yAnchor - yMax
}

// GetBBox is FreeTypeFont.getbbox(text, mode) at anchor "la".
func (f *Font) GetBBox(text, mode string) (x0, y0, x1, y1 int) {
	w, h, xo, yo := f.box(text, modeIdx(mode))
	return xo, yo, xo + w, yo + h
}

// Canvas is a Pillow mode-1 image: one bool per pixel, row-major.
type Canvas struct {
	W, H int
	Pix  []bool
}

// NewCanvas is Image.new("1", (w, h), 0).
func NewCanvas(w, h int) *Canvas { return &Canvas{W: w, H: h, Pix: make([]bool, w*h)} }

func (c *Canvas) Set(x, y int, on bool) {
	if x >= 0 && y >= 0 && x < c.W && y < c.H {
		c.Pix[y*c.W+x] = on
	}
}

func (c *Canvas) At(x, y int) bool {
	return x >= 0 && y >= 0 && x < c.W && y < c.H && c.Pix[y*c.W+x]
}

// Text is ImageDraw.text((x, y), text, font=f, fill=1) on a mode-1 image:
// Pillow's multiline split, then font_render's mono path for each line.
func (c *Canvas) Text(x, y int, text string, f *Font) {
	lines := strings.Split(text, "\n")
	if len(lines) == 1 {
		c.textLine(x, y, text, f)
		return
	}
	// ImageText._split: line spacing getbbox("A", "1")[3] + spacing 4.
	_, _, _, a3 := f.GetBBox("A", "1")
	for i, line := range lines {
		c.textLine(x, y+i*(a3+4), line, f)
	}
}

func (c *Canvas) textLine(x, y int, text string, f *Font) {
	width, height, xOff, yOff := f.box(text, 1)
	if text == "" || width == 0 || height == 0 {
		return
	}
	gs := make([]*glyph, 0, len(text))
	xMinR, yMaxR := 0, 0
	pos := 0
	for _, r := range text {
		g := f.glyph(r)
		gs = append(gs, g)
		xMinR = min(xMinR, g.left+pos)
		yMaxR = max(yMaxR, g.top)
		pos += g.m[1].adv
	}
	ox, oy := x+xOff, y+yOff // where the mask lands
	pos = -xMinR
	for _, g := range gs {
		xx := pos + g.left
		yy := yMaxR - g.top
		for by := 0; by < g.h; by++ {
			my := yy + by
			if my < 0 || my >= height {
				continue
			}
			for bx := 0; bx < g.w; bx++ {
				mx := xx + bx
				if mx < 0 || mx >= width || !g.pixels[by*g.w+bx] {
					continue
				}
				c.Set(ox+mx, oy+my, true)
			}
		}
		pos += g.m[1].adv
	}
}

// Rect is ImageDraw.rectangle([x0, y0, x1, y1], fill=fill) (fill >= 0) and
// then, when outline >= 0 and differs, its 1-px outline.
func (c *Canvas) Rect(x0, y0, x1, y1 int, outline, fill int) {
	if fill >= 0 {
		for y := y0; y <= y1; y++ {
			for x := x0; x <= x1; x++ {
				c.Set(x, y, fill != 0)
			}
		}
	}
	if outline >= 0 && outline != fill {
		on := outline != 0
		for x := x0; x <= x1; x++ {
			c.Set(x, y0, on)
			c.Set(x, y1, on)
		}
		for y := y0; y <= y1; y++ {
			c.Set(x0, y, on)
			c.Set(x1, y, on)
		}
	}
}

// HLine is a 1-px ImageDraw.line from (x0, y) to (x1, y), both ends included.
func (c *Canvas) HLine(x0, x1, y int) {
	for x := x0; x <= x1; x++ {
		c.Set(x, y, true)
	}
}

// Crop is Image.crop((x0, y0, x0+w, y0+h)): outside the image reads black.
func (c *Canvas) Crop(x0, y0, w, h int) *Canvas {
	out := NewCanvas(w, h)
	for y := 0; y < h; y++ {
		for x := 0; x < w; x++ {
			out.Pix[y*w+x] = c.At(x0+x, y0+y)
		}
	}
	return out
}

// Paste is Image.paste(src, (x, y)).
func (c *Canvas) Paste(src *Canvas, x, y int) {
	for sy := 0; sy < src.H; sy++ {
		for sx := 0; sx < src.W; sx++ {
			c.Set(x+sx, y+sy, src.Pix[sy*src.W+sx])
		}
	}
}

// Bytes is Image.tobytes() of a mode-1 image: rows MSB first, byte padded.
func (c *Canvas) Bytes() []byte {
	stride := (c.W + 7) / 8
	out := make([]byte, stride*c.H)
	for y := 0; y < c.H; y++ {
		for x := 0; x < c.W; x++ {
			if c.Pix[y*c.W+x] {
				out[y*stride+x/8] |= 0x80 >> (x % 8)
			}
		}
	}
	return out
}
