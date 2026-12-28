// The OSD as a wlr-layer-shell surface, driven directly over libwayland-client:
// for Wayland sessions without libgtk-layer-shell (KDE ships LayerShellQt,
// which the Python OSD used, but not the GTK one). Same placement as the
// Python LayerShellQt path: overlay layer, anchored to the bottom edge only
// (centred, above the panel's exclusive zone), 24 px bottom margin, no
// keyboard interactivity, empty input region; the compositor picks the
// output (the active one on KWin, like setWantsToBeOnActiveScreen).
//
// One private connection, dispatched from the GLib main loop: every call
// here runs on the GTK main thread (pop_cb / hide_cb), except wlosd_probe,
// which runs before the connection is shared with the loop.
#define _GNU_SOURCE
#include <errno.h>
#include <math.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <unistd.h>
#include <cairo.h>
#include <glib-unix.h>
#include <wayland-client.h>
#include "wlr-layer-shell-client.h"
#include "viewporter-client.h"
#include "fractional-scale-v1-client.h"
#include "wl.h"

#define MAX_OUTPUTS 16

static struct wl_display *dpy;
static struct wl_registry *reg;
static struct wl_compositor *comp;
static uint32_t comp_ver;
static struct wl_shm *shm;
static struct zwlr_layer_shell_v1 *shell;
static struct wp_viewporter *viewporter;
static struct wp_fractional_scale_manager_v1 *frac_mgr;
static struct {
	struct wl_output *o;
	uint32_t name;
	int scale;
} outputs[MAX_OUTPUTS];
static int noutputs;
static guint fd_source;
static int dead;

// The surface while shown.
static struct wl_surface *surf;
static struct zwlr_layer_surface_v1 *lsurf;
static struct wp_viewport *viewport;
static struct wp_fractional_scale_v1 *frac;
static int configured;
static int int_scale = 1;     // wl_output scale of the output we are on
static int frac_scale120;     // preferred fractional scale ×120 (0 = none)
static wlosd_paint_fn paint_fn;
static void *paint_data;
static int width, height;

typedef struct {
	struct wl_buffer *b;
	void *data;
	size_t size;
	int w, h, busy;
} buf_t;
static buf_t bufs[2];

// ── registry ──
static void out_geometry(void *d, struct wl_output *o, int32_t x, int32_t y, int32_t pw, int32_t ph, int32_t sp,
                         const char *mk, const char *md, int32_t t) {}
static void out_mode(void *d, struct wl_output *o, uint32_t f, int32_t w, int32_t h, int32_t r) {}
static void out_done(void *d, struct wl_output *o) {}
static void out_scale(void *d, struct wl_output *o, int32_t s) {
	for (int i = 0; i < noutputs; i++)
		if (outputs[i].o == o)
			outputs[i].scale = s > 0 ? s : 1;
}
static const struct wl_output_listener out_l = {out_geometry, out_mode, out_done, out_scale};

static void reg_global(void *d, struct wl_registry *r, uint32_t name, const char *iface, uint32_t ver) {
	if (!strcmp(iface, wl_compositor_interface.name)) {
		comp_ver = ver < 4 ? ver : 4;
		comp = wl_registry_bind(r, name, &wl_compositor_interface, comp_ver);
	} else if (!strcmp(iface, wl_shm_interface.name)) {
		shm = wl_registry_bind(r, name, &wl_shm_interface, 1);
	} else if (!strcmp(iface, zwlr_layer_shell_v1_interface.name)) {
		shell = wl_registry_bind(r, name, &zwlr_layer_shell_v1_interface, ver < 3 ? ver : 3);
	} else if (!strcmp(iface, wp_viewporter_interface.name)) {
		viewporter = wl_registry_bind(r, name, &wp_viewporter_interface, 1);
	} else if (!strcmp(iface, wp_fractional_scale_manager_v1_interface.name)) {
		frac_mgr = wl_registry_bind(r, name, &wp_fractional_scale_manager_v1_interface, 1);
	} else if (!strcmp(iface, wl_output_interface.name) && noutputs < MAX_OUTPUTS && ver >= 2) {
		outputs[noutputs].o = wl_registry_bind(r, name, &wl_output_interface, 2);
		outputs[noutputs].name = name;
		outputs[noutputs].scale = 1;
		wl_output_add_listener(outputs[noutputs].o, &out_l, NULL);
		noutputs++;
	}
}
static void reg_remove(void *d, struct wl_registry *r, uint32_t name) {
	for (int i = 0; i < noutputs; i++)
		if (outputs[i].name == name) {
			wl_output_destroy(outputs[i].o);
			outputs[i] = outputs[--noutputs];
			return;
		}
}
static const struct wl_registry_listener reg_l = {reg_global, reg_remove};

