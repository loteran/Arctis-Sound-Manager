package osd

/*
#cgo pkg-config: gtk+-3.0 wayland-client
#cgo LDFLAGS: -ldl -lm
#include <dlfcn.h>
#include <math.h>
#include <stdlib.h>
#include <string.h>
#include <gtk/gtk.h>
#include "wl.h"

#define OSD_WIDTH 440
#define OSD_BOTTOM_MARGIN 24
#define OSD_HIDE_DELAY_MS 1500
#define CAP_W 26
#define CAP_H 24

typedef struct {
	int value;
	int tick;      // _ChatMixSlider.show_centre_tick
	int fill;      // master: sub-page filled with left_colors[0]
	int ncolors;
	double left[3][3];
	double chat[3], text[3], bg[3], border[3];
	char *left_label, *right_label;
} osd_state;

static GMutex mu;
static osd_state pending, cur;
static GtkWidget *win;
static guint hide_id;
static int backend = -1; // 0 none, 1 x11, 2 gtk-layer-shell, 3 own layer-shell client (wl.c)
static char font_family[256] = "Sans";

// ── gtk-layer-shell, loaded at run time like the Python's LayerShellQt ──
typedef void (*ls_init_t)(GtkWindow *);
typedef void (*ls_layer_t)(GtkWindow *, int);
typedef void (*ls_anchor_t)(GtkWindow *, int, gboolean);
typedef void (*ls_margin_t)(GtkWindow *, int, int);
typedef void (*ls_kbd_t)(GtkWindow *, int);
typedef gboolean (*ls_supported_t)(void);
static ls_init_t ls_init;
static ls_layer_t ls_layer;
static ls_anchor_t ls_anchor;
static ls_margin_t ls_margin;
static ls_kbd_t ls_kbd;
static ls_supported_t ls_supported;

static int load_layer_shell(void) {
	void *h = dlopen("libgtk-layer-shell.so.0", RTLD_NOW | RTLD_GLOBAL);
	if (!h)
		return 0;
	ls_init = (ls_init_t)dlsym(h, "gtk_layer_init_for_window");
	ls_layer = (ls_layer_t)dlsym(h, "gtk_layer_set_layer");
	ls_anchor = (ls_anchor_t)dlsym(h, "gtk_layer_set_anchor");
	ls_margin = (ls_margin_t)dlsym(h, "gtk_layer_set_margin");
	ls_kbd = (ls_kbd_t)dlsym(h, "gtk_layer_set_keyboard_mode");
	ls_supported = (ls_supported_t)dlsym(h, "gtk_layer_is_supported");
	if (!ls_init || !ls_layer || !ls_anchor || !ls_margin)
		return 0;
	if (ls_supported && !ls_supported())
		return 0;
	return 1;
}

// osd_backend: 0 = no way to place an overlay (Wayland without layer-shell),
// 1 = the window places itself (X11), 2 = gtk-layer-shell surface,
// 3 = zwlr_layer_shell_v1 driven by wl.c (no libgtk-layer-shell installed).
static int osd_backend(void) {
	if (backend >= 0)
		return backend;
	GdkDisplay *d = gdk_display_get_default();
	const char *t = d ? G_OBJECT_TYPE_NAME(d) : "";
	if (strcmp(t, "GdkWaylandDisplay") == 0)
		backend = load_layer_shell() ? 2 : (wlosd_probe() ? 3 : 0);
	else if (d)
		backend = 1;
	else
		backend = 0;
	return backend;
}

static void set_rgb(cairo_t *cr, const double c[3]) { cairo_set_source_rgb(cr, c[0], c[1], c[2]); }

// QPainterPath quadTo as a cairo cubic.
static void quad_to(cairo_t *cr, double cx, double cy, double x, double y) {
	double x0, y0;
	cairo_get_current_point(cr, &x0, &y0);
	cairo_curve_to(cr, x0 + 2.0 / 3 * (cx - x0), y0 + 2.0 / 3 * (cy - y0),
	               x + 2.0 / 3 * (cx - x), y + 2.0 / 3 * (cy - y), x, y);
}

// fader_slider._pinched_rect (QRectF right/bottom are x+w, y+h).
static void pinched_rect(cairo_t *cr, double l, double t, double w, double h, double pinch, double radius) {
	double rt = l + w, b = t + h, cy = t + h / 2;
	cairo_new_path(cr);
	cairo_move_to(cr, l + radius, t);
	cairo_line_to(cr, rt - radius, t);
	quad_to(cr, rt, t, rt, t + radius);
	quad_to(cr, rt - pinch, cy, rt, b - radius);
	quad_to(cr, rt, b, rt - radius, b);
	cairo_line_to(cr, l + radius, b);
	quad_to(cr, l, b, l, b - radius);
	quad_to(cr, l + pinch, cy, l, t + radius);
	quad_to(cr, l, t, l + radius, t);
	cairo_close_path(cr);
}

static void grad3(cairo_t *cr, double y0, double y1, const char *a, double sa, const char *b, double sb,
                  const char *c, double sc) {
	cairo_pattern_t *p = cairo_pattern_create_linear(0, y0, 0, y1);
	GdkRGBA x;
	gdk_rgba_parse(&x, a); cairo_pattern_add_color_stop_rgb(p, sa, x.red, x.green, x.blue);
	gdk_rgba_parse(&x, b); cairo_pattern_add_color_stop_rgb(p, sb, x.red, x.green, x.blue);
	gdk_rgba_parse(&x, c); cairo_pattern_add_color_stop_rgb(p, sc, x.red, x.green, x.blue);
	cairo_set_source(cr, p);
	cairo_pattern_destroy(p);
}

// fader_slider.paint_fader_cap (enabled).
static void paint_cap(cairo_t *cr, double x, double y, double w, double h) {
	cairo_save(cr);
	double bl = x + 0.5, bt = y + 0.5, bw = w - 1, bh = h - 3;
	const double shadow[3][2] = {{2.5, 40}, {1.5, 60}, {0.8, 80}};
	for (int i = 0; i < 3; i++) {
		pinched_rect(cr, bl, bt + shadow[i][0], bw, bh, 1.2, 4);
		cairo_set_source_rgba(cr, 0, 0, 0, shadow[i][1] / 255.0);
		cairo_fill(cr);
	}
	pinched_rect(cr, bl, bt, bw, bh, 1.2, 4);
	grad3(cr, bt, bt + bh, "#ffffff", 0, "#ececec", 0.5, "#d2d2d2", 1);
	cairo_fill_preserve(cr);
	cairo_set_source_rgba(cr, 0, 0, 0, 70 / 255.0);
	cairo_set_line_width(cr, 1);
	cairo_stroke(cr);
	double fl = bl + 3, ft = bt + 2.5, fw = bw - 6, fh = bh - 6;
	pinched_rect(cr, fl, ft, fw, fh, 1.6, 2.5);
	grad3(cr, ft, ft + fh, "#f4f4f4", 0, "#dcdcdc", 0.55, "#b9b9b9", 1);
	cairo_fill_preserve(cr);
	cairo_set_source_rgba(cr, 0, 0, 0, 35 / 255.0);
	cairo_set_line_width(cr, 0.8);
	cairo_stroke(cr);
	cairo_set_source_rgba(cr, 1, 1, 1, 200 / 255.0);
	cairo_set_line_width(cr, 1);
	cairo_move_to(cr, fl + 2, ft + fh + 1.5);
	cairo_line_to(cr, fl + fw - 2, ft + fh + 1.5);
	cairo_stroke(cr);
	cairo_restore(cr);
}

static PangoLayout *label(cairo_t *cr, const char *text) {
	PangoLayout *l = pango_cairo_create_layout(cr);
	PangoFontDescription *fd = pango_font_description_new();
	pango_font_description_set_family(fd, font_family);
	pango_font_description_set_size(fd, 9 * PANGO_SCALE);
	pango_layout_set_font_description(l, fd);
	pango_font_description_free(fd);
	pango_layout_set_text(l, text ? text : "", -1);
	return l;
}

static void rounded(cairo_t *cr, double x, double y, double w, double h, double r) {
	cairo_new_path(cr);
	cairo_arc(cr, x + w - r, y + r, r, -M_PI / 2, 0);
	cairo_arc(cr, x + w - r, y + h - r, r, 0, M_PI / 2);
	cairo_arc(cr, x + r, y + h - r, r, M_PI / 2, M_PI);
	cairo_arc(cr, x + r, y + r, r, M_PI, 3 * M_PI / 2);
	cairo_close_path(cr);
}

// The ChatMixOsd widget: a 1px-bordered card (radius 12, margins 18/10),
// the channels label, the bar, the right label.
static void osd_paint(cairo_t *cr, int W, int H, osd_state *s) {
	cairo_set_operator(cr, CAIRO_OPERATOR_SOURCE);
	cairo_set_source_rgba(cr, 0, 0, 0, 0);
	cairo_paint(cr);
	cairo_set_operator(cr, CAIRO_OPERATOR_OVER);

	rounded(cr, 0.5, 0.5, W - 1, H - 1, 12);
	set_rgb(cr, s->bg);
	cairo_fill_preserve(cr);
	set_rgb(cr, s->border);
	cairo_set_line_width(cr, 1);
	cairo_stroke(cr);

	int x0 = 1 + 18, x1 = W - 1 - 18, top = 1 + 10, h = H - 2 - 20;
	PangoLayout *ll = label(cr, s->left_label), *rl = label(cr, s->right_label);
	int lw, lh, rw, rh;
	pango_layout_get_pixel_size(ll, &lw, &lh);
	pango_layout_get_pixel_size(rl, &rw, &rh);
	set_rgb(cr, s->text);
	cairo_move_to(cr, x0, top + (h - lh) / 2);
	pango_cairo_show_layout(cr, ll);
	cairo_move_to(cr, x1 - rw, top + (h - rh) / 2);
	pango_cairo_show_layout(cr, rl);
	g_object_unref(ll);
	g_object_unref(rl);

	// The slider.
	double sx = x0 + lw + 10, sw = (x1 - rw - 10) - sx, sy = top, sh = h;
	if (sw < CAP_W)
		sw = CAP_W;
	double gy = sy + floor((sh - 6) / 2);
	int span = (int)sw - CAP_W;
	int v = s->value < 0 ? 0 : (s->value > 100 ? 100 : s->value);
	int hx = (int)floor(span * v / 100.0 + 0.5);
	double hcx = sx + hx + 12.5;
	double hcy = sy + floor((sh - CAP_H) / 2) + 11.5;

	rounded(cr, sx, gy, sw, 6, 3);
	if (s->fill) {
		set_rgb(cr, s->chat);
		cairo_fill(cr);
		rounded(cr, sx, gy, hcx - 0.5 - sx, 6, 3);
		set_rgb(cr, s->left[0]);
		cairo_fill(cr);
	} else {
		// chatmix_bar_track_css: the channel colours in equal hard-edged
		// bands over the left half, Chat over the right half.
		cairo_pattern_t *p = cairo_pattern_create_linear(sx, 0, sx + sw, 0);
		int n = s->ncolors > 0 ? s->ncolors : 1;
		for (int i = 0; i < n; i++) {
			const double *c = s->ncolors > 0 ? s->left[i] : (double[]){1, 1, 1};
			double a = 0.5 * i / n, b = 0.5 * (i + 1) / n - 1e-4;
			cairo_pattern_add_color_stop_rgb(p, a, c[0], c[1], c[2]);
			cairo_pattern_add_color_stop_rgb(p, b > a ? b : a, c[0], c[1], c[2]);
		}
		cairo_pattern_add_color_stop_rgb(p, 0.5, s->chat[0], s->chat[1], s->chat[2]);
		cairo_pattern_add_color_stop_rgb(p, 1.0, s->chat[0], s->chat[1], s->chat[2]);
		cairo_set_source(cr, p);
		cairo_fill(cr);
		cairo_pattern_destroy(p);
	}
	if (s->tick) {
		double cx = sx + floor(sw / 2), cy = sy + floor(sh / 2);
		cairo_set_source_rgb(cr, 1, 1, 1);
		cairo_set_line_width(cr, 2);
		cairo_move_to(cr, cx, cy - 9);
		cairo_line_to(cr, cx, cy + 9);
		cairo_stroke(cr);
	}
	paint_cap(cr, hcx - CAP_W / 2.0, hcy - CAP_H / 2.0, CAP_W, CAP_H);
}

static int osd_height(void) { return 1 + 10 + (CAP_H + 4) + 10 + 1; }

static gboolean on_draw(GtkWidget *w, cairo_t *cr, gpointer _) {
	osd_paint(cr, gtk_widget_get_allocated_width(w), gtk_widget_get_allocated_height(w), &cur);
	return TRUE;
}

static void on_realize(GtkWidget *w, gpointer _) {
	cairo_region_t *empty = cairo_region_create();
	gdk_window_input_shape_combine_region(gtk_widget_get_window(w), empty, 0, 0);
	cairo_region_destroy(empty);
}

static gboolean hide_cb(gpointer _) {
	hide_id = 0;
	if (backend == 3)
		wlosd_hide();
	if (win)
		gtk_widget_hide(win);
	return FALSE;
}

static int font_loaded;

static void load_font(void) {
	if (font_loaded)
		return;
	font_loaded = 1;
	GtkSettings *gs = gtk_settings_get_default();
	if (gs) {
		gchar *f = NULL;
		g_object_get(gs, "gtk-font-name", &f, NULL);
		if (f) {
			PangoFontDescription *fd = pango_font_description_from_string(f);
			const char *fam = pango_font_description_get_family(fd);
			if (fam && *fam)
				g_strlcpy(font_family, fam, sizeof font_family);
			pango_font_description_free(fd);
			g_free(f);
		}
	}
}

static void wl_paint(cairo_t *cr, int w, int h, void *_) { osd_paint(cr, w, h, &cur); }

static void build(void) {
	load_font();
	int b = osd_backend();
	win = gtk_window_new(b == 1 ? GTK_WINDOW_POPUP : GTK_WINDOW_TOPLEVEL);
	gtk_window_set_title(GTK_WINDOW(win), "ChatMix");
	gtk_window_set_decorated(GTK_WINDOW(win), FALSE);
	gtk_window_set_keep_above(GTK_WINDOW(win), TRUE);
	gtk_window_set_accept_focus(GTK_WINDOW(win), FALSE);
	gtk_window_set_focus_on_map(GTK_WINDOW(win), FALSE);
	gtk_window_set_skip_taskbar_hint(GTK_WINDOW(win), TRUE);
	gtk_window_set_skip_pager_hint(GTK_WINDOW(win), TRUE);
	gtk_window_set_type_hint(GTK_WINDOW(win), GDK_WINDOW_TYPE_HINT_TOOLTIP);
	gtk_window_set_resizable(GTK_WINDOW(win), FALSE);
	gtk_widget_set_size_request(win, OSD_WIDTH, osd_height());
	gtk_widget_set_app_paintable(win, TRUE);
	GdkScreen *scr = gtk_widget_get_screen(win);
	GdkVisual *vis = gdk_screen_get_rgba_visual(scr);
	if (vis)
		gtk_widget_set_visual(win, vis);
	g_signal_connect(win, "draw", G_CALLBACK(on_draw), NULL);
	g_signal_connect(win, "realize", G_CALLBACK(on_realize), NULL);
	if (b == 2) {
		ls_init(GTK_WINDOW(win));
		ls_layer(GTK_WINDOW(win), 3); // GTK_LAYER_SHELL_LAYER_OVERLAY
		ls_anchor(GTK_WINDOW(win), 3, TRUE); // GTK_LAYER_SHELL_EDGE_BOTTOM
		ls_margin(GTK_WINDOW(win), 3, OSD_BOTTOM_MARGIN);
		if (ls_kbd)
			ls_kbd(GTK_WINDOW(win), 0); // NONE
	}
}

// _place_x11: centred at the bottom of the work area of the screen with the
// pointer, above the panel.
static void place_x11(void) {
	GdkDisplay *d = gdk_display_get_default();
	GdkSeat *seat = gdk_display_get_default_seat(d);
	int px = 0, py = 0;
	GdkMonitor *m = NULL;
	if (seat) {
		gdk_device_get_position(gdk_seat_get_pointer(seat), NULL, &px, &py);
		m = gdk_display_get_monitor_at_point(d, px, py);
	}
	if (!m)
		m = gdk_display_get_primary_monitor(d);
	if (!m)
		return;
	GdkRectangle a;
	gdk_monitor_get_workarea(m, &a);
	gtk_window_move(GTK_WINDOW(win), a.x + (a.width - OSD_WIDTH) / 2,
	                (a.y + a.height - 1) - osd_height() - OSD_BOTTOM_MARGIN);
}

// _can_show: someone in one of ASM's own windows is already looking.
static int app_window_active(void) {
	GList *l = gtk_window_list_toplevels();
	int active = 0;
	for (GList *i = l; i; i = i->next)
		if (i->data != win && gtk_window_is_active(GTK_WINDOW(i->data)))
			active = 1;
	g_list_free(l);
	return active;
}

static gboolean pop_cb(gpointer _) {
	g_mutex_lock(&mu);
	g_free(cur.left_label);
	g_free(cur.right_label);
	cur = pending;
	cur.left_label = g_strdup(pending.left_label);
	cur.right_label = g_strdup(pending.right_label);
	g_mutex_unlock(&mu);
	if (app_window_active())
		return FALSE;
	if (osd_backend() == 3) {
		load_font();
		if (!wlosd_show(OSD_WIDTH, osd_height(), OSD_BOTTOM_MARGIN, wl_paint, NULL))
			return FALSE;
		if (hide_id)
			g_source_remove(hide_id);
		hide_id = g_timeout_add(OSD_HIDE_DELAY_MS, hide_cb, NULL);
		return FALSE;
	}
	if (!win)
		build();
	if (osd_backend() == 1)
		place_x11();
	gtk_widget_queue_draw(win);
	gtk_widget_show(win);
	if (hide_id)
		g_source_remove(hide_id);
	hide_id = g_timeout_add(OSD_HIDE_DELAY_MS, hide_cb, NULL);
	return FALSE;
}

static void osd_set(int value, int tick, int fill, int ncolors, const double *left, const double *chat,
                    const double *text, const double *bg, const double *border, const char *ll, const char *rl) {
	g_mutex_lock(&mu);
	pending.value = value;
	pending.tick = tick;
	pending.fill = fill;
	pending.ncolors = ncolors > 3 ? 3 : ncolors;
	memcpy(pending.left, left, sizeof pending.left);
	memcpy(pending.chat, chat, sizeof pending.chat);
	memcpy(pending.text, text, sizeof pending.text);
	memcpy(pending.bg, bg, sizeof pending.bg);
	memcpy(pending.border, border, sizeof pending.border);
	g_free(pending.left_label);
	g_free(pending.right_label);
	pending.left_label = g_strdup(ll);
	pending.right_label = g_strdup(rl);
	g_mutex_unlock(&mu);
	g_idle_add(pop_cb, NULL);
}

// Offscreen render for tests: state s painted into an ARGB32 buffer.
static void osd_render(int value, int tick, int fill, int ncolors, const double *left, const double *chat,
                       const double *text, const double *bg, const double *border, const char *ll,
                       const char *rl, const char *family, unsigned char *out, int W, int H) {
	osd_state s = {0};
	s.value = value; s.tick = tick; s.fill = fill; s.ncolors = ncolors > 3 ? 3 : ncolors;
	memcpy(s.left, left, sizeof s.left);
	memcpy(s.chat, chat, sizeof s.chat);
	memcpy(s.text, text, sizeof s.text);
	memcpy(s.bg, bg, sizeof s.bg);
	memcpy(s.border, border, sizeof s.border);
	s.left_label = (char *)ll;
	s.right_label = (char *)rl;
	g_strlcpy(font_family, family, sizeof font_family);
	cairo_surface_t *img = cairo_image_surface_create(CAIRO_FORMAT_ARGB32, W, H);
	cairo_t *cr = cairo_create(img);
	osd_paint(cr, W, H, &s);
	cairo_destroy(cr);
	cairo_surface_flush(img);
	int stride = cairo_image_surface_get_stride(img);
	for (int r = 0; r < H; r++)
		memcpy(out + r * W * 4, cairo_image_surface_get_data(img) + r * stride, W * 4);
	cairo_surface_destroy(img);
}
*/
import "C"

