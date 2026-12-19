package tray

import (
	"fmt"
	"image"
	"image/png"
	"os"
	"path/filepath"
	"testing"
)

func loadPNG(t *testing.T, path string) image.Image {
	t.Helper()
	f, err := os.Open(path)
	if err != nil {
		t.Fatal(err)
	}
	defer f.Close()
	img, err := png.Decode(f)
	if err != nil {
		t.Fatal(err)
	}
	return img
}

// alpha of a pixel, 0-255 (both images are a colour over transparency).
func alphaAt(img image.Image, x, y int) int {
	_, _, _, a := img.At(x, y).RGBA()
	return int(a >> 8)
}

// inkBox is the bounding box of pixels with alpha > 96 in rows [y0, y1).
func inkBox(img image.Image, y0, y1 int) image.Rectangle {
	r := image.Rectangle{Min: image.Pt(1<<30, 1<<30)}
	for y := y0; y < y1; y++ {
		for x := 0; x < IconSize; x++ {
			if alphaAt(img, x, y) > 96 {
				r.Min.X, r.Min.Y = min(r.Min.X, x), min(r.Min.Y, y)
				r.Max.X, r.Max.Y = max(r.Max.X, x+1), max(r.Max.Y, y+1)
			}
		}
	}
	return r
}

// TestIconParity compares RenderIcon with the PNGs testdata/render_icon.py
// draws with the Python GUI's get_tray_pixmap (Qt offscreen). The logo is
// the same SVG through another rasteriser and the % through another text
// stack, so this bounds the difference rather than asking for equality:
// colour exact, mean alpha difference small, the number's ink box within
// a couple of pixels.
func TestIconParity(t *testing.T) {
	if _, err := os.Stat(IconPath()); err != nil {
		t.Skip("no GUI images:", err)
	}
	for _, pct := range []*int{nil, ip(5), ip(42), ip(100)} {
		for _, col := range []string{"ffffff", "000000"} {
			name := "none"
			if pct != nil {
				name = fmt.Sprint(*pct)
			}
			t.Run(name+"_"+col, func(t *testing.T) {
				want := loadPNG(t, filepath.Join("testdata", "icon_"+name+"_"+col+".png"))
				got, err := RenderIcon(pct, "#"+col)
				if err != nil {
					t.Fatal(err)
				}
				if got.Bounds() != want.Bounds() {
					t.Fatalf("size %v, want %v", got.Bounds(), want.Bounds())
				}
				var sum, n int
				for y := 0; y < IconSize; y++ {
					for x := 0; x < IconSize; x++ {
						ga, wa := alphaAt(got, x, y), alphaAt(want, x, y)
						d := ga - wa
						if d < 0 {
							d = -d
						}
						sum += d
						n++
						if ga > 128 {
							c := got.NRGBAAt(x, y)
							r, g, b := c.R, c.G, c.B
							if col == "ffffff" && (r < 250 || g < 250 || b < 250) ||
								col == "000000" && (r > 5 || g > 5 || b > 5) {
								t.Fatalf("pixel %d,%d colour %v", x, y, got.At(x, y))
							}
						}
					}
				}
				mean := float64(sum) / float64(n)
				t.Logf("mean |Δalpha| = %.2f", mean)
				// Logo alone: same SVG, two rasterisers. With a level: the
				// glyphs come from Pango instead of Qt's FreeType engine,
				// whose strokes come out a little heavier; the ink box below
				// is what pins size and placement.
				limit := 2.0
				if pct != nil {
					limit = 16.0
				}
				if mean > limit {
					t.Errorf("mean alpha difference %.2f > %.1f", mean, limit)
				}
				// The logo (top) and, with a level, the number (bottom strip).
				for _, band := range [][2]int{{0, 40}, {41, 64}} {
					if pct == nil && band[0] > 0 {
						continue
					}
					g, w := inkBox(got, band[0], band[1]), inkBox(want, band[0], band[1])
					t.Logf("rows %v: ink %v, want %v", band, g, w)
					if abs(g.Min.X-w.Min.X) > 2 || abs(g.Max.X-w.Max.X) > 2 || abs(g.Min.Y-w.Min.Y) > 2 || abs(g.Max.Y-w.Max.Y) > 2 {
						t.Errorf("rows %v: ink box %v, want %v (±2)", band, g, w)
					}
				}
			})
		}
	}
}

func ip(n int) *int { return &n }

func abs(x int) int {
	if x < 0 {
		return -x
	}
	return x
}

// TestSNIPixmap: ARGB32, network byte order.
func TestSNIPixmap(t *testing.T) {
	img := image.NewNRGBA(image.Rect(0, 0, 1, 1))
	copy(img.Pix, []byte{1, 2, 3, 4})
	p := SNIPixmap(img)
	if p.W != 1 || p.H != 1 || string(p.Data) != string([]byte{4, 1, 2, 3}) {
		t.Fatalf("%+v", p)
	}
}

func TestRecolor(t *testing.T) {
	got := recolor(`<svg><g fill="#ffffff"><path fill="#123456" d="M0"/><path d="M1"/></g></svg>`, "#000000")
	want := `<svg><g fill="#ffffff"><path fill="#000000" d="M0"/><path fill="#000000" d="M1"/></g></svg>`
	if got != want {
		t.Fatalf("%s", got)
	}
}
