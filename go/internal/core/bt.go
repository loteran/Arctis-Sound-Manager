package core

import (
	"fmt"
	"log/slog"
	"os/exec"
	"regexp"
	"strings"
	"sync"
	"time"
)

// bt_reconnect.py: ask BlueZ to bring back a saved Bluetooth channel output.

const (
	btBackoffFirst     = 15.0
	btBackoffMax       = 300.0
	btConnectTimeout   = 20 * time.Second
	btDeliberateWindow = 600.0
)

var bluezNode = regexp.MustCompile(`^bluez_output\.([0-9A-Fa-f]{2}(?:_[0-9A-Fa-f]{2}){5})\.`)
var (
	pairedRE    = regexp.MustCompile(`(?m)^\s*Paired:\s*yes`)
	connectedRE = regexp.MustCompile(`(?m)^\s*Connected:\s*yes`)
)

// MacOf is mac_of.
func MacOf(node string) string {
	m := bluezNode.FindStringSubmatch(node)
	if m == nil {
		return ""
	}
	return strings.ToUpper(strings.ReplaceAll(m[1], "_", ":"))
}

func btctl(timeout time.Duration, args ...string) (string, string, error) {
	cmd := exec.Command("bluetoothctl", args...)
	var out, errb strings.Builder
	cmd.Stdout, cmd.Stderr = &out, &errb
	if err := cmd.Start(); err != nil {
		return "", "", err
	}
	done := make(chan error, 1)
	go func() { done <- cmd.Wait() }()
	select {
	case <-done:
		return out.String(), errb.String(), nil
	case <-time.After(timeout):
		_ = cmd.Process.Kill()
		<-done
		return "", "", fmt.Errorf("bluetoothctl %s timed out", args[0])
	}
}

// BTReconnector is BluetoothReconnector.
type BTReconnector struct {
	Log           *slog.Logger
	mu            sync.Mutex
	nextTry       map[string]float64
	delay         map[string]float64
	busy          map[string]bool
	reconnectedAt map[string]float64
	returnedAt    map[string]float64
	dismissed     map[string]bool
}

// NewBTReconnector returns an empty reconnector.
func NewBTReconnector(log *slog.Logger) *BTReconnector {
	return &BTReconnector{Log: log, nextTry: map[string]float64{}, delay: map[string]float64{},
		busy: map[string]bool{}, reconnectedAt: map[string]float64{}, returnedAt: map[string]float64{},
		dismissed: map[string]bool{}}
}

// Tick is BluetoothReconnector.tick.
func (b *BTReconnector) Tick(saved map[string]any, nodeExists func(string) bool, now float64) {
	seen := map[string]bool{}
	for _, v := range saved {
		node, ok := v.(string)
		if !ok || seen[node] {
			continue
		}
		seen[node] = true
		mac := MacOf(node)
		if mac == "" {
			continue
		}
		if nodeExists(node) {
			_, d := b.delay[mac]
			if d || b.dismissed[mac] {
				b.Log.Info(fmt.Sprintf("bluetooth: %s is back on the graph", node))
			}
			delete(b.delay, mac)
			delete(b.nextTry, mac)
			delete(b.dismissed, mac)
			b.mu.Lock()
			when, ok := b.reconnectedAt[mac]
			delete(b.reconnectedAt, mac)
			b.mu.Unlock()
			if ok {
				b.returnedAt[mac] = when
			}
			continue
		}
		if b.dismissed[mac] {
			continue
		}
		if since, ok := b.returnedAt[mac]; ok {
			delete(b.returnedAt, mac)
			if now-since < btDeliberateWindow {
				b.Log.Info(fmt.Sprintf("bluetooth: %s dropped out %.0fs after being reconnected "+
					"— taking that as deliberate, leaving it alone until it comes back on its own", node, now-since))
				b.dismissed[mac] = true
				continue
			}
		}
		if now < b.nextTry[mac] {
			continue
		}
		b.mu.Lock()
		if b.busy[mac] {
			b.mu.Unlock()
			continue
		}
		b.busy[mac] = true
		b.mu.Unlock()
		delay, ok := b.delay[mac]
		if !ok {
			delay = btBackoffFirst
		}
		b.delay[mac] = minf(delay*2, btBackoffMax)
		b.nextTry[mac] = now + delay
		go b.connect(mac, node, delay, now)
	}
}

func minf(a, b float64) float64 {
	if a < b {
		return a
	}
	return b
}

func (b *BTReconnector) connect(mac, node string, delay, now float64) {
	defer func() {
		b.mu.Lock()
		delete(b.busy, mac)
		b.mu.Unlock()
	}()
	info, _, err := btctl(5*time.Second, "info", mac)
	if err != nil {
		return
	}
	if !pairedRE.MatchString(info) || connectedRE.MatchString(info) {
		return
	}
	b.Log.Info(fmt.Sprintf("bluetooth: %s is paired but not connected — asking BlueZ to reconnect (channel output %s)", mac, node))
	out, errs, err := btctl(btConnectTimeout, "connect", mac)
	if err != nil {
		b.Log.Debug(fmt.Sprintf("bluetooth: reconnect of %s failed: %v", mac, err))
		return
	}
	if strings.Contains(out, "Connection successful") {
		b.Log.Info(fmt.Sprintf("bluetooth: %s reconnected", mac))
		b.mu.Lock()
		b.reconnectedAt[mac] = now
		b.mu.Unlock()
		return
	}
	lines := strings.Split(strings.TrimSpace(out+errs), "\n")
	tail := "no answer"
	if l := strings.TrimSpace(lines[len(lines)-1]); l != "" {
		tail = l
	}
	b.Log.Info(fmt.Sprintf("bluetooth: %s did not reconnect (%s) — next try in %.0fs", mac, tail, delay))
}
