package clips

// The xdg-desktop-portal ScreenCast client (clip_capture.ScreenCastPortal)
// and the restore-token file, over godbus.

import (
	"encoding/json"
	"fmt"
	"log/slog"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"time"

	"github.com/godbus/dbus/v5"

	"github.com/loteran/arctis-sound-manager/go/internal/pyfmt"
)

const (
	portalName   = "org.freedesktop.portal.Desktop"
	portalPath   = dbus.ObjectPath("/org/freedesktop/portal/desktop")
	screencastIf = "org.freedesktop.portal.ScreenCast"
	requestIf    = "org.freedesktop.portal.Request"
	sessionIf    = "org.freedesktop.portal.Session"
)

// ConfigDir is ~/.config/arctis_manager (Path.home(), not XDG_CONFIG_HOME).
func ConfigDir() string { return filepath.Join(Home(), ".config", "arctis_manager") }

// TokenFile is the screencast restore-token file.
func TokenFile() string { return filepath.Join(ConfigDir(), "clip_screencast_token.json") }

// ── the shared bus connection and its signal dispatch ───────────────────────

type portalBus struct {
	conn    *dbus.Conn
	mu      sync.Mutex
	waiters map[dbus.ObjectPath]chan []any
	subs    map[int]func(*dbus.Signal)
	nextSub int
}

var (
	busOnce sync.Once
	theBus  *portalBus
	busErr  error
)

// ConnectBus is the session bus connection the portals are reached over.
// A variable so tests never touch the real session.
var ConnectBus = func() (*dbus.Conn, error) { return dbus.ConnectSessionBus() }

func getBus() (*portalBus, error) {
	busOnce.Do(func() {
		c, err := ConnectBus()
		if err != nil {
			busErr = err
			return
		}
		b := &portalBus{conn: c, waiters: map[dbus.ObjectPath]chan []any{}, subs: map[int]func(*dbus.Signal){}}
		ch := make(chan *dbus.Signal, 64)
		c.Signal(ch)
		go func() {
			for sig := range ch {
				b.mu.Lock()
				if sig.Name == requestIf+".Response" {
					if w, ok := b.waiters[sig.Path]; ok {
						delete(b.waiters, sig.Path)
						select {
						case w <- sig.Body:
						default:
						}
					}
				}
				var fns []func(*dbus.Signal)
				for _, fn := range b.subs {
					fns = append(fns, fn)
				}
				b.mu.Unlock()
				for _, fn := range fns {
					fn(sig)
				}
			}
		}()
		theBus = b
	})
	return theBus, busErr
}

func (b *portalBus) unique() string {
	names := b.conn.Names()
	if len(names) == 0 {
		return ""
	}
	return strings.ReplaceAll(strings.TrimPrefix(names[0], ":"), ".", "_")
}

func (b *portalBus) subscribe(fn func(*dbus.Signal), opts ...dbus.MatchOption) (int, error) {
	if err := b.conn.AddMatchSignal(opts...); err != nil {
		return 0, err
	}
	b.mu.Lock()
	defer b.mu.Unlock()
	b.nextSub++
	b.subs[b.nextSub] = fn
	return b.nextSub, nil
}

func (b *portalBus) unsubscribe(id int, opts ...dbus.MatchOption) {
	b.mu.Lock()
	delete(b.subs, id)
	b.mu.Unlock()
	_ = b.conn.RemoveMatchSignal(opts...)
}

// request calls a portal method that answers through a Request object and
// waits for its Response (timeout 0: wait for ever). Returns the results.
func (b *portalBus) request(iface, method, token string, timeout time.Duration, args ...any) (map[string]dbus.Variant, error) {
	reqPath := dbus.ObjectPath("/org/freedesktop/portal/desktop/request/" + b.unique() + "/" + token)
	match := []dbus.MatchOption{dbus.WithMatchInterface(requestIf), dbus.WithMatchMember("Response"), dbus.WithMatchObjectPath(reqPath)}
	if err := b.conn.AddMatchSignal(match...); err != nil {
		return nil, err
	}
	defer b.conn.RemoveMatchSignal(match...)
	w := make(chan []any, 1)
	b.mu.Lock()
	b.waiters[reqPath] = w
	b.mu.Unlock()
	defer func() {
		b.mu.Lock()
		delete(b.waiters, reqPath)
		b.mu.Unlock()
	}()
	if err := b.conn.Object(portalName, portalPath).Call(iface+"."+method, 0, args...).Err; err != nil {
		return nil, err
	}
	var timer <-chan time.Time
	if timeout > 0 {
		t := time.NewTimer(timeout)
		defer t.Stop()
		timer = t.C
	}
	select {
	case body := <-w:
		if len(body) != 2 {
			return nil, fmt.Errorf("%s: malformed portal response", method)
		}
		code, _ := body[0].(uint32)
		results, _ := body[1].(map[string]dbus.Variant)
		if code != 0 {
			cancelled := ""
			if code == 1 {
				cancelled = " (cancelled)"
			}
			return nil, &portalCode{fmt.Sprintf("%s: portal returned %d%s", method, code, cancelled)}
		}
		return results, nil
	case <-timer:
		return nil, &Unavailable{fmt.Sprintf("%s: no answer from the portal in %ds (picker dismissed?)", method, PortalResponseTimeoutS)}
	}
}

