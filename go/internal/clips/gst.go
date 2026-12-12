package clips

/*
#cgo pkg-config: gstreamer-1.0 gstreamer-app-1.0
#include <stdlib.h>
#include <string.h>
#include <stdint.h>
#include <gst/gst.h>
#include <gst/app/gstappsink.h>
#include <gst/app/gstappsrc.h>

extern GstFlowReturn goClipNewSample(GstAppSink *sink, uintptr_t handle);

static GstFlowReturn clip_new_sample(GstAppSink *sink, gpointer data) {
	return goClipNewSample(sink, (uintptr_t)data);
}

static void clip_wire_sink(GstElement *e, uintptr_t handle) {
	GstAppSinkCallbacks cb;
	memset(&cb, 0, sizeof(cb));
	cb.new_sample = clip_new_sample;
	gst_app_sink_set_callbacks(GST_APP_SINK(e), &cb, (gpointer)handle, NULL);
}

static int clip_init(void) {
	GError *err = NULL;
	if (!gst_init_check(NULL, NULL, &err)) {
		if (err) g_error_free(err);
		return 0;
	}
	return 1;
}

static int clip_have_element(const char *name) {
	GstElementFactory *f = gst_element_factory_find(name);
	if (!f) return 0;
	gst_object_unref(f);
	return 1;
}

static GstElement *clip_parse_launch(const char *desc, char **errmsg) {
	GError *err = NULL;
	GstElement *p = gst_parse_launch(desc, &err);
	if (err) {
		*errmsg = g_strdup(err->message);
		g_error_free(err);
		if (p) { gst_object_unref(p); p = NULL; }
	}
	return p;
}

static void clip_use_system_clock(GstElement *p) {
	GstClock *c = gst_system_clock_obtain();
	gst_pipeline_use_clock(GST_PIPELINE(p), c);
	gst_object_unref(c);
}

static GstElement *clip_by_name(GstElement *bin, const char *name) {
	return gst_bin_get_by_name(GST_BIN(bin), name);
}

static int clip_set_state(GstElement *e, GstState s) {
	return gst_element_set_state(e, s) != GST_STATE_CHANGE_FAILURE;
}

static gint64 clip_running_time(GstElement *p, int *ok) {
	GstClock *c = gst_element_get_clock(p);
	*ok = 0;
	if (!c) return 0;
	GstClockTime t = gst_clock_get_time(c);
	gst_object_unref(c);
	*ok = 1;
	return (gint64)(t - gst_element_get_base_time(p));
}

typedef struct {
	char *caps;
	guint8 *data;
	gsize size;
	gint64 pts;
	gint64 duration;
	int has_pts;
	int keyframe;
} ClipSample;

static int clip_pull(GstAppSink *sink, ClipSample *out, int want_caps) {
	GstSample *s = gst_app_sink_pull_sample(sink);
	if (!s) return 0;
	GstBuffer *b = gst_sample_get_buffer(s);
	if (!b) { gst_sample_unref(s); return 0; }
	out->caps = NULL;
	if (want_caps) {
		GstCaps *c = gst_sample_get_caps(s);
		if (c) out->caps = gst_caps_to_string(c);
	}
	out->has_pts = GST_BUFFER_PTS_IS_VALID(b);
	out->pts = out->has_pts ? (gint64)GST_BUFFER_PTS(b) : 0;
	out->duration = GST_BUFFER_DURATION_IS_VALID(b) ? (gint64)GST_BUFFER_DURATION(b) : 0;
	out->keyframe = !GST_BUFFER_FLAG_IS_SET(b, GST_BUFFER_FLAG_DELTA_UNIT);
	gst_buffer_extract_dup(b, 0, gst_buffer_get_size(b), (gpointer *)&out->data, &out->size);
	gst_sample_unref(s);
	return 1;
}

// One bus message, as much as the capture's watch needs.
typedef struct {
	int type;          // 0 none, 1 error, 2 warning, 3 eos
	char *src;
	char *message;
	char *debug;
} ClipMsg;

static void clip_pop(GstBus *bus, GstClockTime timeout, GstMessageType types, ClipMsg *out) {
	out->type = 0; out->src = NULL; out->message = NULL; out->debug = NULL;
	GstMessage *m = gst_bus_timed_pop_filtered(bus, timeout, types);
	if (!m) return;
	GError *err = NULL;
	gchar *dbg = NULL;
	if (GST_MESSAGE_SRC(m)) out->src = g_strdup(GST_OBJECT_NAME(GST_MESSAGE_SRC(m)));
	switch (GST_MESSAGE_TYPE(m)) {
	case GST_MESSAGE_ERROR:
		gst_message_parse_error(m, &err, &dbg); out->type = 1; break;
	case GST_MESSAGE_WARNING:
		gst_message_parse_warning(m, &err, &dbg); out->type = 2; break;
	case GST_MESSAGE_EOS:
		out->type = 3; break;
	default:
		out->type = 4; break;
	}
	if (err) { out->message = g_strdup(err->message); g_error_free(err); }
	out->debug = dbg;
	gst_message_unref(m);
}

static GstBus *clip_bus(GstElement *p) { return gst_element_get_bus(p); }

static void clip_free_msg(ClipMsg *m) { g_free(m->src); g_free(m->message); g_free(m->debug); }

// ── the clip writer ──
static GstElement *clip_make(const char *factory, const char *name) {
	return gst_element_factory_make(factory, name);
}
static void clip_set_location(GstElement *sink, const char *path) {
	g_object_set(sink, "location", path, NULL);
}
static void clip_setup_appsrc(GstElement *src, const char *caps) {
	g_object_set(src, "format", GST_FORMAT_TIME, "is-live", FALSE, NULL);
	if (caps) {
		GstCaps *c = gst_caps_from_string(caps);
		if (c) { g_object_set(src, "caps", c, NULL); gst_caps_unref(c); }
	}
}
static int clip_caps_valid(const char *caps) {
	GstCaps *c = gst_caps_from_string(caps);
	if (!c) return 0;
	gst_caps_unref(c);
	return 1;
}
static int clip_bin_add(GstElement *bin, GstElement *e) { return gst_bin_add(GST_BIN(bin), e); }
static int clip_link(GstElement *a, GstElement *b) { return gst_element_link(a, b); }
static int clip_link_request(GstElement *queue, GstElement *mux, const char *tmpl) {
	GstPad *req = gst_element_request_pad_simple(mux, tmpl);
	if (!req) return -1;
	GstPad *src = gst_element_get_static_pad(queue, "src");
	GstPadLinkReturn r = gst_pad_link(src, req);
	gst_object_unref(src);
	gst_object_unref(req);
	return r == GST_PAD_LINK_OK ? 1 : 0;
}
static int clip_push(GstElement *src, const void *data, gsize size, gint64 pts, gint64 duration, int keyframe) {
	GstBuffer *b = gst_buffer_new_memdup(data, size);
	GST_BUFFER_PTS(b) = (GstClockTime)pts;
	GST_BUFFER_DURATION(b) = (GstClockTime)duration;
	if (!keyframe) GST_BUFFER_FLAG_SET(b, GST_BUFFER_FLAG_DELTA_UNIT);
	return (int)gst_app_src_push_buffer(GST_APP_SRC(src), b);
}
static void clip_eos(GstElement *src) { gst_app_src_end_of_stream(GST_APP_SRC(src)); }
static GstElement *clip_new_pipeline(const char *name) { return gst_pipeline_new(name); }
static void clip_unref(gpointer o) { gst_object_unref(o); }
*/
import "C"

