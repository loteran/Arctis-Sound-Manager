package session

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"sort"
	"strings"
	"sync"
	"time"

	"github.com/godbus/dbus/v5"
	"github.com/loteran/arctis-sound-manager/go/internal/pyfmt"
)

// Timings from desktop_session.py.
const (
	CallTimeout      = 2 * time.Second
	ReconnectBackoff = 30 * time.Second
)

const (
	mprisPrefix   = "org.mpris.MediaPlayer2."
	mprisPath     = "/org/mpris/MediaPlayer2"
	mprisPlayer   = "org.mpris.MediaPlayer2.Player"
	propsIface    = "org.freedesktop.DBus.Properties"
	login1        = "org.freedesktop.login1"
	login1Session = "org.freedesktop.login1.Session"
)

// Bus selects the session or the system bus.
type Bus int

const (
	SessionBus Bus = iota
	SystemBus
)

func (b Bus) String() string {
	if b == SystemBus {
		return "system"
	}
	return "session"
}

// Caller makes one raw D-Bus method call. It returns (nil, nil) when there
// is no answer to use — the bus is unavailable (in reconnect backoff) or the
// reply is an error — and an error only for what Python would raise
// (timeout, broken connection), which aborts the whole query. The body must
// be unpacked: no dbus.Variant, object paths as strings, structs as []any.
type Caller interface {
	Call(ctx context.Context, bus Bus, dest, path, iface, member string, args ...any) ([]any, error)
}

// DesktopSession is desktop_session.DesktopSession: blocking queries, each
// bounded by CallTimeout, answering "nothing playing" / "not away" on any
// failure.
type DesktopSession struct {
	caller      Caller
	log         *slog.Logger
	mu          sync.Mutex
	sessionPath *string
}

// New returns a session querying through caller (NewDBusCaller for the real
// buses).
func New(caller Caller, log *slog.Logger) *DesktopSession {
	if log == nil {
		log = slog.Default()
	}
	return &DesktopSession{caller: caller, log: log}
}

// NowPlaying is now_playing(): "Artist - Title" of the first playing MPRIS
// player (bus names sorted), or "".
func (d *DesktopSession) NowPlaying() string {
	ctx, cancel := context.WithTimeout(context.Background(), CallTimeout)
	defer cancel()
	s, err := d.nowPlaying(ctx)
	if err != nil {
		d.log.Debug(fmt.Sprintf("Desktop session query failed: %v", err))
		return ""
	}
	return s
}

// UserAway is user_away(): the graphical session is locked or idle
// (logind), or the screensaver is active.
func (d *DesktopSession) UserAway() bool {
	ctx, cancel := context.WithTimeout(context.Background(), CallTimeout)
	defer cancel()
	away, err := d.userAway(ctx)
	if err != nil {
		d.log.Debug(fmt.Sprintf("Desktop session query failed: %v", err))
		return false
	}
	return away
}

// Close releases the caller if it holds connections.
func (d *DesktopSession) Close() {
	if c, ok := d.caller.(interface{ Close() }); ok {
		c.Close()
	}
}

var errAttr = errors.New("unexpected D-Bus value type")

func (d *DesktopSession) getProp(ctx context.Context, bus Bus, dest, path, iface, prop string) (any, error) {
	body, err := d.caller.Call(ctx, bus, dest, path, propsIface, "Get", iface, prop)
	if err != nil || len(body) == 0 {
		return nil, err
	}
	return Unpack(body[0]), nil
}