static void disconnect(void) {
	if (fd_source)
		g_source_remove(fd_source);
	fd_source = 0;
	if (dpy)
		wl_display_disconnect(dpy);
	dpy = NULL;
	comp = NULL; shm = NULL; shell = NULL; viewporter = NULL; frac_mgr = NULL;
	noutputs = 0;
	surf = NULL; lsurf = NULL; viewport = NULL; frac = NULL;
	memset(bufs, 0, sizeof bufs);
}

int wlosd_probe(void) {
	if (dpy)
		return 1;
	dpy = wl_display_connect(NULL);
	if (!dpy)
		return 0;
	reg = wl_display_get_registry(dpy);
	wl_registry_add_listener(reg, &reg_l, NULL);
	if (wl_display_roundtrip(dpy) < 0 || wl_display_roundtrip(dpy) < 0 || !comp || !shm || !shell) {
		disconnect();
		return 0;
	}
	return 1;
}

static gboolean on_fd(gint fd, GIOCondition c, gpointer _) {
	if ((c & (G_IO_ERR | G_IO_HUP)) || wl_display_dispatch(dpy) < 0) {
		dead = 1;
		fd_source = 0;
		wl_display_disconnect(dpy);
		dpy = NULL;
		surf = NULL; lsurf = NULL; viewport = NULL; frac = NULL;
		memset(bufs, 0, sizeof bufs);
		return G_SOURCE_REMOVE;
	}
	return G_SOURCE_CONTINUE;
}

static void flush(void) {
	if (!dpy)
		return;
	if (!fd_source)
		fd_source = g_unix_fd_add(wl_display_get_fd(dpy), G_IO_IN | G_IO_ERR | G_IO_HUP, on_fd, NULL);
	wl_display_flush(dpy);
}

// ── buffers ──
static void buf_release(void *d, struct wl_buffer *b) { ((buf_t *)d)->busy = 0; }
static const struct wl_buffer_listener buf_l = {buf_release};

static void buf_free(buf_t *b) {
	if (b->b)
		wl_buffer_destroy(b->b);
	if (b->data)
		munmap(b->data, b->size);
	memset(b, 0, sizeof *b);
}

