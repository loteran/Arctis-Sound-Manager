package cli

import (
	"encoding/binary"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
	"time"

	"golang.org/x/sys/unix"

	"github.com/loteran/arctis-sound-manager/go/internal/pwconf"
	"github.com/loteran/arctis-sound-manager/go/internal/pyfmt"
)

func jsonIndent2(v any) string { return pwconf.JSONDumpsIndent2(v) }

func errObj(msg string) *pwconf.Object {
	o := pwconf.NewObject()
	o.Set("ok", false)
	o.Set("error", msg)
	return o
}

// callJSONMethod is cli_tools._call_json_method: never fails, errors come
// back as {'ok': False, 'error': ...}.
func (r *runCtx) callJSONMethod(member string, timeout time.Duration) any {
	body, err := r.env.DBus(dbusBase+"/Settings", "name.giacomofurlan.ArctisManager.Next.Settings", member, timeout)
	if err != nil {
		var de *DBusError
		switch {
		case errors.Is(err, ErrTimeout):
			return errObj("dbus_timeout (is asm-daemon running?)")
		case errors.As(err, &de):
			return errObj("dbus_error: " + pyfmt.Repr(de.Body))
		}
		return errObj("dbus_error: " + osErrRepr(err))
	}
	v, err := pwconf.JSONLoads(body)
	if err != nil {
		return errObj("dbus_error: " + pyJSONDecodeRepr(body))
	}
	return v
}

// printHardwareEqReadback is print_hardware_eq_readback.
func (r *runCtx) printHardwareEqReadback(res any) int {
	if !pyTruthy(objGetDef(res, "ok", nil)) {
		errv := objGetDef(res, "error", "unknown_error")
		switch errv {
		case "unsupported":
			r.println("This headset's profile does not declare an EQ read-back command.")
			r.println("Either it has no on-device parametric EQ ASM can drive, or nobody has confirmed the read-back opcodes against its own spec yet.")
		case "no_device":
			r.println("No headset detected by asm-daemon. Is it connected and is asm-daemon running?")
		default:
			r.println("Could not read the EQ back from the headset: " + pyStr(errv))
		}
		return 1
	}
	conn := objGetDef(res, "connection_type", pwconf.Int("0"))
	n, ok := pyIntOf(conn)
	if !ok {
		r.crashMsg("ValueError: Unknown format code 'x' for object of type '" + pyTypeName(conn) + "'")
	}
	r.println(fmt.Sprintf("Queried connection_type=0x%s (0x00 = wireless — the slot the Custom EQ sliders write to)", pyHex02(n)))
	r.println("")
	bands := objGetDef(res, "bands", nil)
	if bands == nil {
		r.println("Bands: NO REPLY (" + pyStr(objGetDef(res, "bands_error", "unknown")) + ")")
		r.println("  The headset never answered the get_eq_preset_data (0x32) query. If the Custom EQ write also goes unacknowledged, this")
		r.println("  points at a transport/USB problem rather than the headset ignoring a curve it actually received.")
	} else {
		r.println(fmt.Sprintf("%4s  %9s  %9s  %6s  Filter type", "Band", "Freq (Hz)", "Gain (dB)", "Q"))
		list, _ := bands.([]any)
		for i, b := range list {
			gain, err := formatFixed(objGetDef(b, "gain_db", nil), 9, 1, true)
			if err != nil {
				r.crashMsg("ValueError: " + err.Error())
			}
			q, err := formatFixed(objGetDef(b, "q", nil), 6, 2, false)
			if err != nil {
				r.crashMsg("ValueError: " + err.Error())
			}
			r.println(fmt.Sprintf("%4d  %s  %s  %s  %s", i+1, formatRight(objGetDef(b, "frequency", nil), 9),
				gain, q, pyStr(objGetDef(b, "filter_type", nil))))
		}
	}
	r.println("")
	name, hasName := objGet(res, "name")
	if !hasName || name == nil {
		r.println("Preset name: NO REPLY (" + pyStr(objGetDef(res, "name_error", "unknown")) + ")")
	} else {
		r.println("Preset name: " + pyRepr(name) + "  preset_type=" + pyStr(objGetDef(res, "preset_type", nil)) + " (0=builtin, 1=custom)")
	}
	for _, lk := range [][2]string{{"Bands", "bands_raw"}, {"Name", "name_raw"}} {
		raw := objGetDef(res, lk[1], nil)
		if pyTruthy(raw) {
			r.println("")
			r.println(lk[0] + " raw reply (please include this when reporting):")
			r.println("  " + pyStr(raw))
		}
	}
	if bands != nil {
		return 0
	}
	return 1
}