func (d *DesktopSession) nowPlaying(ctx context.Context) (string, error) {
	body, err := d.caller.Call(ctx, SessionBus, "org.freedesktop.DBus", "/org/freedesktop/DBus",
		"org.freedesktop.DBus", "ListNames")
	if err != nil || len(body) == 0 {
		return "", err
	}
	var players []string
	for _, n := range asList(Unpack(body[0])) {
		if s, ok := n.(string); ok && strings.HasPrefix(s, mprisPrefix) {
			players = append(players, s)
		}
	}
	sort.Strings(players)
	for _, name := range players {
		status, err := d.getProp(ctx, SessionBus, name, mprisPath, mprisPlayer, "PlaybackStatus")
		if err != nil {
			return "", err
		}
		if status != "Playing" {
			continue
		}
		md, err := d.getProp(ctx, SessionBus, name, mprisPath, mprisPlayer, "Metadata")
		if err != nil {
			return "", err
		}
		var meta map[string]any
		if pyfmt.Truthy(md) {
			m, ok := md.(map[string]any)
			if !ok {
				return "", errAttr
			}
			meta = m
		}
		if text := FormatNowPlaying(meta); text != "" {
			return text, nil
		}
	}
	return "", nil
}

func (d *DesktopSession) graphicalSessionPath(ctx context.Context) (*string, error) {
	d.mu.Lock()
	cached := d.sessionPath
	d.mu.Unlock()
	if cached != nil {
		return cached, nil
	}
	display, err := d.getProp(ctx, SystemBus, login1, "/org/freedesktop/login1/user/self",
		"org.freedesktop.login1.User", "Display")
	if err != nil {
		return nil, err
	}
	if l, ok := display.([]any); ok && len(l) == 2 {
		if p, ok := l[1].(string); ok && p != "/" {
			d.mu.Lock()
			d.sessionPath = &p
			d.mu.Unlock()
			return &p, nil
		}
	}
	return nil, nil
}

func (d *DesktopSession) userAway(ctx context.Context) (bool, error) {
	path, err := d.graphicalSessionPath(ctx)
	if err != nil {
		return false, err
	}
	if path != nil {
		for _, hint := range []string{"LockedHint", "IdleHint"} {
			v, err := d.getProp(ctx, SystemBus, login1, *path, login1Session, hint)
			if err != nil {
				return false, err
			}
			if v == nil {
				d.mu.Lock()
				d.sessionPath = nil
				d.mu.Unlock()
				break
			}
			if pyfmt.Truthy(v) {
				return true, nil
			}
		}
	}
	body, err := d.caller.Call(ctx, SessionBus, "org.freedesktop.ScreenSaver", "/org/freedesktop/ScreenSaver",
		"org.freedesktop.ScreenSaver", "GetActive")
	if err != nil {
		return false, err
	}
	return len(body) > 0 && pyfmt.Truthy(Unpack(body[0])), nil
}

func asList(v any) []any {
	switch x := v.(type) {
	case []any:
		return x
	case []string:
		out := make([]any, len(x))
		for i, s := range x {
			out[i] = s
		}
		return out
	}
	return nil
}

// pyStr is str(v) for D-Bus/JSON-shaped values.
func pyStr(v any) string {
	switch x := v.(type) {
	case string:
		return x
	case nil, bool, float64, json.Number, []any, []string, map[string]any:
		return pyfmt.Repr(x)
	}
	return fmt.Sprint(v)
}

// FormatNowPlaying is format_now_playing: "Artist - Title", the title
// alone, or "" when untitled. metadata is unpacked (see Unpack).
func FormatNowPlaying(metadata map[string]any) string {
	t := metadata["xesam:title"]
	if !pyfmt.Truthy(t) {
		t = ""
	}
	title := pyfmt.Strip(pyStr(t))
	if title == "" {
		return ""
	}
	a := metadata["xesam:artist"]
	if !pyfmt.Truthy(a) {
		a = ""
	}
	var artist string
	if l := asList(a); l != nil {
		var parts []string
		for _, x := range l {
			if pyfmt.Truthy(x) {
				parts = append(parts, pyStr(x))
			}
		}
		artist = strings.Join(parts, ", ")
	} else {
		artist = pyStr(a)
	}
	artist = pyfmt.Strip(artist)
	if artist != "" {
		return artist + " - " + title
	}
	return title
}

