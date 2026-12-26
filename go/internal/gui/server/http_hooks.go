package server

// Extra HTTP paths and start-up work registered by page files from init().
// Start mounts them with one call: s.MountHooks(mux).

import (
	"net/http"
	"sync"
	"sync/atomic"
)

var (
	hookMu     sync.Mutex
	httpHooks  []httpHook
	startHooks []func(*Server)
	// hooksMounted is set once Start has mounted the hooks, so a page can
	// tell whether its HTTP paths are being served.
	hooksMounted atomic.Bool
)

type httpHook struct {
	pattern string
	handler http.Handler
}

// HandleHTTP registers an extra path on the GUI server (call from init()).
// It is served behind the same token check as the API.
func HandleHTTP(pattern string, h http.Handler) {
	hookMu.Lock()
	defer hookMu.Unlock()
	httpHooks = append(httpHooks, httpHook{pattern, h})
}

// OnStart registers work to run (in its own goroutine) once the server is
// listening (call from init()).
func OnStart(fn func(*Server)) {
	hookMu.Lock()
	defer hookMu.Unlock()
	startHooks = append(startHooks, fn)
}

// MountHooks mounts the registered paths on mux and runs the start hooks.
func (s *Server) MountHooks(mux *http.ServeMux) {
	hookMu.Lock()
	hh := append([]httpHook(nil), httpHooks...)
	sh := make([]func(*Server), len(startHooks))
	copy(sh, startHooks)
	hookMu.Unlock()
	for _, h := range hh {
		mux.Handle(h.pattern, h.handler)
	}
	hooksMounted.Store(true)
	for _, fn := range sh {
		go fn(s)
	}
}

// HooksMounted reports whether MountHooks has run.
func HooksMounted() bool { return hooksMounted.Load() }