static buf_t *buf_get(int w, int h) {
	buf_t *b = NULL;
	for (int i = 0; i < 2; i++)
		if (!bufs[i].busy) {
			b = &bufs[i];
			break;
		}
	if (!b)
		return NULL;
	if (b->b && b->w == w && b->h == h)
		return b;
	buf_free(b);
	int stride = w * 4;
	size_t size = (size_t)stride * h;
	int fd = memfd_create("asm-osd", MFD_CLOEXEC);
	if (fd < 0)
		return NULL;
	if (ftruncate(fd, size) < 0) {
		close(fd);
		return NULL;
	}
	void *data = mmap(NULL, size, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
	if (data == MAP_FAILED) {
		close(fd);
		return NULL;
	}
	struct wl_shm_pool *pool = wl_shm_create_pool(shm, fd, size);
	b->b = wl_shm_pool_create_buffer(pool, 0, w, h, stride, WL_SHM_FORMAT_ARGB8888);
	wl_shm_pool_destroy(pool);
	close(fd);
	b->data = data;
	b->size = size;
	b->w = w;
	b->h = h;
	wl_buffer_add_listener(b->b, &buf_l, b);
	return b;
}

// ── drawing ──
static void draw(void) {
	if (!surf || !configured || !paint_fn)
		return;
	double scale = frac_scale120 && viewport ? frac_scale120 / 120.0 : int_scale;
	int bw = (int)lround(width * scale), bh = (int)lround(height * scale);
	buf_t *b = buf_get(bw, bh);
	if (!b)
		return; // both in use: the next release/pop draws again
	cairo_surface_t *img = cairo_image_surface_create_for_data(b->data, CAIRO_FORMAT_ARGB32, bw, bh, bw * 4);
	cairo_t *cr = cairo_create(img);
	cairo_scale(cr, (double)bw / width, (double)bh / height);
	paint_fn(cr, width, height, paint_data);
	cairo_destroy(cr);
	cairo_surface_flush(img);
	cairo_surface_destroy(img);
	if (viewport) {
		wl_surface_set_buffer_scale(surf, 1);
		wp_viewport_set_destination(viewport, width, height);
	} else {
		wl_surface_set_buffer_scale(surf, int_scale);
	}
	wl_surface_attach(surf, b->b, 0, 0);
	if (comp_ver >= 4)
		wl_surface_damage_buffer(surf, 0, 0, bw, bh);
	else
		wl_surface_damage(surf, 0, 0, width, height);
	b->busy = 1;
	wl_surface_commit(surf);
}

static void surf_enter(void *d, struct wl_surface *s, struct wl_output *o) {
	for (int i = 0; i < noutputs; i++)
		if (outputs[i].o == o && outputs[i].scale != int_scale) {
			int_scale = outputs[i].scale;
			if (!viewport)
				draw();
		}
}
static void surf_leave(void *d, struct wl_surface *s, struct wl_output *o) {}
static const struct wl_surface_listener surf_l = {surf_enter, surf_leave};

static void frac_preferred(void *d, struct wp_fractional_scale_v1 *f, uint32_t s120) {
	if ((int)s120 != frac_scale120) {
		frac_scale120 = s120;
		draw();
	}
}
static const struct wp_fractional_scale_v1_listener frac_l = {frac_preferred};

static void ls_configure(void *d, struct zwlr_layer_surface_v1 *l, uint32_t serial, uint32_t w, uint32_t h) {
	zwlr_layer_surface_v1_ack_configure(l, serial);
	configured = 1;
	draw();
}
static void ls_closed(void *d, struct zwlr_layer_surface_v1 *l) { wlosd_hide(); }
static const struct zwlr_layer_surface_v1_listener ls_l = {ls_configure, ls_closed};

int wlosd_show(int w, int h, int bottom_margin, wlosd_paint_fn fn, void *data) {
	if (dead || !dpy)
		return 0;
	paint_fn = fn;
	paint_data = data;
	width = w;
	height = h;
	if (!surf) {
		surf = wl_compositor_create_surface(comp);
		wl_surface_add_listener(surf, &surf_l, NULL);
		// Input-transparent (Qt::WindowTransparentForInput).
		struct wl_region *empty = wl_compositor_create_region(comp);
		wl_surface_set_input_region(surf, empty);
		wl_region_destroy(empty);
		if (viewporter && frac_mgr) {
			viewport = wp_viewporter_get_viewport(viewporter, surf);
			frac = wp_fractional_scale_manager_v1_get_fractional_scale(frac_mgr, surf);
			wp_fractional_scale_v1_add_listener(frac, &frac_l, NULL);
		}
		lsurf = zwlr_layer_shell_v1_get_layer_surface(shell, surf, NULL, ZWLR_LAYER_SHELL_V1_LAYER_OVERLAY,
		                                             "arctis-chatmix-osd");
		zwlr_layer_surface_v1_add_listener(lsurf, &ls_l, NULL);
		zwlr_layer_surface_v1_set_size(lsurf, w, h);
		zwlr_layer_surface_v1_set_anchor(lsurf, ZWLR_LAYER_SURFACE_V1_ANCHOR_BOTTOM);
		zwlr_layer_surface_v1_set_margin(lsurf, 0, 0, bottom_margin, 0);
		zwlr_layer_surface_v1_set_keyboard_interactivity(lsurf, 0);
		configured = 0;
		wl_surface_commit(surf);
	} else {
		draw();
	}
	flush();
	return 1;
}

void wlosd_hide(void) {
	if (!dpy)
		return;
	if (lsurf)
		zwlr_layer_surface_v1_destroy(lsurf);
	if (frac)
		wp_fractional_scale_v1_destroy(frac);
	if (viewport)
		wp_viewport_destroy(viewport);
	if (surf)
		wl_surface_destroy(surf);
	lsurf = NULL; frac = NULL; viewport = NULL; surf = NULL;
	configured = 0;
	frac_scale120 = 0;
	for (int i = 0; i < 2; i++)
		buf_free(&bufs[i]);
	flush();
}

int wlosd_visible(void) { return surf != NULL; }
