package device

import (
	"fmt"
	"strings"
	"sync"
	"time"

	"github.com/loteran/arctis-sound-manager/go/internal/hweq"
	"github.com/loteran/arctis-sound-manager/go/internal/profile"
)

// taps and raw-response waiters (core_probe.py's _frame_taps and
// _raw_response_waiters).
type rawHooks struct {
	mu      sync.Mutex
	taps    []*[][]byte
	waiters map[byte][]chan []byte
	paused  bool
}

func (h *rawHooks) feed(frame []byte) {
	h.mu.Lock()
	defer h.mu.Unlock()
	for _, t := range h.taps {
		*t = append(*t, append([]byte{}, frame...))
	}
	if len(frame) == 0 || h.waiters == nil {
		return
	}
	ws := h.waiters[frame[0]]
	delete(h.waiters, frame[0])
	for _, w := range ws {
		w <- append([]byte{}, frame...)
	}
}

// PollPaused: the status poll stays quiet while a probe runs.
func (e *Engine) PollPaused() bool {
	e.hooks.mu.Lock()
	defer e.hooks.mu.Unlock()
	return e.hooks.paused
}

// AwaitRaw is _await_raw_response: the next frame starting with opcode.
func (e *Engine) AwaitRaw(opcode byte, timeout time.Duration) []byte {
	ch := make(chan []byte, 1)
	e.hooks.mu.Lock()
	if e.hooks.waiters == nil {
		e.hooks.waiters = map[byte][]chan []byte{}
	}
	e.hooks.waiters[opcode] = append(e.hooks.waiters[opcode], ch)
	e.hooks.mu.Unlock()
	select {
	case f := <-ch:
		return f
	case <-time.After(timeout):
		e.hooks.mu.Lock()
		ws := e.hooks.waiters[opcode]
		for i, w := range ws {
			if w == ch {
				ws = append(ws[:i], ws[i+1:]...)
				break
			}
		}
		if len(ws) == 0 {
			delete(e.hooks.waiters, opcode)
		} else {
			e.hooks.waiters[opcode] = ws
		}
		e.hooks.mu.Unlock()
		select {
		case f := <-ch:
			return f
		default:
		}
		return nil
	}
}

func hexed(b []byte) string {
	parts := make([]string, len(b))
	for i, x := range b {
		parts[i] = fmt.Sprintf("%02x", x)
	}
	return strings.Join(parts, " ")
}

func hexedInts(v []int) string {
	parts := make([]string, len(v))
	for i, x := range v {
		parts[i] = fmt.Sprintf("%02x", x&0xff)
	}
	return strings.Join(parts, " ")
}

func om() *profile.OrderedMap { return &profile.OrderedMap{M: map[string]any{}} }

// ProbeDevice is probe_device: the profile's read-only queries and every
// frame that arrives after each.
func (e *Engine) ProbeDevice(window time.Duration) *profile.OrderedMap {
	r := om()
	if len(e.Profile.ProbeQueries) == 0 {
		r.Set("ok", false)
		r.Set("error", "no_probe_queries")
		return r
	}
	r.Set("ok", true)
	r.Set("device", e.Profile.Name)
	r.Set("product_id", fmt.Sprintf("%04x", e.ProductID))
	var replies []any
	e.hooks.mu.Lock()
	e.hooks.paused = true
	e.hooks.mu.Unlock()
	defer func() {
		e.hooks.mu.Lock()
		e.hooks.paused = false
		e.hooks.mu.Unlock()
	}()
	time.Sleep(window)
	for _, q := range e.Profile.ProbeQueries {
		entry := om()
		entry.Set("name", q.Name)
		entry.Set("sent", hexedInts(q.Frame))
		entry.Set("fields", q.Fields)
		tap := &[][]byte{}
		e.hooks.mu.Lock()
		e.hooks.taps = append(e.hooks.taps, tap)
		e.hooks.mu.Unlock()
		if err := e.send(q.Frame); err != nil {
			entry.Set("error", "usb_write_error")
		}
		time.Sleep(window)
		e.hooks.mu.Lock()
		for i, t := range e.hooks.taps {
			if t == tap {
				e.hooks.taps = append(e.hooks.taps[:i], e.hooks.taps[i+1:]...)
				break
			}
		}
		frames := make([]string, 0, len(*tap))
		for _, f := range *tap {
			frames = append(frames, hexed(f))
		}
		e.hooks.mu.Unlock()
		if q.Feature {
			if reply, err := e.getFeature(byte(q.ReportID), q.Size); err == nil {
				entry.Set("feature", hexed(reply))
			} else {
				entry.Set("feature", nil)
			}
		}
		entry.Set("frames", frames)
		replies = append(replies, entry)
	}
	if replies == nil {
		replies = []any{}
	}
	r.Set("replies", replies)
	return r
}

