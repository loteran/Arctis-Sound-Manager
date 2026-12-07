// Package softsidetone plays the headset's own microphone back into the
// headset through PipeWire, for headsets whose firmware sidetone is too quiet
// to hear (the Arctis Nova 7 Gen 2: GG's off/low/medium/high reach the
// headset and are kept, but even "high" is barely audible). The level follows
// the profile's sidetone setting; 0 (or a muted mic) stops it.
//
// It runs as its own `pipewire -c <conf>` holding a filter-chain: a gate
// (swh gate_1410, a package dependency already) so the mic's noise floor is
// not amplified into a hiss between words, then a gain. Both add no latency.
package softsidetone

import (
	"bytes"
	"context"
	"fmt"
	"log/slog"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"syscall"
	"time"
)

// NodeName is the filter's node name (input.<name> / output.<name>).
const NodeName = "asm-sidetone"

// Gains are the linear gains for the sidetone levels 1, 2, 3. 15.6 (about
// +24 dB) is what made the Nova 7 Gen 2 mic loud enough to hear the keyboard.
var Gains = []float64{2.2, 5.8, 15.6}

// Gate settings: below GateThresholdDB the mic is cut. The Nova 7 Gen 2 noise
// floor sits near -53 dBFS; keyboard clicks still open it.
const (
	GateThresholdDB = -50
	gateHoldMs      = 150
	gateDecayMs     = 150
)

// LowQuantum is the graph period asked for (2.7 ms at 48 kHz). A config that
// floors min-quantum higher (a Bluetooth workaround, say) makes the sidetone
// echo: every period it waits is heard as delay. While the sidetone runs and
// no Bluetooth output is present, the floor is lowered at runtime and the
// previous value written back when it stops.
const LowQuantum = 128

// Want is what should run: Level 0 means nothing.
type Want struct {
	Level  int
	Source string // the headset's microphone node
	Sink   string // the headset's output node
}

// Manager keeps at most one sidetone filter running as Want says.
type Manager struct {
	Want func() Want
	Log  *slog.Logger
	// Interval between checks; 0 means 1 s.
	Interval time.Duration
	// ConfDir is where the filter's config is written; "" means
	// $XDG_RUNTIME_DIR (else the temp dir).
	ConfDir string

	cmd  *exec.Cmd
	done chan struct{}
	cur  Want

	lowered         bool
	savedMinQuantum string
}

// Run reconciles until ctx is done, then stops the filter.
func (m *Manager) Run(ctx context.Context) {
	iv := m.Interval
	if iv == 0 {
		iv = time.Second
	}
	t := time.NewTicker(iv)
	defer t.Stop()
	defer m.stop()
	for {
		m.reconcile()
		select {
		case <-ctx.Done():
			return
		case <-t.C:
		}
	}
}

func (m *Manager) running() bool {
	if m.cmd == nil {
		return false
	}
	select {
	case <-m.done:
		return false
	default:
		return true
	}
}

func (m *Manager) reconcile() {
	w := m.Want()
	if w.Level <= 0 || w.Source == "" || w.Sink == "" {
		if m.running() {
			m.Log.Info("Software sidetone off")
		}
		m.stop()
		return
	}
	if w.Level > len(Gains) {
		w.Level = len(Gains)
	}
	if m.running() && w != m.cur {
		m.stop()
	}
	if !m.running() {
		if m.cmd != nil {
			m.Log.Warn("Software sidetone filter exited — restarting")
		}
		if err := m.start(w); err != nil {
			m.Log.Warn("Could not start the software sidetone", "err", err)
			return
		}
		m.Log.Info("Software sidetone on", "level", w.Level, "source", w.Source, "sink", w.Sink)
	}
	m.cur = w
	m.setLowQuantum(!bluetoothOutputPresent())
}

func (m *Manager) confPath() string {
	dir := m.ConfDir
	if dir == "" {
		dir = os.Getenv("XDG_RUNTIME_DIR")
	}
	if dir == "" {
		dir = os.TempDir()
	}
	return filepath.Join(dir, "asm-sidetone.conf")
}

func (m *Manager) start(w Want) error {
	path := m.confPath()
	if err := os.WriteFile(path, []byte(Conf(w)), 0o600); err != nil {
		return err
	}
	cmd := exec.Command("pipewire", "-c", path)
	// The filter dies with the daemon.
	cmd.SysProcAttr = &syscall.SysProcAttr{Pdeathsig: syscall.SIGTERM}
	if err := cmd.Start(); err != nil {
		return err
	}
	done := make(chan struct{})
	go func() { _ = cmd.Wait(); close(done) }()
	m.cmd, m.done = cmd, done
	return nil
}

