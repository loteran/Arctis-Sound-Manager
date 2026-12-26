package tray

/*
#cgo pkg-config: librsvg-2.0 pangocairo cairo
#cgo LDFLAGS: -lm
#include <stdio.h>
#include <stdlib.h>
#include <math.h>
#include <string.h>
#include <librsvg/rsvg.h>
#include <pango/pangocairo.h>

#define ASM_ICON 64
#define ASM_BAND 24

// get_icon_pixmap: the recoloured SVG rendered over the whole 64x64 image.
static cairo_surface_t *asm_logo(const char *svg, size_t len) {
	GError *err = NULL;
	RsvgHandle *h = rsvg_handle_new_from_data((const guint8 *)svg, len, &err);
	if (!h) {
		g_clear_error(&err);
		return NULL;
	}
	cairo_surface_t *s = cairo_image_surface_create(CAIRO_FORMAT_ARGB32, ASM_ICON, ASM_ICON);
	cairo_t *cr = cairo_create(s);
	RsvgRectangle vp = {0, 0, ASM_ICON, ASM_ICON};
	rsvg_handle_render_document(h, cr, &vp, &err);
	g_clear_error(&err);
	cairo_destroy(cr);
	g_object_unref(h);
	return s;
}

// tightBoundingRect of text at px: ink rect relative to the baseline origin.
static void asm_tight(PangoLayout *l, PangoFontDescription *fd, int px, const char *text,
                      int *x, int *y, int *w, int *h, double *baseline) {
	pango_font_description_set_absolute_size(fd, px * PANGO_SCALE);
	pango_layout_set_font_description(l, fd);
	pango_layout_set_text(l, text, -1);
	PangoRectangle ink;
	pango_layout_get_pixel_extents(l, &ink, NULL);
	*baseline = (double)pango_layout_get_baseline(l) / PANGO_SCALE;
	*x = ink.x;
	*y = ink.y - (int)(*baseline + 0.5);
	*w = ink.width;
	*h = ink.height;
}

// get_tray_pixmap: writes premultiplied ARGB32 (native endian) 64x64 to out.
static int asm_render_tray(const char *svg, size_t len, const char *family, int has_pct, int pct,
                           double r, double g, double b, unsigned char *out) {
	cairo_surface_t *logo = asm_logo(svg, len);
	if (!logo)
		return 0;
	cairo_surface_t *img = logo;
	if (has_pct) {
		int logo_h = ASM_ICON - ASM_BAND + 2; // slight overlap; the logo has padding
		img = cairo_image_surface_create(CAIRO_FORMAT_ARGB32, ASM_ICON, ASM_ICON);
		cairo_t *cr = cairo_create(img);
		cairo_save(cr);
		cairo_translate(cr, (ASM_ICON - logo_h) / 2, -2);
		cairo_scale(cr, (double)logo_h / ASM_ICON, (double)logo_h / ASM_ICON);
		cairo_set_source_surface(cr, logo, 0, 0);
		cairo_pattern_set_filter(cairo_get_source(cr), CAIRO_FILTER_GOOD);
		cairo_paint(cr);
		cairo_restore(cr);

		char text[32];
		snprintf(text, sizeof text, "%d%%", pct);
		PangoLayout *l = pango_cairo_create_layout(cr);
		{
			// Grey antialiasing, metrics rounded to whole pixels: Qt's raster
			// text into a QImage.
			cairo_font_options_t *fo = cairo_font_options_create();
			cairo_font_options_set_antialias(fo, CAIRO_ANTIALIAS_GRAY);
			cairo_font_options_set_hint_metrics(fo, CAIRO_HINT_METRICS_ON);
			pango_cairo_context_set_font_options(pango_layout_get_context(l), fo);
			pango_layout_context_changed(l);
			cairo_font_options_destroy(fo);
		}
		PangoFontDescription *fd = pango_font_description_new();
		pango_font_description_set_family(fd, family);
		pango_font_description_set_weight(fd, PANGO_WEIGHT_BOLD);
		int x, y, w, h;
		double base;
		// Grow to fill the strip, bounded by both axes.
		int px = 8;
		while (px < 60) {
			asm_tight(l, fd, px + 1, text, &x, &y, &w, &h, &base);
			if (w > ASM_ICON - 4 || h > ASM_BAND - 2)
				break;
			px++;
		}
		asm_tight(l, fd, px, text, &x, &y, &w, &h, &base);
		double tx = (ASM_ICON - w) / 2.0 - x;
		double ty = ASM_ICON - 1 - (ASM_BAND - h) / 2.0 - (y + h);
		// Python round(): half to even.
		double rx = nearbyint(tx), ry = nearbyint(ty);
		cairo_set_source_rgb(cr, r, g, b);
		cairo_move_to(cr, rx, ry - base);
		pango_cairo_show_layout(cr, l);
		pango_font_description_free(fd);
		g_object_unref(l);
		cairo_destroy(cr);
		cairo_surface_destroy(logo);
	}
	cairo_surface_flush(img);
	int stride = cairo_image_surface_get_stride(img);
	unsigned char *d = cairo_image_surface_get_data(img);
	for (int row = 0; row < ASM_ICON; row++)
		memcpy(out + row * ASM_ICON * 4, d + row * stride, ASM_ICON * 4);
	cairo_surface_destroy(img);
	return 1;
}
*/
import "C"

