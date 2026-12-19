// The OSD's own wlr-layer-shell client (wl.c).
// The *-client.h / *-protocol.c files beside it are wayland-scanner output
// (client-header / private-code) for wlr-layer-shell-unstable-v1 (wlr-protocols),
// viewporter and fractional-scale-v1 (wayland-protocols); in the layer-shell
// one the xdg_popup type (get_popup, never sent) is NULL, so GTK's xdg-shell
// symbols are not needed.
#ifndef ASM_OSD_WL_H
#define ASM_OSD_WL_H
#include <cairo.h>

typedef void (*wlosd_paint_fn)(cairo_t *cr, int w, int h, void *data);

// wlosd_probe connects and checks for wl_compositor, wl_shm and
// zwlr_layer_shell_v1; 1 when the OSD can be shown that way.
int wlosd_probe(void);
// wlosd_show maps (or repaints) the bar; fn paints it in logical pixels.
int wlosd_show(int w, int h, int bottom_margin, wlosd_paint_fn fn, void *data);
void wlosd_hide(void);
int wlosd_visible(void);
#endif