func (m *Manager) stop() {
	m.setLowQuantum(false)
	if m.cmd == nil {
		return
	}
	if m.running() {
		_ = m.cmd.Process.Signal(syscall.SIGTERM)
		select {
		case <-m.done:
		case <-time.After(2 * time.Second):
			_ = m.cmd.Process.Kill()
			<-m.done
		}
	}
	m.cmd, m.done, m.cur = nil, nil, Want{}
}

// spaStr quotes a value for a SPA JSON config.
func spaStr(s string) string { return strconv.Quote(s) }

// Conf is the filter's pipewire config.
func Conf(w Want) string {
	gain := Gains[len(Gains)-1]
	if w.Level >= 1 && w.Level <= len(Gains) {
		gain = Gains[w.Level-1]
	}
	lat := fmt.Sprintf("%d/48000", LowQuantum)
	var b strings.Builder
	fmt.Fprintf(&b, `context.properties = { log.level = 0 }
context.spa-libs = {
    audio.convert.* = audioconvert/libspa-audioconvert
    support.*       = support/libspa-support
}
context.modules = [
    { name = libpipewire-module-rt flags = [ ifexists nofail ] }
    { name = libpipewire-module-protocol-native }
    { name = libpipewire-module-client-node }
    { name = libpipewire-module-adapter }
    { name = libpipewire-module-filter-chain
        args = {
            node.description = "ASM sidetone"
            media.name       = "ASM sidetone"
            audio.channels   = 2
            audio.position   = [ FL FR ]
            filter.graph = {
                nodes = [
                    { type = ladspa name = gate plugin = gate_1410 label = gate
                      control = {
                          "LF key filter (Hz)" = 80
                          "HF key filter (Hz)" = 12000
                          "Threshold (dB)" = %d
                          "Attack (ms)" = 1
                          "Hold (ms)" = %d
                          "Decay (ms)" = %d
                          "Range (dB)" = -90
                          "Output select (-1 = key listen, 0 = gate, 1 = bypass)" = 0
                      } }
                    { type = builtin name = gain label = mixer control = { "Gain 1" = %g } }
                ]
                links = [ { output = "gate:Output" input = "gain:In 1" } ]
                inputs  = [ "gate:Input" ]
                outputs = [ "gain:Out" ]
            }
            capture.props = {
                node.name = "input.%s"
                target.object = %s
                node.latency = %s
                node.dont-reconnect = true
                node.dont-fallback = true
                node.passive = true
            }
            playback.props = {
                node.name = "output.%s"
                target.object = %s
                node.latency = %s
                node.dont-reconnect = true
                node.dont-fallback = true
                node.dont-move = true
            }
        }
    }
]
`, GateThresholdDB, gateHoldMs, gateDecayMs, gain,
		NodeName, spaStr(w.Source), lat, NodeName, spaStr(w.Sink), lat)
	return b.String()
}

// ── graph period ──────────────────────────────────────────────────────────

var minQuantumRe = regexp.MustCompile(`key:'clock\.min-quantum' value:'(\d+)'`)

// readMinQuantum is the settings metadata's clock.min-quantum, "" if unknown.
func readMinQuantum() string {
	out, err := exec.Command("pw-metadata", "-n", "settings", "0", "clock.min-quantum").Output()
	if err != nil {
		return ""
	}
	return parseMinQuantum(out)
}

func parseMinQuantum(out []byte) string {
	if m := minQuantumRe.FindSubmatch(out); m != nil && string(m[1]) != strconv.Itoa(LowQuantum) {
		return string(m[1])
	}
	return ""
}

// setLowQuantum lowers (on) or restores (off) the graph's min-quantum.
func (m *Manager) setLowQuantum(on bool) {
	if on == m.lowered {
		return
	}
	var v string
	if on {
		m.savedMinQuantum = readMinQuantum()
		v = strconv.Itoa(LowQuantum)
	} else {
		v = m.savedMinQuantum
		if v == "" {
			v = "0" // the config's own value
		}
	}
	if err := exec.Command("pw-metadata", "-n", "settings", "0", "clock.min-quantum", v).Run(); err != nil {
		m.Log.Warn("Could not set clock.min-quantum for the software sidetone", "value", v, "err", err)
		return
	}
	m.lowered = on
	if on {
		m.Log.Info("Software sidetone: graph min-quantum lowered for low latency", "quantum", LowQuantum, "was", m.savedMinQuantum)
	} else {
		m.Log.Info("Software sidetone: graph min-quantum restored", "value", v)
	}
}

// bluetoothOutputPresent: a Bluetooth sink exists (it needs the large
// period the config floors the graph at).
func bluetoothOutputPresent() bool {
	out, err := exec.Command("pactl", "list", "short", "sinks").Output()
	if err != nil {
		return true // unsure: keep the configured floor
	}
	return bytes.Contains(out, []byte("bluez_output."))
}