import (
	"image"
	"image/color"
	"unsafe"
)

// Size of the OSD window.
const (
	Width  = 440
	Height = 1 + 10 + 28 + 10 + 1
)

// Backend says how this session can show the OSD: BackendNone (Wayland
// with no layer-shell), BackendX11 (the window places itself) or
// BackendLayerShell. Needs GTK initialised.
func Backend() int { return int(C.osd_backend()) }

const (
	BackendNone       = 0
	BackendX11        = 1
	BackendLayerShell = 2
	// BackendWaylandLayer: zwlr_layer_shell_v1 over libwayland-client,
	// when libgtk-layer-shell is not installed.
	BackendWaylandLayer = 3
)

func rgb(c [3]float64) [3]C.double {
	return [3]C.double{C.double(c[0]), C.double(c[1]), C.double(c[2])}
}

type cstate struct {
	left                     [3][3]C.double
	chat, text, bg, border   [3]C.double
	ll, rl                   *C.char
	value, tick, fill, ncols C.int
}

func toC(st Style, value int) *cstate {
	cs := &cstate{value: C.int(value), ncols: C.int(len(st.LeftColors))}
	for i, c := range st.LeftColors {
		if i < 3 {
			cs.left[i] = rgb(hexRGB(c))
		}
	}
	cs.chat, cs.text, cs.bg, cs.border = rgb(hexRGB(st.ChatColor)), rgb(hexRGB(st.TextColor)), rgb(hexRGB(st.BgColor)), rgb(hexRGB(st.BorderColor))
	if st.Fill {
		cs.fill = 1
	} else if st.Tick {
		cs.tick = 1
	}
	cs.ll, cs.rl = C.CString(st.LeftLabel), C.CString(st.RightLabel)
	return cs
}