type portalCode struct{ msg string }

func (e *portalCode) Error() string { return e.msg }

// ScreencastPortalAvailable asks whether this desktop's portal implements
// ScreenCast (reads its version property; opens no session).
var ScreencastPortalAvailable = func() bool {
	b, err := getBus()
	if err != nil {
		slog.Info("no ScreenCast portal on this desktop — using X11 capture", "err", err)
		return false
	}
	call := b.conn.Object(portalName, portalPath).Go("org.freedesktop.DBus.Properties.Get", 0, make(chan *dbus.Call, 1), screencastIf, "version")
	select {
	case <-call.Done:
	case <-time.After(2 * time.Second):
		slog.Info("no ScreenCast portal on this desktop — using X11 capture", "err", "timeout")
		return false
	}
	if call.Err != nil {
		slog.Info("no ScreenCast portal on this desktop — using X11 capture", "err", call.Err)
		return false
	}
	return true
}

// ScreenCastPortal is one portal session; keep it for as long as the
// stream is used, and Close it when the capture is over.
type ScreenCastPortal struct {
	bus     *portalBus
	Session dbus.ObjectPath
	closed  bool
	token   int
	sub     int
	subOpts []dbus.MatchOption
	fd      int
	mu      sync.Mutex
}

// NewScreenCastPortal connects to the session bus.
func NewScreenCastPortal() (*ScreenCastPortal, error) {
	b, err := getBus()
	if err != nil {
		return nil, &Unavailable{"no session bus: " + err.Error()}
	}
	return &ScreenCastPortal{bus: b, fd: -1}, nil
}

// Closed is whether the portal said the session ended (or we closed it).
func (p *ScreenCastPortal) Closed() bool {
	p.mu.Lock()
	defer p.mu.Unlock()
	return p.closed
}

func (p *ScreenCastPortal) call(method string, args ...any) (map[string]dbus.Variant, error) {
	p.token++
	token := fmt.Sprintf("asm_clip_%d_%d", os.Getpid(), p.token)
	opts := args[len(args)-1].(map[string]dbus.Variant)
	opts["handle_token"] = dbus.MakeVariant(token)
	return p.bus.request(screencastIf, method, token, PortalResponseTimeoutS*time.Second, args...)
}

// Open handshakes through to a live stream: (pipewire fd, node id).
func (p *ScreenCastPortal) Open(window bool, game string) (int, uint32, error) {
	res, err := p.call("CreateSession", map[string]dbus.Variant{
		"session_handle_token": dbus.MakeVariant(fmt.Sprintf("asm_clip_%d", os.Getpid()))})
	if err != nil {
		return -1, 0, err
	}
	var handle string
	if v, ok := res["session_handle"]; ok {
		switch x := v.Value().(type) {
		case string:
			handle = x
		case dbus.ObjectPath:
			handle = string(x)
		}
	}
	p.Session = dbus.ObjectPath(handle)
	p.subOpts = []dbus.MatchOption{dbus.WithMatchInterface(sessionIf), dbus.WithMatchMember("Closed"), dbus.WithMatchObjectPath(p.Session)}
	p.sub, _ = p.bus.subscribe(func(sig *dbus.Signal) {
		if sig.Name == sessionIf+".Closed" && sig.Path == p.Session {
			p.mu.Lock()
			p.closed = true
			p.mu.Unlock()
		}
	}, p.subOpts...)

	types := uint32(1 | 2)
	if window {
		types = 2
	}
	sel := map[string]dbus.Variant{
		"types":        dbus.MakeVariant(types),
		"multiple":     dbus.MakeVariant(false),
		"cursor_mode":  dbus.MakeVariant(uint32(2)),
		"persist_mode": dbus.MakeVariant(uint32(2)),
	}
	if saved := LoadToken(window, game); saved != "" {
		sel["restore_token"] = dbus.MakeVariant(saved)
	}
	if _, err := p.call("SelectSources", p.Session, sel); err != nil {
		return -1, 0, err
	}
	res, err = p.call("Start", p.Session, "", map[string]dbus.Variant{})
	if err != nil {
		return -1, 0, err
	}
	if v, ok := res["restore_token"]; ok {
		if tok, _ := v.Value().(string); tok != "" {
			SaveToken(tok, window, game)
		}
	}
	node, ok := firstStream(res)
	if !ok {
		return -1, 0, &Unavailable{"portal returned no stream"}
	}
	var fd dbus.UnixFD
	err = p.bus.conn.Object(portalName, portalPath).Call(screencastIf+".OpenPipeWireRemote", 0,
		p.Session, map[string]dbus.Variant{}).Store(&fd)
	if err != nil {
		return -1, 0, err
	}
	p.fd = int(fd)
	return int(fd), node, nil
}