func (e *Engine) getFeature(reportID byte, size int) ([]byte, error) {
	e.mu.Lock()
	dev := e.dev
	e.mu.Unlock()
	if dev == nil {
		return nil, errGone()
	}
	return dev.GetFeature(reportID, size)
}

func bandsJSON(bands []hweq.Band) []any {
	out := make([]any, len(bands))
	for i, b := range bands {
		m := om()
		m.Set("frequency", b.Frequency)
		m.Set("gain_db", pyFloat(b.GainDB))
		m.Set("q", pyFloat(b.Q))
		m.Set("filter_type", b.FilterType)
		out[i] = m
	}
	return out
}

// ReadHardwareEq is read_hardware_eq: the curve and name the headset holds.
func (e *Engine) ReadHardwareEq() *profile.OrderedMap {
	r := om()
	if fr, ok := e.Profile.HardwareEq["feature_readback"]; ok && fr != nil {
		return e.readHardwareEqFeature(e.eqInt("feature_readback", 0))
	}
	rb, _ := e.Profile.HardwareEq["readback"].(map[string]any)
	format, _ := e.Profile.HardwareEq["format"].(string)
	if format != "parametric" || rb == nil {
		r.Set("ok", false)
		r.Set("error", "unsupported")
		return r
	}
	bandQ, _ := intOf(rb["band_query"])
	nameQ, _ := intOf(rb["name_query"])
	conn, _ := intOf(rb["connection_type"])
	bandStart := 2
	if v, ok := rb["band_start"]; ok {
		bandStart, _ = intOf(v)
	}
	enc, _ := rb["gain_encoding"].(string)
	if enc == "" {
		enc, _ = e.Profile.HardwareEq["gain_encoding"].(string)
	}
	if enc == "" {
		enc = hweq.GainDecibelSigned
	}
	r.Set("ok", true)
	r.Set("connection_type", conn)
	if err := e.send([]int{bandQ, conn}); err != nil {
		r = om()
		r.Set("ok", false)
		r.Set("error", fmt.Sprintf("usb_write_error: %v", err))
		return r
	}
	if resp := e.AwaitRaw(byte(bandQ), 2*time.Second); resp == nil {
		r.Set("bands", nil)
		r.Set("bands_error", "timeout")
	} else {
		r.Set("bands_raw", hexed(resp))
		if bands, err := hweq.DecodePresetData(resp, bandStart, enc); err != nil {
			r.Set("bands", nil)
			r.Set("bands_error", "decode_error: "+err.Error())
		} else {
			r.Set("bands", bandsJSON(bands))
		}
	}
	if err := e.send([]int{nameQ, conn}); err != nil {
		r.Set("name", nil)
		r.Set("name_error", fmt.Sprintf("usb_write_error: %v", err))
		return r
	}
	if resp := e.AwaitRaw(byte(nameQ), 2*time.Second); resp == nil {
		r.Set("name", nil)
		r.Set("name_error", "timeout")
	} else {
		r.Set("name_raw", hexed(resp))
		if name, pt, err := hweq.DecodePresetName(resp); err != nil {
			r.Set("name", nil)
			r.Set("name_error", "decode_error: "+err.Error())
		} else {
			r.Set("name", name)
			r.Set("preset_type", pt)
		}
	}
	return r
}

func (e *Engine) readHardwareEqFeature(query int) *profile.OrderedMap {
	r := om()
	reportID := e.eqInt("report_id", 0x01)
	if err := e.send([]int{reportID, query}); err != nil {
		r.Set("ok", false)
		r.Set("error", "usb_write_error")
		return r
	}
	time.Sleep(200 * time.Millisecond)
	reply, err := e.getFeature(byte(reportID), e.eqInt("feature_report_size", 0))
	if err != nil {
		r.Set("ok", true)
		r.Set("bands", nil)
		r.Set("bands_error", "no_reply")
		return r
	}
	r.Set("ok", true)
	raw := reply
	if len(raw) > 200 {
		raw = raw[:200]
	}
	r.Set("bands_raw", hexed(raw))
	slot, name, bands, err := hweq.DecodeEliteSettings(reply)
	if err != nil {
		r.Set("bands", nil)
		r.Set("bands_error", "decode_error: "+err.Error())
		return r
	}
	r.Set("name", name)
	r.Set("preset_type", slot)
	r.Set("bands", bandsJSON(bands))
	return r
}