import (
	"errors"
	"runtime/cgo"
	"sync"
	"unsafe"
)

const (
	gstStateNull    = C.GST_STATE_NULL
	gstStatePlaying = C.GST_STATE_PLAYING
	clockTimeNone   = -1
)

var (
	gstOnce sync.Once
	gstOK   bool
)

// GstInit is Gst.init(None); false when GStreamer cannot start.
func GstInit() bool {
	gstOnce.Do(func() { gstOK = C.clip_init() == 1 })
	return gstOK
}

// HaveElement is Gst.ElementFactory.find(name) is not None.
func HaveElement(name string) bool {
	if !GstInit() {
		return false
	}
	cs := C.CString(name)
	defer C.free(unsafe.Pointer(cs))
	return C.clip_have_element(cs) == 1
}

type gstElem = *C.GstElement

func parseLaunch(desc string) (gstElem, error) {
	cs := C.CString(desc)
	defer C.free(unsafe.Pointer(cs))
	var msg *C.char
	p := C.clip_parse_launch(cs, &msg)
	if msg != nil {
		defer C.g_free(C.gpointer(msg))
		return nil, errors.New(C.GoString(msg))
	}
	if p == nil {
		return nil, errors.New("gst_parse_launch failed")
	}
	return p, nil
}

func byName(bin gstElem, name string) gstElem {
	cs := C.CString(name)
	defer C.free(unsafe.Pointer(cs))
	return C.clip_by_name(bin, cs)
}

func unref(e gstElem) {
	if e != nil {
		C.clip_unref(C.gpointer(e))
	}
}

// sinkTarget is what one appsink feeds.
type sinkTarget struct {
	c     *Capture
	track string
	video bool
}