import (
	"errors"
	"fmt"
	"image"
	"image/color"
	"os"
	"regexp"
	"strings"
	"unsafe"

	"github.com/loteran/arctis-sound-manager/go/internal/assets"
)

// IconSize is the tray pixmap's size (get_tray_pixmap's `size`).
const IconSize = 64

// IconPath is ui_utils.ICON_PATH.
func IconPath() string {
	return assets.Dir("ASM_GUI_IMAGES", "gui/images") + "/steelseries_logo.svg"
}

// IconFont is the family the battery % is drawn in: Qt's default QFont,
// which on Linux is fontconfig's "Sans Serif" (KDE overrides it with the
// desktop font). ASM_TRAY_FONT overrides.
func IconFont() string {
	if f := os.Getenv("ASM_TRAY_FONT"); f != "" {
		return f
	}
	return "Sans Serif"
}

var pathFill = regexp.MustCompile(`(<(?:[\w]+:)?path\b[^>]*?)\s+fill="[^"]*"`)

// recolor is get_icon_pixmap's XML pass: every <path> gets fill=color.
func recolor(svg, hex string) string {
	svg = pathFill.ReplaceAllString(svg, "$1")
	re := regexp.MustCompile(`<((?:[\w]+:)?path)\b`)
	return re.ReplaceAllString(svg, `<$1 fill="`+hex+`"`)
}

func parseHex(s string) (r, g, b float64, ok bool) {
	var x uint32
	if len(s) != 7 || s[0] != '#' {
		return 0, 0, 0, false
	}
	if _, err := fmt.Sscanf(s[1:], "%06x", &x); err != nil {
		return 0, 0, 0, false
	}
	return float64(x>>16) / 255, float64(x>>8&0xff) / 255, float64(x&0xff) / 255, true
}

// RenderIcon is get_tray_pixmap(battery_percent, color): the ASM logo in
// color, with the battery % in the strip under it when pct is not nil.
func RenderIcon(pct *int, hex string) (*image.NRGBA, error) {
	b, err := os.ReadFile(IconPath())
	if err != nil {
		return nil, err
	}
	hex = strings.ToLower(hex)
	r, g, bl, ok := parseHex(hex)
	if !ok {
		return nil, fmt.Errorf("bad colour %q", hex)
	}
	svg := C.CString(recolor(string(b), hex))
	defer C.free(unsafe.Pointer(svg))
	fam := C.CString(IconFont())
	defer C.free(unsafe.Pointer(fam))
	buf := make([]byte, IconSize*IconSize*4)
	has, p := C.int(0), C.int(0)
	if pct != nil {
		has, p = 1, C.int(*pct)
	}
	if C.asm_render_tray(svg, C.size_t(C.strlen(svg)), fam, has, p, C.double(r), C.double(g), C.double(bl),
		(*C.uchar)(unsafe.Pointer(&buf[0]))) == 0 {
		return nil, errors.New("cannot render " + IconPath())
	}
	// cairo ARGB32 is premultiplied, native-endian (little: B G R A).
	img := image.NewNRGBA(image.Rect(0, 0, IconSize, IconSize))
	for i := 0; i < IconSize*IconSize; i++ {
		bb, gg, rr, aa := buf[i*4], buf[i*4+1], buf[i*4+2], buf[i*4+3]
		c := color.NRGBA{A: aa}
		if aa > 0 {
			un := func(v byte) uint8 { return uint8((int(v)*255 + int(aa)/2) / int(aa)) }
			c.R, c.G, c.B = un(rr), un(gg), un(bb)
		}
		img.Pix[i*4], img.Pix[i*4+1], img.Pix[i*4+2], img.Pix[i*4+3] = c.R, c.G, c.B, c.A
	}
	return img, nil
}

// SNIPixmap is the image as one StatusNotifierItem IconPixmap entry:
// ARGB32, network byte order, not premultiplied.
func SNIPixmap(img *image.NRGBA) Pixmap {
	w, h := img.Rect.Dx(), img.Rect.Dy()
	data := make([]byte, w*h*4)
	for i := 0; i < w*h; i++ {
		p := img.Pix[i*4 : i*4+4]
		data[i*4], data[i*4+1], data[i*4+2], data[i*4+3] = p[3], p[0], p[1], p[2]
	}
	return Pixmap{W: int32(w), H: int32(h), Data: data}
}
