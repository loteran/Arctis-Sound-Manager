// The asm-gui GTK side: main loop, and the main window — the WebKit view of
// gui/window, built hidden when asked (the tray prebuilds it) and hidden on
// close rather than destroyed (setQuitOnLastWindowClosed(False): closing
// the window leaves ASM in the tray).
#include <stdlib.h>
#include <string.h>
#include <gtk/gtk.h>
#include <webkit2/webkit2.h>
#include "_cgo_export.h"

static GtkWidget *win;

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
	if (uri)
		g_app_info_launch_default_for_uri(uri, NULL, NULL);
	webkit_policy_decision_ignore(d);
	return TRUE;
}

static int close_quits;

void asm_set_close_quits(int v) { close_quits = v; }

static gboolean on_delete(GtkWidget *w, GdkEvent *e, gpointer _) {
	if (close_quits) {
		gtk_main_quit();
		return TRUE;
	}
	gtk_widget_hide(w);
	return TRUE;
}

// Dragging a clip out to a file manager or chat app. WebKitGTK keeps a
// page's text/uri-list in its private pasteboard format and only exports
// text/plain, so the drop target gets the path as text, not the file. The
// page posts the file:// URI to asmDrag instead, and GTK runs the drag
// (clip_share_dialog.py's QDrag with setUrls).
static char **drag_uris;
static GtkTargetList *drag_targets;

// The message: file:// URIs, one per line.
static void on_drag_message(WebKitUserContentManager *m, WebKitJavascriptResult *r, gpointer _) {
	char *msg = jsc_value_to_string(webkit_javascript_result_get_js_value(r));
	char **uris = g_strsplit(msg ? msg : "", "\n", -1);
	g_free(msg);
	if (!uris[0] || !*uris[0]) {
		g_strfreev(uris);
		return;
	}
	for (char **u = uris; *u; u++)
		if (!g_str_has_prefix(*u, "file://")) {
			g_strfreev(uris);
			return;
		}
	g_strfreev(drag_uris);
	drag_uris = uris;
	if (!drag_targets) {
		drag_targets = gtk_target_list_new(NULL, 0);
		gtk_target_list_add_uri_targets(drag_targets, 0);
		gtk_target_list_add_text_targets(drag_targets, 1);
	}
	gtk_drag_begin_with_coordinates(win, drag_targets, GDK_ACTION_COPY, 1, NULL, -1, -1);
}

static void on_drag_begin(GtkWidget *w, GdkDragContext *c, gpointer _) {
	gtk_drag_set_icon_name(c, "video-x-generic", 0, 0);
}

static void on_drag_data_get(GtkWidget *w, GdkDragContext *c, GtkSelectionData *d,
                             guint info, guint t, gpointer _) {
	if (!drag_uris)
		return;
	if (info == 0) {
		gtk_selection_data_set_uris(d, drag_uris);
		return;
	}
	GString *paths = g_string_new(NULL);
	for (char **u = drag_uris; *u; u++) {
		char *p = g_filename_from_uri(*u, NULL, NULL);
		if (!p)
			continue;
		if (paths->len)
			g_string_append_c(paths, '\n');
		g_string_append(paths, p);
		g_free(p);
	}
	gtk_selection_data_set_text(d, paths->str, -1);
	g_string_free(paths, TRUE);
}

int asm_gtk_init(void) {
	g_set_prgname("ArctisManager");          // the desktop entry (portals, app id)
	g_set_application_name("Arctis Sound Manager");
	return gtk_init_check(NULL, NULL);
}

int asm_win_built(void) { return win != NULL; }

void asm_win_build(const char *uri, const char *origin, const char *title, const char *icon,
                   int w, int h, int minw, int minh) {
	if (win)
		return;
	win = gtk_window_new(GTK_WINDOW_TOPLEVEL);
	gtk_window_set_title(GTK_WINDOW(win), title);
	gtk_window_set_default_size(GTK_WINDOW(win), w, h);
	GdkGeometry g = {.min_width = minw, .min_height = minh};
	gtk_window_set_geometry_hints(GTK_WINDOW(win), NULL, &g, GDK_HINT_MIN_SIZE);
	if (icon && *icon)
		gtk_window_set_icon_from_file(GTK_WINDOW(win), icon, NULL);
	WebKitWebView *view = WEBKIT_WEB_VIEW(webkit_web_view_new());
	WebKitSettings *s = webkit_web_view_get_settings(view);
	webkit_settings_set_enable_developer_extras(s, getenv("ASM_GUI_DEVTOOLS") != NULL);
	g_signal_connect(view, "decide-policy", G_CALLBACK(on_decide_policy), g_strdup(origin));
	WebKitUserContentManager *ucm = webkit_web_view_get_user_content_manager(view);
	webkit_user_content_manager_register_script_message_handler(ucm, "asmDrag");
	g_signal_connect(ucm, "script-message-received::asmDrag", G_CALLBACK(on_drag_message), NULL);
	g_signal_connect(win, "drag-begin", G_CALLBACK(on_drag_begin), NULL);
	g_signal_connect(win, "drag-data-get", G_CALLBACK(on_drag_data_get), NULL);
	gtk_container_add(GTK_CONTAINER(win), GTK_WIDGET(view));
	g_signal_connect(win, "delete-event", G_CALLBACK(on_delete), NULL);
	webkit_web_view_load_uri(view, uri);
	gtk_widget_show_all(gtk_bin_get_child(GTK_BIN(win)));
}

void asm_win_present(const char *token) {
	if (!win)
		return;
	if (token && *token)
		gtk_window_set_startup_id(GTK_WINDOW(win), token);
	gtk_widget_show(win);
	gtk_window_present(GTK_WINDOW(win));
}

void asm_win_hide(void) {
	if (win)
		gtk_widget_hide(win);
}

int asm_win_visible(void) { return win && gtk_widget_get_visible(win); }

// QApplication.activeWindow() is not None.
int asm_any_active(void) {
	GList *l = gtk_window_list_toplevels();
	int active = 0;
	for (GList *i = l; i; i = i->next)
		if (gtk_window_is_active(GTK_WINDOW(i->data)))
			active = 1;
	g_list_free(l);
	return active;
}

static gboolean drain_cb(gpointer _) {
	goDrain();
	return FALSE;
}

void asm_wake(void) { g_idle_add(drain_cb, NULL); }
void asm_main(void) { gtk_main(); }
void asm_quit(void) { gtk_main_quit(); }
