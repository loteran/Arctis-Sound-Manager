package app

/*
#cgo pkg-config: gtk+-3.0 webkit2gtk-4.1
#include <stdlib.h>
int asm_gtk_init(void);
int asm_win_built(void);
void asm_win_build(const char *uri, const char *origin, const char *title, const char *icon, int w, int h, int minw, int minh);
void asm_win_present(const char *token);
void asm_win_hide(void);
int asm_win_visible(void);
int asm_any_active(void);
void asm_wake(void);
void asm_main(void);
void asm_quit(void);
void asm_set_close_quits(int);
*/
import "C"

import (
	"runtime"
	"sync"
	"unsafe"
)

var (
	queueMu sync.Mutex
	queue   []func()
)

//export goDrain
func goDrain() {
	queueMu.Lock()
	q := queue
	queue = nil
	queueMu.Unlock()
	for _, f := range q {
		f()
	}
}

// onMain runs fn on the GTK main loop (from any goroutine).
func onMain(fn func()) {
	queueMu.Lock()
	queue = append(queue, fn)
	queueMu.Unlock()
	C.asm_wake()
}

// onMainWait is onMain, waiting for fn to have run.
func onMainWait(fn func()) {
	done := make(chan struct{})
	onMain(func() { fn(); close(done) })
	<-done
}

// WindowOptions are main_app._build_window's.
type WindowOptions struct {
	URI, Origin, Title, Icon string
	Width, Height            int
	MinWidth, MinHeight      int
}

func gtkInit() bool {
	runtime.LockOSThread()
	return C.asm_gtk_init() != 0
}

func gtkMain() { C.asm_main() }

// window drives the main window; every method is goroutine-safe.
type window struct {
	opts WindowOptions
	mu   sync.Mutex
	// building: _building_main_app.
	built bool
}

// ensure is _ensure_main_app: build it (hidden) once.
func (w *window) ensure() {
	onMainWait(func() {
		if C.asm_win_built() != 0 {
			return
		}
		cs := func(s string) *C.char { return C.CString(s) }
		u, o, t, i := cs(w.opts.URI), cs(w.opts.Origin), cs(w.opts.Title), cs(w.opts.Icon)
		C.asm_win_build(u, o, t, i, C.int(w.opts.Width), C.int(w.opts.Height), C.int(w.opts.MinWidth), C.int(w.opts.MinHeight))
		for _, p := range []*C.char{u, o, t, i} {
			C.free(unsafe.Pointer(p))
		}
	})
	w.mu.Lock()
	w.built = true
	w.mu.Unlock()
}

func (w *window) isBuilt() bool {
	w.mu.Lock()
	defer w.mu.Unlock()
	return w.built
}

// open is open_main_window: build if needed, show, raise, activate.
func (w *window) open(token string) {
	w.ensure()
	onMain(func() {
		t := C.CString(token)
		C.asm_win_present(t)
		C.free(unsafe.Pointer(t))
	})
}

func (w *window) hide() { onMain(func() { C.asm_win_hide() }) }

// anyActive is QApplication.activeWindow() is not None.
func anyActive() bool {
	var r bool
	onMainWait(func() { r = C.asm_any_active() != 0 })
	return r
}

func quitMain() { onMain(func() { C.asm_quit() }) }

func closeQuits(b bool) {
	v := C.int(0)
	if b {
		v = 1
	}
	C.asm_set_close_quits(v)
}
