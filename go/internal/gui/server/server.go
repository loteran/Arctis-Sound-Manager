// Package server is the GUI backend: it serves the HTML/JS front end to the
// WebKit window over 127.0.0.1 and answers its API calls. Pages register
// their own calls with Handle from their own files (api_<page>.go).
package server

import (
	"crypto/rand"
	"embed"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"io/fs"
	"log/slog"
	"net"
	"net/http"
	"sort"
	"strings"
	"sync"
	"time"
)

// Handler answers one API call: args is the JSON the page sent.
type Handler func(s *Server, args json.RawMessage) (any, error)

var (
	regMu    sync.Mutex
	handlers = map[string]Handler{}
)

// Handle registers an API call (call from init()).
func Handle(name string, fn Handler) {
	regMu.Lock()
	defer regMu.Unlock()
	if _, dup := handlers[name]; dup {
		panic("gui/server: duplicate handler " + name)
	}
	handlers[name] = fn
}

// Names lists the registered calls (sorted).
func Names() []string {
	regMu.Lock()
	defer regMu.Unlock()
	out := make([]string, 0, len(handlers))
	for k := range handlers {
		out = append(out, k)
	}
	sort.Strings(out)
	return out
}

// Server is one GUI backend.
type Server struct {
	Log   *slog.Logger
	Token string
	Addr  string
	// State is shared, typed per page by the page's own code.
	State sync.Map

	web fs.FS
	hub hub
}

// New builds a server for the embedded front end.
func New(log *slog.Logger, web embed.FS) *Server {
	b := make([]byte, 16)
	_, _ = rand.Read(b)
	sub, err := fs.Sub(web, "web")
	if err != nil {
		panic(err)
	}
	return &Server{Log: log, Token: hex.EncodeToString(b), web: sub, hub: hub{subs: map[chan event]bool{}}}
}

// Start listens on 127.0.0.1 (random port) and returns the URL to open.
func (s *Server) Start() (string, error) {
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		return "", err
	}
	s.Addr = ln.Addr().String()
	mux := http.NewServeMux()
	mux.HandleFunc("/api/", s.api)
	mux.HandleFunc("/events", s.events)
	s.StaticDirs(mux)
	s.MountHooks(mux)
	mux.Handle("/", http.FileServer(http.FS(s.web)))
	go func() {
		srv := &http.Server{Handler: s.auth(mux), ReadHeaderTimeout: 10 * time.Second}
		if err := srv.Serve(ln); err != nil {
			s.Log.Error("gui server stopped", "err", err)
		}
	}()
	return fmt.Sprintf("http://%s/?t=%s", s.Addr, s.Token), nil
}

// Origin is the URL prefix the window may navigate within.
func (s *Server) Origin() string { return "http://" + s.Addr + "/" }

// auth: the token arrives once in the URL and lives on as a cookie, so
// nothing else on this machine can drive the backend.
func (s *Server) auth(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Query().Get("t") == s.Token {
			http.SetCookie(w, &http.Cookie{Name: "asm", Value: s.Token, Path: "/", HttpOnly: true, SameSite: http.SameSiteStrictMode})
			next.ServeHTTP(w, r)
			return
		}
		if c, err := r.Cookie("asm"); err == nil && c.Value == s.Token {
			next.ServeHTTP(w, r)
			return
		}
		http.Error(w, "forbidden", http.StatusForbidden)
	})
}

type apiReply struct {
	OK     bool   `json:"ok"`
	Result any    `json:"result,omitempty"`
	Error  string `json:"error,omitempty"`
}

func (s *Server) api(w http.ResponseWriter, r *http.Request) {
	name := strings.TrimPrefix(r.URL.Path, "/api/")
	regMu.Lock()
	fn := handlers[name]
	regMu.Unlock()
	w.Header().Set("Content-Type", "application/json")
	if fn == nil {
		w.WriteHeader(http.StatusNotFound)
		json.NewEncoder(w).Encode(apiReply{Error: "unknown call " + name})
		return
	}
	var args json.RawMessage
	if r.Method == http.MethodPost {
		dec := json.NewDecoder(http.MaxBytesReader(w, r.Body, 64<<20))
		if err := dec.Decode(&args); err != nil && err.Error() != "EOF" {
			json.NewEncoder(w).Encode(apiReply{Error: "bad arguments: " + err.Error()})
			return
		}
	}
	res, err := fn(s, args)
	if err != nil {
		json.NewEncoder(w).Encode(apiReply{Error: err.Error()})
		return
	}
	json.NewEncoder(w).Encode(apiReply{OK: true, Result: res})
}

// ── server-sent events ─────────────────────────────────────────────────────

type event struct {
	name string
	data []byte
}

type hub struct {
	mu   sync.Mutex
	subs map[chan event]bool
}

// Publish sends an event (JSON-encoded data) to every open page.
func (s *Server) Publish(name string, data any) {
	b, err := json.Marshal(data)
	if err != nil {
		return
	}
	s.hub.mu.Lock()
	defer s.hub.mu.Unlock()
	for c := range s.hub.subs {
		select {
		case c <- event{name, b}:
		default: // a stalled page drops events rather than blocking us
		}
	}
}

func (s *Server) events(w http.ResponseWriter, r *http.Request) {
	fl, ok := w.(http.Flusher)
	if !ok {
		http.Error(w, "no streaming", http.StatusInternalServerError)
		return
	}
	w.Header().Set("Content-Type", "text/event-stream")
	w.Header().Set("Cache-Control", "no-cache")
	c := make(chan event, 64)
	s.hub.mu.Lock()
	s.hub.subs[c] = true
	s.hub.mu.Unlock()
	defer func() {
		s.hub.mu.Lock()
		delete(s.hub.subs, c)
		s.hub.mu.Unlock()
	}()
	fmt.Fprint(w, ": hello\n\n")
	fl.Flush()
	ping := time.NewTicker(20 * time.Second)
	defer ping.Stop()
	for {
		select {
		case <-r.Context().Done():
			return
		case <-ping.C:
			fmt.Fprint(w, ": ping\n\n")
			fl.Flush()
		case e := <-c:
			fmt.Fprintf(w, "event: %s\ndata: %s\n\n", e.name, e.data)
			fl.Flush()
		}
	}
}
