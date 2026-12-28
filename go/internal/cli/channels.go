package cli

import (
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"syscall"
	"time"

	"github.com/loteran/arctis-sound-manager/go/internal/loopback"
	"github.com/loteran/arctis-sound-manager/go/internal/pw"
	"github.com/loteran/arctis-sound-manager/go/internal/pwconf"
	"github.com/loteran/arctis-sound-manager/go/internal/pyfmt"
	"github.com/loteran/arctis-sound-manager/go/internal/videorouter"
)

// ── pulsectl over pactl ─────────────────────────────────────────────────────

// pulseSink is a pulsectl sink: pw.Sink plus its mute flag.
type pulseSink struct {
	pw.Sink
	Mute bool
}

var errPulse = errors.New("Failed to connect to pulseaudio server")

func (r *runCtx) pactl(args ...string) ([]byte, error) {
	res, err := r.env.Pactl.Run(pw.Cmd{Argv: append([]string{"pactl"}, args...), Timeout: 10 * time.Second})
	if err != nil {
		return nil, errPulse
	}
	if res.Code != 0 {
		return nil, errPulse
	}
	return res.Stdout, nil
}

// pulseList is pulse.sink_list() / source_list().
func (r *runCtx) pulseList(kind string) ([]pulseSink, error) {
	b, err := r.pactl("--format=json", "list", kind)
	if err != nil {
		return nil, err
	}
	sinks, err := pw.ParseSinks(b)
	if err != nil {
		return nil, errPulse
	}
	var mutes []struct {
		Mute bool `json:"mute"`
	}
	_ = json.Unmarshal(b, &mutes)
	out := make([]pulseSink, len(sinks))
	for i, s := range sinks {
		out[i].Sink = s
		if i < len(mutes) {
			out[i].Mute = mutes[i].Mute
		}
	}
	return out, nil
}

// rawVolume is PulseVolumeInfo.to_struct for one channel.
func rawVolume(v float64) string {
	raw := int64(math.RoundToEven(v * 65536))
	if raw > 99957 {
		raw = 99957
	}
	return strconv.FormatInt(raw, 10)
}

// volumeSetAllChans is pulse.volume_set_all_chans(sink, v).
func (r *runCtx) volumeSetAllChans(s pulseSink, v float64) error {
	args := []string{"set-sink-volume", strconv.FormatInt(s.Index, 10)}
	for range s.Volume {
		args = append(args, rawVolume(v))
	}
	_, err := r.pactl(args...)
	return err
}

// pulseMute is pulse.mute(sink, flag).
func (r *runCtx) pulseMute(s pulseSink, flag bool) error {
	v := "0"
	if flag {
		v = "1"
	}
	_, err := r.pactl("set-sink-mute", strconv.FormatInt(s.Index, 10), v)
	return err
}

func findSink(sinks []pulseSink, node string) *pulseSink {
	for i := range sinks {
		if sinks[i].Props["node.name"] == node {
			return &sinks[i]
		}
	}
	return nil
}

func pyRound(f float64) int { return int(math.RoundToEven(f)) }

// ── channel_volumes.py ──────────────────────────────────────────────────────

func (r *runCtx) channelVolumesFile() string {
	return filepath.Join(r.env.Home, ".config", "arctis_manager", "channel_volumes.json")
}

func clampPct(n int) int { return max(0, min(100, n)) }

// loadChannelVolumes is load_channel_volumes(), in file order.
func (r *runCtx) loadChannelVolumes() ([]string, map[string]int) {
	vals := map[string]int{}
	path := r.channelVolumesFile()
	if !exists(path) {
		return nil, vals
	}
	b, err := os.ReadFile(path)
	if err != nil {
		fmt.Fprintf(r.env.Stderr, "Could not read %s: %s\n", path, osErrRepr(err))
		return nil, vals
	}
	text := strings.ToValidUTF8(string(b), "\ufffd")
	v, err := pwconf.JSONLoads(text)
	if err != nil {
		fmt.Fprintf(r.env.Stderr, "Could not read %s: %s\n", path, pyJSONDecodeRepr(text))
		return nil, vals
	}
	o, ok := v.(*pwconf.Object)
	if !ok {
		return nil, vals
	}
	var keys []string
	for _, k := range o.Keys {
		var n int
		switch x := o.M[k].(type) {
		case float64:
			// int(nan) / int(inf) raise out of load_channel_volumes.
			if math.IsNaN(x) {
				r.crashMsg("ValueError: cannot convert float NaN to integer")
			}
			if math.IsInf(x, 0) {
				r.crashMsg("OverflowError: cannot convert float infinity to integer")
			}
			n = int(x)
		case pwconf.Int, bool:
			m, _ := pyIntOf(x)
			n = int(m)
		default:
			continue
		}
		keys = append(keys, k)
		vals[k] = clampPct(n)
	}
	return keys, vals
}

