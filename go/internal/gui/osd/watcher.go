package osd

import (
	"bufio"
	"context"
	"encoding/json"
	"log/slog"
	"os/exec"
	"strings"
	"sync"
	"time"

	"github.com/godbus/dbus/v5"

	"github.com/loteran/arctis-sound-manager/go/internal/gui/app/shared"
	"github.com/loteran/arctis-sound-manager/go/internal/pw"
)

// MixStreamNames is pactl.MIX_STREAM_NAMES.
var MixStreamNames = map[string]string{
	"game":  "Arctis_Game_sink_out",
	"chat":  "Arctis_Chat_sink_out",
	"media": "Arctis_Media_sink_out",
	"aux":   "Arctis_Aux_sink_out",
}

const (
	daemonBus   = "name.giacomofurlan.ArctisManager.Next"
	statusIface = daemonBus + ".Status"
)

// MixStreamLevels is pactl.mix_stream_levels: each channel's ChatMix level
// (0-100), nil where its loopback isn't running.
func MixStreamLevels(inputs []pw.SinkInput) map[string]*int {
	out := map[string]*int{}
	for ch := range MixStreamNames {
		out[ch] = nil
	}
	for _, si := range inputs {
		for ch, name := range MixStreamNames {
			if si.Props["node.name"] == name && out[ch] == nil {
				v := VolumeToMix(pw.VolumeFlat(si.Volume))
				out[ch] = &v
			}
		}
	}
	return out
}

// DacWheelLevel is dac_wheel_level(payload): gamedac.station_volume, an
// int percentage, or nil.
func DacWheelLevel(payload string) *int {
	dec := json.NewDecoder(strings.NewReader(payload))
	dec.UseNumber()
	var m map[string]any
	if dec.Decode(&m) != nil {
		return nil
	}
	gd, _ := m["gamedac"].(map[string]any)
	wheel, _ := gd["station_volume"].(map[string]any)
	if wheel == nil || wheel["type"] != "percentage" {
		return nil
	}
	switch v := wheel["value"].(type) {
	case json.Number:
		if n, err := v.Int64(); err == nil {
			i := int(n)
			return &i
		}
	case bool:
		i := 0
		if v {
			i = 1
		}
		return &i
	}
	return nil
}

// Watcher is ChatMixWatcher: the mix streams on PipeWire's own events, the
// DAC wheel on the daemon's StatusChanged, one OSD for both.
type Watcher struct {
	Log   *slog.Logger
	Conn  *dbus.Conn
	Tools *pw.Tools
	I18n  *shared.I18n
	// Show replaces the real display (tests).
	Show func(st Style, value int)
	// Theme is theme.active_theme(), complete (every key).
	Theme func() map[string]string
	// AppActive is QApplication.activeWindow() is not None, for the GNOME
	// path (the GTK window checks its own toplevels).
	AppActive func() bool

	mu             sync.Mutex
	lastPosition   *int
	lastMaster     *int
	chatmixEnabled bool
	masterEnabled  bool
	channels       []string
	gnome          bool
	backend        int
}

// RefreshSettings is _refresh_chatmix_osd_settings.
func (w *Watcher) RefreshSettings() {
	data := shared.ReadGeneral()
	w.mu.Lock()
	defer w.mu.Unlock()
	w.chatmixEnabled = shared.Bool(data, "systray_chatmix_osd", true)
	w.masterEnabled = shared.Bool(data, "systray_master_osd", false)
	w.channels = []string{"game"}
	if l, ok := data["chatmix_channels"].([]any); ok && len(l) > 0 {
		w.channels = nil
		for _, c := range l {
			if s, ok := c.(string); ok {
				w.channels = append(w.channels, s)
			}
		}
	}
}

// Enabled is whether either OSD is on (enable_gnome_extension_once's gate).
func (w *Watcher) Enabled() bool {
	w.mu.Lock()
	defer w.mu.Unlock()
	return w.chatmixEnabled || w.masterEnabled
}

// Start runs both listeners until ctx ends.
func (w *Watcher) Start(ctx context.Context) {
	if w.Log == nil {
		w.Log = slog.Default()
	}
	w.RefreshSettings()
	w.backend = -1
	w.gnome = IsGnomeSession()
	go w.listen(ctx)
	go w.listenWheel(ctx)
}

