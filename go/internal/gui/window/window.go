// Package window shows the GUI in a native GTK3 + WebKitGTK 4.1 window.
package window

/*
#cgo pkg-config: gtk+-3.0 webkit2gtk-4.1
#include <stdlib.h>
#include <gtk/gtk.h>
#include <webkit2/webkit2.h>

static GtkWidget *win;
static WebKitWebView *view;

static gboolean on_decide_policy(WebKitWebView *v, WebKitPolicyDecision *d,
                                 WebKitPolicyDecisionType t, gpointer origin) {
	if (t != WEBKIT_POLICY_DECISION_TYPE_NAVIGATION_ACTION &&
	    t != WEBKIT_POLICY_DECISION_TYPE_NEW_WINDOW_ACTION)
		return FALSE;
	WebKitNavigationAction *a = webkit_navigation_policy_decision_get_navigation_action(
		WEBKIT_NAVIGATION_POLICY_DECISION(d));
	const char *uri = webkit_uri_request_get_uri(webkit_navigation_action_get_request(a));
	if (uri && g_str_has_prefix(uri, (const char *)origin))
		return FALSE;
	// External link: hand it to the desktop, never navigate the app away.
	if (uri)
		g_app_info_launch_default_for_uri(uri, NULL, NULL);
	webkit_policy_decision_ignore(d);
	return TRUE;
}

static void asm_window_open(const char *uri, const char *origin, const char *title,
                            const char *icon, int w, int h, int minw, int minh) {
	gtk_init(NULL, NULL);
	win = gtk_window_new(GTK_WINDOW_TOPLEVEL);
	gtk_window_set_title(GTK_WINDOW(win), title);
	gtk_window_set_default_size(GTK_WINDOW(win), w, h);
	GdkGeometry g = { .min_width = minw, .min_height = minh };
	gtk_window_set_geometry_hints(GTK_WINDOW(win), NULL, &g, GDK_HINT_MIN_SIZE);
	if (icon && *icon)
		gtk_window_set_icon_from_file(GTK_WINDOW(win), icon, NULL);
	view = WEBKIT_WEB_VIEW(webkit_web_view_new());
	WebKitSettings *s = webkit_web_view_get_settings(view);
	webkit_settings_set_enable_developer_extras(s, getenv("ASM_GUI_DEVTOOLS") != NULL);
	g_signal_connect(view, "decide-policy", G_CALLBACK(on_decide_policy), g_strdup(origin));
	gtk_container_add(GTK_CONTAINER(win), GTK_WIDGET(view));
	g_signal_connect(win, "destroy", G_CALLBACK(gtk_main_quit), NULL);
	webkit_web_view_load_uri(view, uri);
	gtk_widget_show_all(win);
}

static gboolean present_cb(gpointer _) { if (win) gtk_window_present(GTK_WINDOW(win)); return FALSE; }
static gboolean hide_cb(gpointer _) { if (win) gtk_widget_hide(win); return FALSE; }
static gboolean quit_cb(gpointer _) { gtk_main_quit(); return FALSE; }
static void asm_present(void) { g_idle_add(present_cb, NULL); }
static void asm_hide(void) { g_idle_add(hide_cb, NULL); }
static void asm_quit(void) { g_idle_add(quit_cb, NULL); }
static void asm_main(void) { gtk_main(); }
*/
import "C"

import (
	"runtime"
	"unsafe"
)

// Options of the main window (main_app._build_window).
type Options struct {
	URI, Origin, Title, Icon string
	Width, Height            int
	MinWidth, MinHeight      int
}

// Run opens the window and blocks in the GTK main loop until it closes.
// Must be called from the main goroutine.
func Run(o Options) {
	runtime.LockOSThread()
	cs := func(s string) *C.char { return C.CString(s) }
	u, or, t, i := cs(o.URI), cs(o.Origin), cs(o.Title), cs(o.Icon)
	defer func() {
		for _, p := range []*C.char{u, or, t, i} {
			C.free(unsafe.Pointer(p))
		}
	}()
	C.asm_window_open(u, or, t, i, C.int(o.Width), C.int(o.Height), C.int(o.MinWidth), C.int(o.MinHeight))
	C.asm_main()
}

// Present raises the window (tray click). Safe from any goroutine.
func Present() { C.asm_present() }

// Hide hides it (close-to-tray). Safe from any goroutine.
func Hide() { C.asm_hide() }

// Quit ends Run. Safe from any goroutine.
func Quit() { C.asm_quit() }
