package videorouter

import (
	"bufio"
	"context"
	"os/exec"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"time"
)

func itoa(n int64) string { return strconv.FormatInt(n, 10) }

// Events is the router's PulseAudio connection as far as the main loop is
// concerned: pulsectl's subscription to sink and sink-input events.
type Events interface {
	// Listen is pulse.event_listen(timeout): it returns at the first sink /
	// sink-input event or once timeout seconds have passed. disconnected is
	// PulseDisconnected.
	Listen(ctx context.Context, timeout float64) (disconnected bool)
	// Close is pulse.close().
	Close()
}

// Run is _main_loop until ctx is done. connect is pulsectl.Pulse(...) plus
// _subscribe; its error ends the loop (the Python lets it escape and the
// service manager restarts the unit).
func (r *Router) Run(ctx context.Context, connect func() (Events, error)) error {
	r.init()
	clk := r.Tools.Clock
	r.Log.Infof("Starting routing override daemon")
	ev, err := connect()
	if err != nil {
		return err
	}
	defer func() { ev.Close() }()
	for ctx.Err() == nil {
		if ev.Listen(ctx, EventTimeout) {
			if ctx.Err() != nil {
				return nil
			}
			r.Log.Warningf("PulseAudio disconnected, reconnecting...")
			ev.Close()
			clk.Sleep(2)
			if ev, err = connect(); err != nil {
				ev = nopEvents{}
				return err
			}
			r.lastNativeCheck = 0
			r.clearTracking()
			continue
		}
		if ctx.Err() != nil {
			return nil
		}
		clk.Sleep(EventDebounce)
		if err := r.ProcessTick(); err != nil {
			r.Log.Errorf("Error: %s", err)
			clk.Sleep(1)
		}
	}
	return nil
}

type nopEvents struct{}

func (nopEvents) Listen(context.Context, float64) bool { return false }
func (nopEvents) Close()                               {}

// ── pactl subscribe ─────────────────────────────────────────────────────────

// PactlEvents follows `pactl subscribe`: sink and sink-input events wake
// Listen; the process ending is a disconnect.
type PactlEvents struct {
	cmd    *exec.Cmd
	events chan struct{}
	done   chan struct{}
	once   sync.Once
}

// ConnectPactl starts `pactl --client-name=arctis-video-router subscribe`.
func ConnectPactl() (Events, error) {
	cmd := exec.Command("pactl", "--client-name="+ClientName, "subscribe")
	out, err := cmd.StdoutPipe()
	if err != nil {
		return nil, err
	}
	if err := cmd.Start(); err != nil {
		return nil, err
	}
	p := &PactlEvents{cmd: cmd, events: make(chan struct{}, 1), done: make(chan struct{})}
	go func() {
		sc := bufio.NewScanner(out)
		for sc.Scan() {
			if isSinkEvent(sc.Text()) {
				select {
				case p.events <- struct{}{}:
				default: // one pending wake-up is enough
				}
			}
		}
		_ = cmd.Wait()
		close(p.done)
	}()
	return p, nil
}

// isSinkEvent matches "Event 'new' on sink-input #12" / "... on sink #3"
// (pulsectl's event mask 'sink', 'sink_input').
func isSinkEvent(line string) bool {
	_, rest, ok := strings.Cut(line, "' on ")
	if !ok || !strings.HasPrefix(line, "Event '") {
		return false
	}
	facility, _, _ := strings.Cut(rest, " ")
	return facility == "sink" || facility == "sink-input"
}

func (p *PactlEvents) Listen(ctx context.Context, timeout float64) bool {
	t := time.NewTimer(time.Duration(timeout * float64(time.Second)))
	defer t.Stop()
	select {
	case <-p.events:
		return false
	case <-p.done:
		return true
	case <-t.C:
		return false
	case <-ctx.Done():
		return false
	}
}

func (p *PactlEvents) Close() {
	p.once.Do(func() {
		if p.cmd.Process != nil {
			_ = p.cmd.Process.Signal(syscall.SIGTERM)
		}
	})
}