func (cs *cstate) free() { C.free(unsafe.Pointer(cs.ll)); C.free(unsafe.Pointer(cs.rl)) }

// pop shows the window with st at value, from any goroutine (GTK work runs
// on the main loop); the window hides itself 1.5 s after the last pop.
func pop(st Style, value int) {
	cs := toC(st, value)
	defer cs.free()
	C.osd_set(cs.value, cs.tick, cs.fill, cs.ncols, &cs.left[0][0], &cs.chat[0], &cs.text[0], &cs.bg[0], &cs.border[0], cs.ll, cs.rl)
}

// Render paints the OSD offscreen (tests, previews).
func Render(st Style, value int, family string) *image.NRGBA {
	cs := toC(st, value)
	defer cs.free()
	fam := C.CString(family)
	defer C.free(unsafe.Pointer(fam))
	buf := make([]byte, Width*Height*4)
	C.osd_render(cs.value, cs.tick, cs.fill, cs.ncols, &cs.left[0][0], &cs.chat[0], &cs.text[0], &cs.bg[0], &cs.border[0],
		cs.ll, cs.rl, fam, (*C.uchar)(unsafe.Pointer(&buf[0])), Width, Height)
	img := image.NewNRGBA(image.Rect(0, 0, Width, Height))
	for i := 0; i < Width*Height; i++ {
		b, g, r, a := buf[i*4], buf[i*4+1], buf[i*4+2], buf[i*4+3]
		c := color.NRGBA{A: a}
		if a > 0 {
			c.R, c.G, c.B = uint8(int(r)*255/int(a)), uint8(int(g)*255/int(a)), uint8(int(b)*255/int(a))
		}
		img.SetNRGBA(i%Width, i/Width, c)
	}
	return img
}
