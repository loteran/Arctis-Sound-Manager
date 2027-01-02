package streamguard

import (
	"bytes"
	"context"
	"errors"
	"os"
	"os/exec"
	"strconv"
	"sync"
	"syscall"
	"time"
	"unicode/utf8"

	"github.com/loteran/arctis-sound-manager/go/internal/pw"
	"github.com/loteran/arctis-sound-manager/go/internal/pwconf"
)

// The asm-stream-guard service (scripts/stream_guard.py).

const (
	// Debounce is DEBOUNCE: quiet period after the last pw-mon output.
	Debounce = 0.08
	// SafetyIntervalActive is SAFETY_INTERVAL_ACTIVE (a capture node exists).
	SafetyIntervalActive = 5.0
	// SafetyIntervalIdle is SAFETY_INTERVAL_IDLE.
	SafetyIntervalIdle = 60.0
	// RespawnDelay is RESPAWN_DELAY.
	RespawnDelay = 2.0
	// pwTimeout is the timeout of every pw-dump / pw-link call.
	pwTimeout = 3 * time.Second
	// ExeName is the name singleton.acquire looks for.
	ExeName = "asm-stream-guard"
)

// Monitor is a running pw-mon whose stdout is only a change notification.
type Monitor interface {
	// Exited is mon.poll() is not None.
	Exited() bool
	// Wait is select([stdout], [], [], timeout) followed, when ready, by
	// _drain: ready is false on timeout; chunk is nil at EOF (or a read
	// error) and empty for a spurious wake-up (EAGAIN).
	Wait(ctx context.Context, timeout float64) (chunk []byte, ready bool)
	// Terminate is mon.terminate().
	Terminate()
}

// Guard is the service state: the config cache plus its collaborators.
type Guard struct {
	Tools      *pw.Tools // Run (pw-dump, pw-link) and Clock (monotonic, sleep)
	Log        *Logger
	ConfigPath string
	// Spawn is _spawn_monitor without the logging; nil Monitor with an error
	// is a failed start.
	Spawn func() (Monitor, error)

	cfgCached bool
	cfgMtime  int64
	cfg       GuardConfig
}

// configMtime is CONFIG_FILE.stat().st_mtime, 0 on OSError.
func (g *Guard) configMtime() int64 {
	st, err := os.Stat(g.ConfigPath)
	if err != nil {
		return 0
	}
	return st.ModTime().UnixNano()
}

// CurrentConfig is _current_config: re-read when the file's mtime changes.
func (g *Guard) CurrentConfig() (GuardConfig, error) {
	mtime := g.configMtime()
	if !g.cfgCached || g.cfgMtime != mtime {
		cfg, err := LoadConfig(g.ConfigPath, g.Log)
		if err != nil {
			return GuardConfig{}, err
		}
		g.cfgCached, g.cfgMtime, g.cfg = true, mtime, cfg
		chans := "(none)"
		if len(cfg.Channels) > 0 {
			chans = joinComma(cfg.Channels)
		}
		g.Log.Infof("Config: enabled=%s channels=%s", PyBool(cfg.Enabled), chans)
	}
	return g.cfg, nil
}

func joinComma(ss []string) string {
	var b bytes.Buffer
	for i, s := range ss {
		if i > 0 {
			b.WriteByte(',')
		}
		b.WriteString(s)
	}
	return b.String()
}

// pwDump is _pw_dump: the graph, or empty on failure.
// The error is what the Python raises on a single JSON document that is
// truthy but not an array (iterating it fails).
func (g *Guard) pwDump() (pw.Dump, error) {
	r, err := g.Tools.Run.Run(pw.Cmd{Argv: []string{"pw-dump"}, Timeout: pwTimeout})
	if err != nil {
		g.Log.Warningf("pw-dump failed: %s", err)
		return nil, nil
	}
	if !utf8.Valid(r.Stdout) {
		g.Log.Warningf("pw-dump failed: %s", "invalid UTF-8")
		return nil, nil
	}
	// A document starting with '[' is a list or a concatenation, both of
	// which ParseDump handles; only re-parse the rare other shapes.
	if t := bytes.TrimLeft(r.Stdout, " \t\r\n"); len(t) > 0 && t[0] == '[' {
		// fall through
	} else if v, err := pwconf.JSONLoads(string(r.Stdout)); err == nil {
		if _, isList := v.([]any); !isList {
			if pwconf.Truthy(v) {
				return nil, errors.New("TypeError: pw-dump output is not a list")
			}
			return nil, nil
		}
	}
	d, ok := pw.ParseDump(r.Stdout)
	if !ok {
		g.Log.Warningf("pw-dump failed: %s", "unparseable output")
		return nil, nil
	}
	return d, nil
}

// destroyLinks is _destroy_links: pw-link -d by port pair, never by id.
func (g *Guard) destroyLinks(dump pw.Dump, ids []int64) int {
	n := 0
	for _, p := range LinkPorts(dump, ids) {
		out, in := strconv.FormatInt(p[0], 10), strconv.FormatInt(p[1], 10)
		r, err := g.Tools.Run.Run(pw.Cmd{Argv: []string{"pw-link", "-d", out, in}, Timeout: pwTimeout})
		switch {
		case err != nil:
			g.Log.Debugf("destroy %s->%s raised: %s", out, in, err)
		case r.Code == 0:
			n++
		default:
			g.Log.Debugf("destroy %s->%s failed: %s", out, in, string(bytes.TrimSpace(r.Stderr)))
		}
	}
	return n
}

