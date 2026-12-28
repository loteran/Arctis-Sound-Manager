package app

import (
	"errors"
	"net"
	"os"
	"path/filepath"
	"syscall"
	"time"
)

// The single-instance socket of scripts/gui.py: QLocalServer named
// "ArctisManagerGui", i.e. a Unix socket at $TMPDIR/ArctisManagerGui. A
// launch writes one command — "show", "alive", "url:<link>" or "restart" —
// and the running instance answers "ok" once it has read it. The Python
// and Go GUIs speak it alike, so either finds the other.

// ServerName is runtime_staleness.GUI_SERVER_NAME.
const ServerName = "ArctisManagerGui"

// Commands.
const (
	CmdShow    = "show"
	CmdAlive   = "alive"
	CmdRestart = "restart" // GUI_RESTART_COMMAND
	URLPrefix  = "url:"
)

// SocketPath is gui_socket_path(): QDir::tempPath() / tempfile.gettempdir().
func SocketPath() string { return filepath.Join(os.TempDir(), ServerName) }

// HandOff is hand_off_to_running_instance: true when an instance took the
// message (the caller must then exit).
func HandOff(msg string, replyTimeout time.Duration) bool {
	c, err := net.DialTimeout("unix", SocketPath(), 1500*time.Millisecond)
	if err != nil {
		return false
	}
	defer c.Close()
	_ = c.SetWriteDeadline(time.Now().Add(time.Second))
	_, _ = c.Write([]byte(msg))
	_ = c.SetReadDeadline(time.Now().Add(replyTimeout))
	buf := make([]byte, 16)
	_, _ = c.Read(buf)
	return true
}

// RequestRestart is request_gui_restart(): "restart" to the running GUI;
// false when nothing listens.
func RequestRestart(timeout time.Duration) bool {
	c, err := net.DialTimeout("unix", SocketPath(), timeout)
	if err != nil {
		return false
	}
	defer c.Close()
	_ = c.SetDeadline(time.Now().Add(timeout))
	if _, err := c.Write([]byte(CmdRestart)); err != nil {
		return false
	}
	buf := make([]byte, 16)
	_, _ = c.Read(buf)
	return true
}

// Listener is the claimed socket.
type Listener struct {
	ln *net.UnixListener
}

// Claim is claim_instance_server: listen first; when refused, ask whoever
// is there (nil, nil: another instance took msg, exit); only then treat the
// file as stale and take it over.
func Claim(msg string) (*Listener, error) {
	listen := func() (*net.UnixListener, error) {
		return net.ListenUnix("unix", &net.UnixAddr{Name: SocketPath(), Net: "unix"})
	}
	ln, err := listen()
	if err == nil {
		return &Listener{ln}, nil
	}
	if !errors.Is(err, syscall.EADDRINUSE) {
		return nil, err
	}
	if HandOff(msg, 5*time.Second) {
		return nil, nil
	}
	_ = os.Remove(SocketPath())
	ln, err = listen()
	if err != nil {
		return nil, err
	}
	return &Listener{ln}, nil
}

// Serve answers connections: read the command (300 ms), reply "ok",
// close, then hand the command to handle.
func (l *Listener) Serve(handle func(cmd string)) {
	for {
		c, err := l.ln.Accept()
		if err != nil {
			return
		}
		_ = c.SetReadDeadline(time.Now().Add(300 * time.Millisecond))
		buf := make([]byte, 64<<10)
		n, _ := c.Read(buf)
		_ = c.SetWriteDeadline(time.Now().Add(300 * time.Millisecond))
		_, _ = c.Write([]byte("ok"))
		c.Close()
		handle(string(buf[:n]))
	}
}

// Close stops listening and removes the socket (QLocalServer::removeServer).
func (l *Listener) Close() {
	if l != nil && l.ln != nil {
		l.ln.Close()
	}
}