// saveChannelVolume is save_channel_volume (atomic, best-effort).
func (r *runCtx) saveChannelVolume(node string, pct int) {
	keys, vals := r.loadChannelVolumes()
	if _, ok := vals[node]; !ok {
		keys = append(keys, node)
	}
	vals[node] = clampPct(pct)
	o := pwconf.NewObject()
	for _, k := range keys {
		o.Set(k, vals[k])
	}
	path := r.channelVolumesFile()
	tmp := strings.TrimSuffix(path, filepath.Ext(path)) + ".tmp"
	err := os.MkdirAll(filepath.Dir(path), 0o777)
	if st, serr := os.Stat(filepath.Dir(path)); err != nil && serr == nil && !st.IsDir() {
		err = &os.PathError{Op: "mkdir", Path: filepath.Dir(path), Err: syscall.EEXIST}
	}
	if err == nil {
		err = os.WriteFile(tmp, []byte(pyDumps(o)), 0o666)
	}
	if err == nil {
		// rename(2) itself: os.Rename turns a directory target into EEXIST.
		err = syscall.Rename(tmp, path)
	}
	if err != nil {
		fmt.Fprintf(r.env.Stderr, "Could not persist volume for %s: %s\n", node, osErrRepr(err))
	}
}

// ── channel_control.py ──────────────────────────────────────────────────────

type channelError struct{ msg string }

func (e channelError) Error() string { return e.msg }

func channelNames() []string {
	var out []string
	for _, s := range loopback.DefaultSinks {
		out = append(out, s.Channel)
	}
	return out
}

func channelNode(ch string) (string, bool) {
	for _, s := range loopback.DefaultSinks {
		if s.Channel == ch {
			return s.CaptureName, true
		}
	}
	return "", false
}

var (
	stepRE     = regexp.MustCompile(`^([+-])(\d{1,3})\n?$`)
	absoluteRE = regexp.MustCompile(`^(\d{1,3})\n?$`)
)

// volumeApply is channel_control.apply. A pulse error is the uncaught
// PulseError of the Python (a traceback).
func (r *runCtx) volumeApply(channel, act string) (string, error) {
	channel = strings.ToLower(channel)
	node, ok := channelNode(channel)
	if !ok {
		names := channelNames()
		sort.Strings(names)
		return "", channelError{fmt.Sprintf("unknown channel %s — pick one of: %s", pyfmt.ReprString(channel), strings.Join(names, ", "))}
	}
	sinks, err := r.pulseList("sinks")
	if err != nil {
		r.pulseCrash(err)
	}
	sink := findSink(sinks, node)
	if sink == nil {
		return "", channelError{fmt.Sprintf("channel %s is not there right now (no sink named %s) — is ASM running?", pyfmt.ReprString(channel), node)}
	}
	switch act {
	case "mute", "unmute", "toggle":
		wanted := act == "mute"
		if act == "toggle" {
			wanted = !sink.Mute
		}
		if err := r.pulseMute(*sink, wanted); err != nil {
			r.pulseCrash(err)
		}
		if wanted {
			return channel + ": muted", nil
		}
		return channel + ": unmuted", nil
	}
	current := pyRound(pw.VolumeFlat(sink.Volume) * 100)
	var target int
	if m := stepRE.FindStringSubmatch(act); m != nil {
		amount, _ := strconv.Atoi(m[2])
		if m[1] == "+" {
			target = clampPct(current + amount)
		} else {
			target = clampPct(current - amount)
		}
	} else if m := absoluteRE.FindStringSubmatch(act); m != nil {
		n, _ := strconv.Atoi(m[1])
		target = clampPct(n)
	} else {
		return "", channelError{fmt.Sprintf("unknown action %s — expected +N, -N, a number, mute, unmute or toggle", pyfmt.ReprString(act))}
	}
	if err := r.volumeSetAllChans(*sink, float64(target)/100); err != nil {
		r.pulseCrash(err)
	}
	r.saveChannelVolume(node, target)
	return fmt.Sprintf("%s: %d%% → %d%%", channel, current, target), nil
}

func (r *runCtx) pulseCrash(err error) {
	r.crashMsg("pulsectl.pulsectl.PulseError: " + err.Error())
}

// volumeApplyAll is channel_control.apply_all.
func (r *runCtx) volumeApplyAll(pairs []string) ([]string, error) {
	if len(pairs) == 0 || len(pairs)%2 != 0 {
		return nil, channelError{"expected pairs of CHANNEL ACTION, e.g. 'game +5' or 'game +5 chat -5'"}
	}
	var out []string
	for i := 0; i+1 < len(pairs); i += 2 {
		line, err := r.volumeApply(pairs[i], pairs[i+1])
		if err != nil {
			line = pairs[i] + ": " + err.Error()
		}
		out = append(out, line)
	}
	return out, nil
}