//export goClipNewSample
func goClipNewSample(sink *C.GstAppSink, handle C.uintptr_t) C.GstFlowReturn {
	t := cgo.Handle(handle).Value().(*sinkTarget)
	t.c.bmu.Lock()
	_, have := t.c.caps[t.track]
	t.c.bmu.Unlock()
	var s C.ClipSample
	wantCaps := C.int(0)
	if !have {
		wantCaps = 1
	}
	if C.clip_pull(sink, &s, wantCaps) == 0 {
		return C.GST_FLOW_OK
	}
	var caps string
	if s.caps != nil {
		caps = C.GoString(s.caps)
		C.g_free(C.gpointer(s.caps))
	}
	var payload []byte
	if s.data != nil {
		payload = C.GoBytes(unsafe.Pointer(s.data), C.int(s.size))
		C.g_free(C.gpointer(s.data))
	}
	t.c.onSample(t.track, t.video, caps, int64(s.pts), int64(s.duration), s.keyframe != 0, payload)
	return C.GST_FLOW_OK
}

func wireSink(e gstElem, t *sinkTarget) cgo.Handle {
	h := cgo.NewHandle(t)
	C.clip_wire_sink(e, C.uintptr_t(h))
	return h
}

func setState(e gstElem, playing bool) bool {
	s := C.GstState(gstStateNull)
	if playing {
		s = gstStatePlaying
	}
	return C.clip_set_state(e, s) == 1
}

func runningTime(p gstElem) (int64, bool) {
	var ok C.int
	t := C.clip_running_time(p, &ok)
	return int64(t), ok == 1
}

type busMsg struct {
	kind                int // 1 error, 2 warning, 3 eos
	src, message, debug string
}

const (
	msgError   = C.GST_MESSAGE_ERROR
	msgWarning = C.GST_MESSAGE_WARNING
	msgEOS     = C.GST_MESSAGE_EOS
)

func busOf(p gstElem) *C.GstBus { return C.clip_bus(p) }

func busPop(bus *C.GstBus, timeoutNS int64, types C.GstMessageType) (busMsg, bool) {
	var m C.ClipMsg
	C.clip_pop(bus, C.GstClockTime(timeoutNS), types, &m)
	if m._type == 0 {
		return busMsg{}, false
	}
	defer C.clip_free_msg(&m)
	out := busMsg{kind: int(m._type)}
	if m.src != nil {
		out.src = C.GoString(m.src)
	}
	if m.message != nil {
		out.message = C.GoString(m.message)
	}
	if m.debug != nil {
		out.debug = C.GoString(m.debug)
	}
	return out, true
}

func unrefBus(b *C.GstBus) { C.clip_unref(C.gpointer(b)) }

func useSystemClock(p gstElem) { C.clip_use_system_clock(p) }

func makeElement(factory, name string) gstElem {
	f, n := C.CString(factory), C.CString(name)
	defer C.free(unsafe.Pointer(f))
	defer C.free(unsafe.Pointer(n))
	return C.clip_make(f, n)
}

func newPipeline(name string) gstElem {
	n := C.CString(name)
	defer C.free(unsafe.Pointer(n))
	return C.clip_new_pipeline(n)
}

func setLocation(sink gstElem, path string) {
	p := C.CString(path)
	defer C.free(unsafe.Pointer(p))
	C.clip_set_location(sink, p)
}

func setupAppsrc(src gstElem, caps string) {
	if caps == "" {
		C.clip_setup_appsrc(src, nil)
		return
	}
	c := C.CString(caps)
	defer C.free(unsafe.Pointer(c))
	C.clip_setup_appsrc(src, c)
}

func capsValid(caps string) bool {
	c := C.CString(caps)
	defer C.free(unsafe.Pointer(c))
	return C.clip_caps_valid(c) == 1
}

func binAdd(bin, e gstElem) bool { return C.clip_bin_add(bin, e) == 1 }
func link(a, b gstElem) bool     { return C.clip_link(a, b) == 1 }

func linkRequest(queue, mux gstElem, tmpl string) int {
	t := C.CString(tmpl)
	defer C.free(unsafe.Pointer(t))
	return int(C.clip_link_request(queue, mux, t))
}

func pushBuffer(src gstElem, f Frame, pts int64) int {
	var p unsafe.Pointer
	if len(f.Payload) > 0 {
		p = C.CBytes(f.Payload)
		defer C.free(p)
	}
	k := C.int(0)
	if f.Keyframe {
		k = 1
	}
	return int(C.clip_push(src, p, C.gsize(len(f.Payload)), C.gint64(pts), C.gint64(f.Duration), k))
}

func endOfStream(src gstElem) { C.clip_eos(src) }