// pyHex02 is f'{n:02x}'.
func pyHex02(n int64) string {
	if n < 0 {
		return "-" + fmt.Sprintf("%02x", -n)
	}
	return fmt.Sprintf("%02x", n)
}

// ── probe ───────────────────────────────────────────────────────────────────

const noAnswerHint = "No query got any answer from the headset. Common causes:\n" +
	"  - the headset is switched off or out of range of its base/dongle;\n" +
	"  - another program holds the device (HeadsetControl, OpenRGB, a vendor\n" +
	"    tool): close it and run the probe again."

func probeEntryAnswered(e any) bool {
	return pyTruthy(objGetDef(e, "frames", nil)) || pyTruthy(objGetDef(e, "feature", nil))
}

func probeUnanswered(res any) bool {
	replies, _ := objGetDef(res, "replies", nil).([]any)
	if len(replies) == 0 {
		return false
	}
	for _, e := range replies {
		if probeEntryAnswered(e) {
			return false
		}
	}
	return true
}

func hexBytes(s string) ([]int, error) {
	var out []int
	for _, f := range strings.Fields(s) {
		n, err := strconv.ParseInt(f, 16, 64)
		if err != nil {
			return nil, err
		}
		out = append(out, int(n))
	}
	return out, nil
}

// probeFieldValues is probe_field_values: nil when no frame answers.
func probeFieldValues(entry any) (*pwconf.Object, error) {
	sent := pyStr(objGetDef(entry, "sent", ""))
	fs := strings.Fields(sent)
	if len(fs) == 0 {
		return nil, errors.New("IndexError: list index out of range")
	}
	opcode, err := strconv.ParseInt(fs[len(fs)-1], 16, 64)
	if err != nil {
		return nil, err
	}
	var frames [][]int
	if fl, ok := objGetDef(entry, "frames", nil).([]any); ok {
		for _, f := range fl {
			b, err := hexBytes(pyStr(f))
			if err != nil {
				return nil, err
			}
			frames = append(frames, b)
		}
	}
	if feat := objGetDef(entry, "feature", nil); pyTruthy(feat) {
		b, err := hexBytes(pyStr(feat))
		if err != nil {
			return nil, err
		}
		frames = append([][]int{b}, frames...)
	}
	fields, _ := objGetDef(entry, "fields", nil).(*pwconf.Object)
	for _, frame := range frames {
		start := -1
		for _, p := range []int{0, 1} {
			if len(frame) > p && int64(frame[p]) == opcode {
				start = p
				break
			}
		}
		if start < 0 {
			continue
		}
		values := pwconf.NewObject()
		if fields != nil {
			for _, name := range fields.Keys {
				where := fields.M[name]
				var at, size int64
				if n, ok := pyIntOf(where); ok {
					at, size = n, 1
				} else if l, ok := where.([]any); ok && len(l) == 2 {
					at, _ = pyIntOf(l[0])
					size, _ = pyIntOf(l[1])
				} else {
					return nil, errors.New("ValueError: bad field")
				}
				raw := pySlice(frame, int64(start)+at, int64(start)+at+size)
				if int64(len(raw)) < size {
					continue
				}
				switch {
				case size == 6 && strings.Contains(name, "eq_band"):
					values.Set(name, eqBandText(raw))
				case size > 4:
					bs := make([]byte, len(raw))
					for i, x := range raw {
						bs[i] = byte(x)
					}
					if i := strings.IndexByte(string(bs), 0); i >= 0 {
						bs = bs[:i]
					}
					values.Set(name, strings.ToValidUTF8(string(bs), "�"))
				default:
					var n int64
					for i := len(raw) - 1; i >= 0; i-- {
						n = n<<8 | int64(raw[i])
					}
					values.Set(name, pwconf.Int(strconv.FormatInt(n, 10)))
				}
			}
		}
		return values, nil
	}
	return nil, nil
}

// pySlice is frame[a:b] with Python's clamping of out-of-range and
// negative indices.
func pySlice(xs []int, a, b int64) []int {
	n := int64(len(xs))
	norm := func(i int64) int64 {
		if i < 0 {
			i += n
			if i < 0 {
				i = 0
			}
		}
		if i > n {
			i = n
		}
		return i
	}
	a, b = norm(a), norm(b)
	if a >= b {
		return nil
	}
	return xs[a:b]
}