// volumeShow is channel_control.show.
func (r *runCtx) volumeShow() []string {
	_, saved := r.loadChannelVolumes()
	sinks, err := r.pulseList("sinks")
	if err != nil {
		r.pulseCrash(err)
	}
	lines := []string{}
	for _, s := range loopback.DefaultSinks {
		sink := findSink(sinks, s.CaptureName)
		if sink == nil && loopback.IsOptional(s.Channel) {
			continue
		}
		if sink == nil {
			extra := ""
			if v, ok := saved[s.CaptureName]; ok {
				extra = fmt.Sprintf(" (remembered: %d%%)", v)
			}
			lines = append(lines, padRight(s.Channel, 6)+" absent"+extra)
			continue
		}
		pct := pyRound(pw.VolumeFlat(sink.Volume) * 100)
		l := padRight(s.Channel, 6) + " " + fmt.Sprintf("%3d%%", pct)
		if sink.Mute {
			l += "  muted"
		}
		lines = append(lines, l)
	}
	return lines
}

// ── status_report.py ────────────────────────────────────────────────────────

type channelInfo struct {
	name    string
	present bool
	volume  int
	muted   bool
}

type statusResult struct {
	daemon   bool
	device   *pwconf.Object
	power    string
	status   *pwconf.Object
	channels []channelInfo
	chanOK   bool
}

func (s *statusResult) toJSON() *pwconf.Object {
	o := pwconf.NewObject()
	o.Set("schema", pwconf.Int("1"))
	o.Set("daemon", s.daemon)
	if s.device != nil {
		o.Set("device", s.device)
	} else {
		o.Set("device", nil)
	}
	o.Set("power", s.power)
	o.Set("status", s.status)
	if !s.chanOK {
		o.Set("channels", nil)
	} else {
		ch := pwconf.NewObject()
		for _, c := range s.channels {
			ci := pwconf.NewObject()
			ci.Set("present", c.present)
			if c.present {
				ci.Set("volume", pwconf.Int(strconv.Itoa(c.volume)))
				ci.Set("muted", c.muted)
			}
			ch.Set(c.name, ci)
		}
		o.Set("channels", ch)
	}
	return o
}

func (s *statusResult) format() []string {
	if !s.daemon {
		return []string{"asm-daemon: not running"}
	}
	dev := "none detected"
	if s.device != nil {
		dev = pyStr(s.device.Get("name", nil))
	}
	lines := []string{"device  " + dev, "power   " + s.power}
	for _, k := range s.status.Keys {
		if k == "headset_power_status" {
			continue
		}
		lines = append(lines, "  "+k+": "+pyStr(s.status.M[k]))
	}
	if !s.chanOK {
		lines = append(lines, "channels: PipeWire unreachable")
	} else {
		for _, c := range s.channels {
			if !c.present {
				lines = append(lines, padRight(c.name, 6)+"  absent")
			} else {
				l := padRight(c.name, 6) + "  " + fmt.Sprintf("%3d%%", c.volume)
				if c.muted {
					l += "  muted"
				}
				lines = append(lines, l)
			}
		}
	}
	return lines
}

// callDaemon is status_report._call_daemon: nil when unreachable.
func (r *runCtx) callDaemon(obj, member string, timeout time.Duration) any {
	body, err := r.env.DBus(dbusBase+"/"+obj, "name.giacomofurlan.ArctisManager.Next."+obj, member, timeout)
	if err != nil {
		return nil
	}
	v, err := pwconf.JSONLoads(body)
	if err != nil {
		return nil
	}
	return v
}

func (r *runCtx) statusChannels() ([]channelInfo, bool) {
	sinks, err := r.pulseList("sinks")
	if err != nil {
		return nil, false
	}
	var out []channelInfo
	for _, s := range loopback.DefaultSinks {
		sink := findSink(sinks, s.CaptureName)
		if sink == nil {
			if !loopback.IsOptional(s.Channel) {
				out = append(out, channelInfo{name: s.Channel})
			}
			continue
		}
		out = append(out, channelInfo{name: s.Channel, present: true,
			volume: pyRound(pw.VolumeFlat(sink.Volume) * 100), muted: sink.Mute})
	}
	return out, true
}

// collectStatus is status_report.collect_status.
func (r *runCtx) collectStatus() *statusResult {
	timeout := 2 * time.Second
	status := r.callDaemon("Status", "GetStatus", timeout)
	res := &statusResult{daemon: status != nil, power: "unknown", status: pwconf.NewObject()}
	res.channels, res.chanOK = r.statusChannels()
	if status == nil {
		return res
	}
	settings := r.callDaemon("Settings", "GetSettings", timeout)
	if !pyTruthy(settings) {
		settings = pwconf.NewObject()
	}
	if pyTruthy(objGetDef(settings, "device_name", nil)) {
		d := pwconf.NewObject()
		d.Set("name", objGetDef(settings, "device_name", nil))
		d.Set("vendor_id", objGetDef(settings, "vendor_id", ""))
		d.Set("product_id", objGetDef(settings, "product_id", ""))
		res.device = d
	}
	res.power = string(videorouter.ExtractPowerStatus(status))
	if so, ok := status.(*pwconf.Object); ok {
		for _, k := range so.Keys {
			vars, ok := so.M[k].(*pwconf.Object)
			if !ok {
				continue
			}
			for _, name := range vars.Keys {
				entry, ok := vars.M[name].(*pwconf.Object)
				if !ok {
					continue
				}
				if v, ok := entry.M["value"]; ok {
					res.status.Set(name, v)
				}
			}
		}
	}
	return res
}