// Unpack strips dbus.Variants recursively (dicts and lists too), turns
// object paths into strings and integer types into int.
func Unpack(v any) any {
	switch x := v.(type) {
	case dbus.Variant:
		return Unpack(x.Value())
	case dbus.ObjectPath:
		return string(x)
	case map[string]dbus.Variant:
		m := make(map[string]any, len(x))
		for k, e := range x {
			m[k] = Unpack(e)
		}
		return m
	case map[string]any:
		m := make(map[string]any, len(x))
		for k, e := range x {
			m[k] = Unpack(e)
		}
		return m
	case []any:
		out := make([]any, len(x))
		for i, e := range x {
			out[i] = Unpack(e)
		}
		return out
	case []string:
		return asList(x)
	case []dbus.Variant:
		out := make([]any, len(x))
		for i, e := range x {
			out[i] = Unpack(e)
		}
		return out
	case []dbus.ObjectPath:
		out := make([]any, len(x))
		for i, e := range x {
			out[i] = string(e)
		}
		return out
	case int32:
		return int(x)
	case uint32:
		return int(x)
	case int64:
		return int(x)
	case uint64:
		return int(x)
	case int16:
		return int(x)
	case uint16:
		return int(x)
	case byte:
		return int(x)
	}
	return v
}

// DBusCaller is the real Caller: one lazily connected connection per bus,
// with a ReconnectBackoff after a failed connect.
type DBusCaller struct {
	Log         *slog.Logger
	Mono        func() time.Time
	mu          sync.Mutex
	conns       map[Bus]*dbus.Conn
	nextConnect map[Bus]time.Time
}

// NewDBusCaller returns a Caller on the real session and system buses.
func NewDBusCaller(log *slog.Logger) *DBusCaller {
	if log == nil {
		log = slog.Default()
	}
	return &DBusCaller{Log: log, Mono: time.Now, conns: map[Bus]*dbus.Conn{}, nextConnect: map[Bus]time.Time{}}
}

func (c *DBusCaller) bus(b Bus) *dbus.Conn {
	c.mu.Lock()
	defer c.mu.Unlock()
	if conn := c.conns[b]; conn != nil && conn.Connected() {
		return conn
	}
	if c.Mono().Before(c.nextConnect[b]) {
		return nil
	}
	var conn *dbus.Conn
	var err error
	if b == SystemBus {
		conn, err = dbus.ConnectSystemBus()
	} else {
		conn, err = dbus.ConnectSessionBus()
	}
	if err != nil {
		c.nextConnect[b] = c.Mono().Add(ReconnectBackoff)
		c.Log.Info(fmt.Sprintf("Desktop session: %s bus unavailable (%v)", b, err))
		c.conns[b] = nil
		return nil
	}
	c.conns[b] = conn
	return conn
}

// Call implements Caller.
func (c *DBusCaller) Call(ctx context.Context, b Bus, dest, path, iface, member string, args ...any) ([]any, error) {
	conn := c.bus(b)
	if conn == nil {
		return nil, nil
	}
	call := conn.Object(dest, dbus.ObjectPath(path)).CallWithContext(ctx, iface+"."+member, 0, args...)
	if call.Err != nil {
		var de dbus.Error
		var dep *dbus.Error
		if errors.As(call.Err, &de) || errors.As(call.Err, &dep) {
			return nil, nil // an error reply: no answer
		}
		return nil, call.Err
	}
	out := make([]any, len(call.Body))
	for i, e := range call.Body {
		out[i] = Unpack(e)
	}
	return out, nil
}

// Close disconnects every bus.
func (c *DBusCaller) Close() {
	c.mu.Lock()
	defer c.mu.Unlock()
	for b, conn := range c.conns {
		if conn != nil {
			conn.Close()
		}
		delete(c.conns, b)
	}
}