// ProcessTick is process_tick: (links destroyed, a capture node is
// present). An error is an exception the Python main loop catches.
func (g *Guard) ProcessTick() (int, bool, error) {
	cfg, err := g.CurrentConfig()
	if err != nil {
		return 0, false, err
	}
	if !cfg.Enabled {
		return 0, false, nil
	}
	dump, err := g.pwDump()
	if err != nil {
		return 0, false, err
	}
	if len(dump) == 0 {
		return 0, false, nil
	}
	for _, o := range dump {
		if o == nil {
			// An element that is not an object: obj.get raises in Python.
			return 0, false, errors.New("AttributeError: pw-dump element is not an object")
		}
	}
	active := CaptureNodePresent(dump)
	doomed, err := LinksToCut(dump, cfg.AllowedSinks(), nil)
	if err != nil {
		return 0, false, err
	}
	if len(doomed) == 0 {
		return 0, active, nil
	}
	for _, label := range DescribeCut(dump, doomed) {
		g.Log.Infof("Cutting from stream: %s", label)
	}
	return g.destroyLinks(dump, doomed), active, nil
}

// MentionsCaptureNode is _mentions_capture_node.
func MentionsCaptureNode(chunk []byte) bool {
	for _, n := range DefaultCaptureNodes {
		if bytes.Contains(chunk, []byte(n)) {
			return true
		}
	}
	return false
}

func (g *Guard) spawn() Monitor {
	m, err := g.Spawn()
	if err != nil {
		g.Log.Warningf("Could not start pw-mon: %s", err)
		return nil
	}
	return m
}

// Run is _main_loop until ctx is done (the Python's KeyboardInterrupt).
// The monitor it holds is terminated on the way out.
// filterClientNoise ignores pw-mon events about client objects (see
// clientNoise); the Python parity replay turns it off.
var filterClientNoise = true

func (g *Guard) Run(ctx context.Context) {
	clk := g.Tools.Clock
	g.Log.Infof("Starting screen-share stream guard")
	mon := g.spawn()
	defer func() {
		if mon != nil {
			mon.Terminate()
		}
	}()
	dirty, active, lastCheck := true, false, 0.0
	noise := newClientNoise()

	for ctx.Err() == nil {
		if mon == nil || mon.Exited() {
			if mon != nil {
				g.Log.Warningf("pw-mon exited — respawning")
			}
			clk.Sleep(RespawnDelay)
			mon = g.spawn()
			dirty = true
			continue
		}
		safety := SafetyIntervalIdle
		if active {
			safety = SafetyIntervalActive
		}
		timeout := safety
		if dirty {
			timeout = Debounce
		}
		chunk, ready := mon.Wait(ctx, timeout)
		if ctx.Err() != nil {
			return
		}
		if ready {
			if chunk == nil {
				g.Log.Warningf("pw-mon stream closed — respawning")
				mon.Terminate()
				mon = nil
				continue
			}
			// Client objects only (our own pw-dump among them) never matter.
			real := noise.Feed(chunk) || !filterClientNoise
			if MentionsCaptureNode(chunk) || (active && real) {
				dirty = true
			}
			// Other tools' clients never let the graph go quiet for the
			// whole safety interval, so the safety net must not wait for it.
			if !filterClientNoise || dirty || clk.Monotonic()-lastCheck < safety {
				continue
			}
		}
		now := clk.Monotonic()
		if dirty || now-lastCheck >= safety {
			lastCheck = now
			dirty = false
			_, a, err := g.ProcessTick()
			if err != nil {
				// The tick raised: `active` keeps its value, as in Python.
				g.Log.Errorf("Error: %s", err)
				clk.Sleep(1)
				continue
			}
			active = a
		}
	}
}

// ── the real pw-mon ─────────────────────────────────────────────────────────

type pwMon struct {
	cmd    *exec.Cmd
	chunks chan []byte // closed at EOF
	done   chan struct{}
	mu     sync.Mutex
	eof    bool
	termed bool
}

// SpawnPwMon starts `pw-mon` with stdout piped and stderr discarded.
func SpawnPwMon() (Monitor, error) {
	path, err := exec.LookPath("pw-mon")
	if err != nil {
		path = "pw-mon"
	}
	cmd := exec.Command(path)
	cmd.Stderr = nil
	out, err := cmd.StdoutPipe()
	if err != nil {
		return nil, err
	}
	if err := cmd.Start(); err != nil {
		return nil, err
	}
	m := &pwMon{cmd: cmd, chunks: make(chan []byte, 64), done: make(chan struct{})}
	go func() {
		buf := make([]byte, 65536)
		for {
			n, err := out.Read(buf)
			if n > 0 {
				m.chunks <- append([]byte(nil), buf[:n]...)
			}
			if err != nil {
				close(m.chunks)
				return
			}
		}
	}()
	go func() {
		_ = cmd.Wait()
		close(m.done)
	}()
	return m, nil
}

func (m *pwMon) Exited() bool {
	select {
	case <-m.done:
		return true
	default:
		return false
	}
}

func (m *pwMon) Wait(ctx context.Context, timeout float64) ([]byte, bool) {
	m.mu.Lock()
	eof := m.eof
	m.mu.Unlock()
	if eof {
		return nil, true // select() reports an EOF pipe ready forever
	}
	t := time.NewTimer(time.Duration(timeout * float64(time.Second)))
	defer t.Stop()
	select {
	case c, ok := <-m.chunks:
		if !ok {
			c = nil
			m.mu.Lock()
			m.eof = true
			m.mu.Unlock()
		}
		return c, true
	case <-t.C:
		return nil, false
	case <-ctx.Done():
		return nil, false
	}
}

func (m *pwMon) Terminate() {
	m.mu.Lock()
	defer m.mu.Unlock()
	if m.termed {
		return
	}
	m.termed = true
	if m.cmd.Process != nil {
		_ = m.cmd.Process.Signal(syscall.SIGTERM)
	}
	// Drain so the reader goroutine can finish.
	go func() {
		for range m.chunks {
		}
	}()
}