// listen is _listen: `pactl subscribe`, a fresh reading on every sink-input
// event; a reconnect starts a new baseline.
func (w *Watcher) listen(ctx context.Context) {
	for ctx.Err() == nil {
		cmd := exec.CommandContext(ctx, "pactl", "subscribe")
		out, err := cmd.StdoutPipe()
		if err == nil {
			err = cmd.Start()
		}
		if err != nil {
			w.Log.Debug("ChatMix OSD watcher: " + err.Error())
			sleepCtx(ctx, 2*time.Second)
			continue
		}
		w.OnVolumes(nil) // new baseline
		w.read()
		sc := bufio.NewScanner(out)
		for sc.Scan() {
			if strings.Contains(sc.Text(), "sink-input") {
				w.read()
			}
		}
		_ = cmd.Wait()
		w.Log.Debug("ChatMix OSD watcher: pactl subscribe ended")
		sleepCtx(ctx, 2*time.Second)
	}
}

func (w *Watcher) read() {
	inputs, err := w.Tools.PulseSinkInputs()
	if err != nil {
		w.Log.Debug("ChatMix OSD watcher: " + err.Error())
		return
	}
	w.OnVolumes(MixStreamLevels(inputs))
}

func sleepCtx(ctx context.Context, d time.Duration) {
	select {
	case <-ctx.Done():
	case <-time.After(d):
	}
}

// listenWheel is _listen_wheel: StatusChanged → the DAC wheel; the daemon
// (re)appearing starts a new baseline.
func (w *Watcher) listenWheel(ctx context.Context) {
	if w.Conn == nil {
		return
	}
	_ = w.Conn.AddMatchSignal(dbus.WithMatchInterface(statusIface), dbus.WithMatchMember("StatusChanged"))
	_ = w.Conn.AddMatchSignal(dbus.WithMatchInterface("org.freedesktop.DBus"), dbus.WithMatchMember("NameOwnerChanged"),
		dbus.WithMatchArg(0, daemonBus))
	ch := make(chan *dbus.Signal, 32)
	w.Conn.Signal(ch)
	defer w.Conn.RemoveSignal(ch)
	w.OnWheel(nil)
	for {
		select {
		case <-ctx.Done():
			return
		case sig := <-ch:
			if sig == nil {
				return
			}
			switch sig.Name {
			case statusIface + ".StatusChanged":
				if len(sig.Body) == 1 {
					if s, ok := sig.Body[0].(string); ok {
						w.OnWheel(DacWheelLevel(s))
					}
				}
			case "org.freedesktop.DBus.NameOwnerChanged":
				if len(sig.Body) == 3 {
					if n, _ := sig.Body[0].(string); n == daemonBus {
						w.OnWheel(nil)
					}
				}
			}
		}
	}
}

// OnVolumes is _on_volumes (nil levels: new baseline).
func (w *Watcher) OnVolumes(levels map[string]*int) {
	w.mu.Lock()
	if levels == nil {
		w.lastPosition = nil
		w.mu.Unlock()
		return
	}
	channels := append([]string(nil), w.channels...)
	pos := BarPosition(levels, channels)
	if pos == nil {
		w.mu.Unlock()
		return
	}
	prev := w.lastPosition
	w.lastPosition = pos
	enabled := w.chatmixEnabled
	w.mu.Unlock()
	if prev == nil || *pos == *prev || !enabled {
		return
	}
	w.I18n.Refresh()
	w.show(OSDStyle(channels, w.Theme(), w.I18n.T), *pos, false)
}

// OnWheel is _on_wheel (nil: new baseline).
func (w *Watcher) OnWheel(level *int) {
	w.mu.Lock()
	if level == nil {
		w.lastMaster = nil
		w.mu.Unlock()
		return
	}
	prev := w.lastMaster
	w.lastMaster = level
	enabled := w.masterEnabled
	w.mu.Unlock()
	if prev == nil || *level == *prev || !enabled {
		return
	}
	w.I18n.Refresh()
	w.show(MasterStyle(*level, w.Theme(), w.I18n.T), *level, true)
}

func (w *Watcher) show(st Style, value int, master bool) {
	if w.Show != nil {
		w.Show(st, value)
		return
	}
	w.mu.Lock()
	if w.backend < 0 {
		w.backend = Backend()
		if w.backend == BackendNone && !w.gnome {
			w.Log.Info("No layer-shell on this Wayland session: ChatMix OSD disabled")
		}
	}
	b := w.backend
	w.mu.Unlock()
	switch {
	case b != BackendNone:
		pop(st, value) // skipped there while an ASM window is active (_can_show)
	case w.gnome:
		if w.AppActive != nil && w.AppActive() {
			return
		}
		ShowGnome(w.Conn, st, value)
	}
}