// eqBandText is _eq_band_text over hardware_eq.decode_band.
func eqBandText(raw []int) string {
	freq := raw[0] | raw[1]<<8
	ft := raw[2]
	gain := float64(int8(byte(raw[3]))) / 10
	q := float64(raw[4]|raw[5]<<8) / 1000
	g := strconv.FormatFloat(gain, 'f', 1, 64)
	if !strings.HasPrefix(g, "-") {
		g = "+" + g
	}
	return fmt.Sprintf("%d Hz, type %d, %s dB, Q %s", freq, ft, g, pyfmt.Float(q))
}

// printProbe is print_probe.
func (r *runCtx) printProbe(res any) {
	if probeUnanswered(res) {
		r.println(noAnswerHint)
	}
	replies, _ := objGetDef(res, "replies", nil).([]any)
	for _, e := range replies {
		r.println("\n" + pyStr(objGetDef(e, "name", nil)) + "  (sent " + pyStr(objGetDef(e, "sent", nil)) + ")")
		var values *pwconf.Object
		if pyTruthy(objGetDef(e, "fields", nil)) {
			v, err := probeFieldValues(e)
			if err != nil {
				r.crashMsg(err.Error())
			}
			values = v
		}
		if values != nil && values.Len() > 0 {
			width := 0
			for _, k := range values.Keys {
				width = max(width, rlen(k))
			}
			for _, k := range values.Keys {
				r.println("  " + padRight(k, width) + "  " + pyStr(values.M[k]))
			}
			continue
		}
		var raw []any
		if f := objGetDef(e, "feature", nil); pyTruthy(f) {
			raw = append(raw, f)
		}
		if fl, ok := objGetDef(e, "frames", nil).([]any); ok {
			raw = append(raw, fl...)
		}
		if len(raw) == 0 {
			r.println("  no reply")
		}
		if len(raw) > 3 {
			raw = raw[:3]
		}
		for _, f := range raw {
			s := []rune(pyStr(f))
			ell := ""
			if len(s) > 95 {
				s, ell = s[:95], "…"
			}
			r.println("  " + string(s) + ell)
		}
	}
}

// probe is `asm-cli tools probe`.
func (r *runCtx) probe(output string) int {
	res := r.callJSONMethod("ProbeDevice", 60*time.Second)
	if !pyTruthy(objGetDef(res, "ok", nil)) {
		r.println("Probe failed: " + pyStr(objGetDef(res, "error", "unknown_error")))
		return 1
	}
	if err := os.WriteFile(output, []byte(jsonIndent2(res)), 0o666); err != nil {
		r.crash(err)
	}
	replies, _ := objGetDef(res, "replies", nil).([]any)
	answered := 0
	for _, e := range replies {
		if probeEntryAnswered(e) {
			answered++
		}
	}
	r.printProbe(res)
	r.println(fmt.Sprintf("\n%s: %d/%d queries answered.", pyStr(objGetDef(res, "device", nil)), answered, len(replies)))
	r.println("Saved to " + output + " — please attach this file to the GitHub issue.")
	return 0
}

// ── USB enumeration (pyusb over libusb, read from sysfs) ────────────────────

type usbEndpoint struct {
	addr, attrs int
	maxPacket   int
}

type usbInterface struct {
	number, alt, class int
	endpoints          []usbEndpoint
}

type usbConfig struct {
	value      int
	interfaces []usbInterface
}

type usbDevice struct {
	name          string // sysfs name, e.g. 6-5.4
	bus, address  int
	vendor, prod  int
	configs       []usbConfig
	dir           string
	realpath      string
	portNumbersOK bool
}

func readSysInt(path string, base int) (int, bool) {
	b, err := os.ReadFile(path)
	if err != nil {
		return 0, false
	}
	n, err := strconv.ParseInt(strings.TrimSpace(string(b)), base, 64)
	return int(n), err == nil
}

func parseDescriptors(raw []byte) (vendor, product int, configs []usbConfig, ok bool) {
	if len(raw) < 18 {
		return 0, 0, nil, false
	}
	vendor = int(binary.LittleEndian.Uint16(raw[8:10]))
	product = int(binary.LittleEndian.Uint16(raw[10:12]))
	off := 18
	for off+4 <= len(raw) {
		total := int(binary.LittleEndian.Uint16(raw[off+2 : off+4]))
		if raw[off+1] != 2 || total < 9 {
			break
		}
		end := min(off+total, len(raw))
		cfg := usbConfig{value: int(raw[off+5])}
		p := off + int(raw[off])
		var cur *usbInterface
		for p+2 <= end {
			l := int(raw[p])
			if l < 2 || p+l > end {
				break
			}
			switch raw[p+1] {
			case 4: // interface
				if l >= 9 {
					cfg.interfaces = append(cfg.interfaces, usbInterface{number: int(raw[p+2]), alt: int(raw[p+3]), class: int(raw[p+5])})
					cur = &cfg.interfaces[len(cfg.interfaces)-1]
				}
			case 5: // endpoint
				if cur != nil && l >= 7 {
					cur.endpoints = append(cur.endpoints, usbEndpoint{addr: int(raw[p+2]), attrs: int(raw[p+3]),
						maxPacket: int(binary.LittleEndian.Uint16(raw[p+4 : p+6]))})
				}
			}
			p += l
		}
		configs = append(configs, cfg)
		off += total
	}
	return vendor, product, configs, true
}