func firstStream(res map[string]dbus.Variant) (uint32, bool) {
	v, ok := res["streams"]
	if !ok {
		return 0, false
	}
	switch s := v.Value().(type) {
	case [][]any:
		if len(s) > 0 && len(s[0]) > 0 {
			n, ok := s[0][0].(uint32)
			return n, ok
		}
	case []any:
		if len(s) > 0 {
			if st, ok := s[0].([]any); ok && len(st) > 0 {
				n, ok := st[0].(uint32)
				return n, ok
			}
		}
	}
	return 0, false
}

// Close closes the session on the bus. Never fails.
func (p *ScreenCastPortal) Close() {
	if p.Session == "" {
		return
	}
	if p.sub != 0 {
		p.bus.unsubscribe(p.sub, p.subOpts...)
		p.sub = 0
	}
	if err := p.bus.conn.Object(portalName, p.Session).Call(sessionIf+".Close", 0).Err; err != nil {
		slog.Debug("could not close the screencast session", "err", err)
	}
	if p.fd >= 0 {
		_ = closeFD(p.fd)
		p.fd = -1
	}
	p.Session = ""
	p.mu.Lock()
	p.closed = true
	p.mu.Unlock()
}

// ── the token file ──────────────────────────────────────────────────────────

// Forget drops the saved choice, so the next Open asks the picker again.
func Forget() {
	_ = os.Remove(TokenFile())
}

type tokenFile struct {
	restore any
	games   pyfmt.Obj
}

// readTokens is _read_tokens: the file, or nil when written for the other kind.
func readTokens(window bool) *tokenFile {
	raw, err := os.ReadFile(TokenFile())
	if err != nil {
		return nil
	}
	var top any
	if json.Unmarshal(raw, &top) != nil {
		return nil
	}
	m, ok := top.(map[string]any)
	if !ok {
		return nil
	}
	w, has := m["window"]
	if !has || pyfmt.Truthy(w) != window {
		return nil
	}
	tf := &tokenFile{restore: m["restore_token"]}
	if g, ok := m["games"].(map[string]any); ok && len(g) > 0 {
		keys, vals, err := orderedKeys(raw, "games")
		if err == nil {
			for i, k := range keys {
				var v any
				_ = json.Unmarshal(vals[i], &v)
				tf.games.Set(k, v)
			}
		}
	}
	return tf
}

// LoadToken is the saved token for (window, game), "" when there is none.
func LoadToken(window bool, game string) string {
	tf := readTokens(window)
	if tf == nil {
		return ""
	}
	if game != "" {
		if v, ok := tf.games.Get(game); ok {
			s, _ := v.(string)
			return s
		}
		if len(tf.games) > 0 {
			return ""
		}
	}
	s, _ := tf.restore.(string)
	return s
}

// SaveToken persists token for (window, game).
func SaveToken(token string, window bool, game string) {
	tf := readTokens(window)
	var games pyfmt.Obj
	if tf != nil {
		games = tf.games.Clone()
	}
	if game != "" {
		games.Set(game, token)
	}
	if games == nil {
		games = pyfmt.Obj{}
	}
	body := pyfmt.Dumps(pyfmt.Obj{{Key: "restore_token", Value: token}, {Key: "window", Value: window}, {Key: "games", Value: games}})
	if err := os.MkdirAll(ConfigDir(), 0o777); err == nil {
		err = os.WriteFile(TokenFile(), []byte(body), 0o666)
		if err == nil {
			return
		}
		slog.Warn("could not persist the screencast token", "err", err)
		return
	} else {
		slog.Warn("could not persist the screencast token", "err", err)
	}
}