// usbDevices is usb.core.find(find_all=True) in libusb's order: udev
// enumerates by syspath and libusb prepends each device, so the list is the
// reverse of the sorted sysfs paths.
func (r *runCtx) usbDevices() []usbDevice {
	entries, err := os.ReadDir(r.env.SysUSB)
	if err != nil {
		return nil
	}
	var out []usbDevice
	for _, e := range entries {
		if strings.Contains(e.Name(), ":") {
			continue
		}
		dir := filepath.Join(r.env.SysUSB, e.Name())
		raw, err := os.ReadFile(filepath.Join(dir, "descriptors"))
		if err != nil {
			continue
		}
		v, p, cfgs, ok := parseDescriptors(raw)
		if !ok {
			continue
		}
		bus, _ := readSysInt(filepath.Join(dir, "busnum"), 10)
		addr, _ := readSysInt(filepath.Join(dir, "devnum"), 10)
		real, err := filepath.EvalSymlinks(dir)
		if err != nil {
			real = dir
		}
		out = append(out, usbDevice{name: e.Name(), bus: bus, address: addr, vendor: v, prod: p, configs: cfgs,
			dir: dir, realpath: real, portNumbersOK: strings.Contains(e.Name(), "-")})
	}
	sort.Slice(out, func(i, j int) bool { return out[i].realpath > out[j].realpath })
	return out
}

func (r *runCtx) findUSB(vendor int) []usbDevice {
	var out []usbDevice
	for _, d := range r.usbDevices() {
		if d.vendor == vendor {
			out = append(out, d)
		}
	}
	return out
}

func (r *runCtx) usbNode(d usbDevice) string {
	return filepath.Join(r.env.DevUSB, fmt.Sprintf("%03d", d.bus), fmt.Sprintf("%03d", d.address))
}

// usbString is device.manufacturer / device.product: the string descriptor
// the kernel cached, read only when the device node can be opened (libusb
// needs it); "None" when the device has no such string.
func (r *runCtx) usbString(d usbDevice, attr string) (string, bool) {
	if !access(r.usbNode(d), unix.R_OK|unix.W_OK) {
		return "", false
	}
	b, err := os.ReadFile(filepath.Join(d.dir, attr))
	if err != nil {
		return "None", true
	}
	return strings.TrimRight(string(b), "\n"), true
}

func endpointType(attrs int) string {
	switch attrs & 3 {
	case 0:
		return "Control"
	case 1:
		return "Isochronous"
	case 2:
		return "Bulk"
	}
	return "Interrupt"
}

// arctisUSBInfo is cli_tools.arctis_usb_info.
func (r *runCtx) arctisUSBInfo(vendor, ifClass int) {
	devs := r.findUSB(vendor)
	if len(devs) == 0 {
		r.crashMsg(fmt.Sprintf("ValueError: No devices found with vendor ID %s", pyHex4(vendor)))
	}
	for _, d := range devs {
		manufacturer, ok1 := r.usbString(d, "manufacturer")
		product, ok2 := r.usbString(d, "product")
		if !ok1 || !ok2 {
			manufacturer = "(no permission)"
			product = "(name unreadable — see 'USB device access' below)"
		}
		r.println(fmt.Sprintf("%s %s (%04x:%04x)", manufacturer, product, d.vendor, d.prod))
		for _, c := range d.configs {
			r.println(fmt.Sprintf("\tConfiguration: %d", c.value))
			for _, i := range c.interfaces {
				if i.class != ifClass {
					continue
				}
				r.println(fmt.Sprintf("\t\tHID interface (num : alt): %d : %d", i.number, i.alt))
				for _, ep := range i.endpoints {
					dir := "OUT"
					if ep.addr&0x80 != 0 {
						dir = "IN"
					}
					r.println(fmt.Sprintf("\t\t\tEndpoint: %02x Dir=%s Type=%s MaxPacketSize=%d ",
						ep.addr, dir, endpointType(ep.attrs), ep.maxPacket))
				}
			}
		}
	}
}
