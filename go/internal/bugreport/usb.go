package bugreport

import (
	"fmt"
	"path/filepath"
	"regexp"
	"strings"
	"time"

	"golang.org/x/sys/unix"

	"github.com/loteran/arctis-sound-manager/go/internal/hidraw"
	"github.com/loteran/arctis-sound-manager/go/internal/pwconf"
)

const steelseriesVID = "1038"

// SysUSB / DevUSB are the default roots of _usb_access / _usb_access_info.
const (
	SysUSB = "/sys/bus/usb/devices"
	DevUSB = "/dev/bus/usb"
)

var hidChildRE = regexp.MustCompile(`^[0-9A-Fa-f]{4}:[0-9A-Fa-f]{4}:[0-9A-Fa-f]{4}\.[0-9A-Fa-f]{4}$`)

// kernelDriverForInterface is kernel_driver_for_interface.
func (s *Sys) kernelDriverForInterface(dir string) string {
	if !s.isDir(dir) {
		return ""
	}
	children, err := s.listDir(dir)
	if err != nil {
		return ""
	}
	target := dir
	for _, c := range children {
		if hidChildRE.MatchString(filepath.Base(c)) {
			target = c
			break
		}
	}
	t, err := s.readlink(filepath.Join(target, "driver"))
	if err != nil {
		return ""
	}
	return filepath.Base(t)
}

// UsagePageOfDescriptor is usage_page_of_descriptor (-1 = none).
func UsagePageOfDescriptor(raw []byte) int {
	if len(raw) >= 3 && raw[0] == 0x06 {
		return int(raw[1]) | int(raw[2])<<8
	}
	if len(raw) >= 2 && raw[0] == 0x05 {
		return int(raw[1])
	}
	return -1
}

func (s *Sys) usagePageForInterface(dir string) int {
	for _, d := range s.glob(dir, "*/report_descriptor") {
		b, err := s.readFile(d)
		if err != nil {
			return -1
		}
		if p := UsagePageOfDescriptor(b); p >= 0 {
			return p
		}
	}
	return -1
}

func (s *Sys) readStrip(path string) (string, error) {
	t, err := s.readText(path)
	if err != nil {
		return "", err
	}
	return strip(t), nil
}

// UsbAccess is _usb_access(rules_paths, sys_root, dev_root).
func (s *Sys) UsbAccess(rulesPaths []string, sysRoot, devRoot string) string {
	var out []string
	for _, p := range rulesPaths {
		st, err := s.stat(p)
		if err != nil {
			out = append(out, fmt.Sprintf("%s: cannot stat (%s)", p, errStr(err)))
			continue
		}
		flag := ""
		if st.Mode&0o044 == 0 {
			flag = "   <-- not world-readable: udev ignores it"
		}
		out = append(out, fmt.Sprintf("%s: mode %s uid %d gid %d%s", p, octMode(st.Mode), st.Uid, st.Gid, flag))
	}

	found := 0
	var entries []string
	if s.isDir(sysRoot) {
		var err error
		entries, err = s.listDir(sysRoot)
		if err != nil {
			out = append(out, fmt.Sprintf("(cannot list %s: %s)", sysRoot, errStr(err)))
		}
	}
	for _, dev := range entries {
		vid, err := s.readStrip(filepath.Join(dev, "idVendor"))
		if err != nil {
			continue
		}
		if strings.ToLower(vid) != steelseriesVID {
			continue
		}
		found++
		read := func(name string) string {
			v, err := s.readStrip(filepath.Join(dev, name))
			if err != nil {
				return "?"
			}
			return v
		}
		name := filepath.Base(dev)
		pid, product := read("idProduct"), read("product")
		busnum, devnum := read("busnum"), read("devnum")
		out = append(out, "", fmt.Sprintf("%s: %s:%s %s", name, vid, pid, product))

		if ifaces := s.glob(sysRoot, name+":*"); len(ifaces) > 0 {
			out = append(out, "  interfaces:")
			for _, iface := range ifaces {
				num, err := s.readStrip(filepath.Join(iface, "bInterfaceNumber"))
				if err != nil {
					num = "?"
				}
				drv := s.kernelDriverForInterface(iface)
				cls, err := s.readStrip(filepath.Join(iface, "bInterfaceClass"))
				if err != nil {
					cls = "??"
				}
				page := s.usagePageForInterface(iface)
				pageTxt := "not readable"
				if page >= 0 {
					pageTxt = fmt.Sprintf("0x%04x", page)
					if page >= 0xFF00 {
						pageTxt += " (vendor)"
					}
				}
				if drv == "" {
					drv = "(none — unclaimed)"
				}
				out = append(out, fmt.Sprintf("    %s (bInterfaceNumber %s): class=0x%s usage_page=%s driver=%s",
					filepath.Base(iface), num, cls, pageTxt, drv))
			}
		}

		if !isDigits(busnum) || !isDigits(devnum) {
			out = append(out, "  (no bus/dev number: cannot locate the device node)")
			continue
		}
		b, _ := pyInt(busnum)
		d, _ := pyInt(devnum)
		node := filepath.Join(devRoot, fmt.Sprintf("%03d", b), fmt.Sprintf("%03d", d))
		st, err := s.stat(node)
		if err != nil {
			out = append(out, fmt.Sprintf("  node %s: cannot stat (%s)", node, errStr(err)))
			continue
		}
		out = append(out, fmt.Sprintf("  node %s: mode %s uid %d gid %d", node, octMode(st.Mode), st.Uid, st.Gid))

		acl := s.runOut([]string{"getfacl", "-p", node}, 5*time.Second)
		if acl == "" {
			out = append(out, "  acl: getfacl unavailable (install acl to include this)")
		} else {
			var named []string
			for _, ln := range splitlines(acl) {
				ln = strip(ln)
				if strings.HasPrefix(ln, "user:") && !strings.HasPrefix(ln, "user::") {
					named = append(named, ln)
				}
			}
			if len(named) > 0 {
				for _, e := range named {
					out = append(out, "  acl "+e)
				}
			} else {
				out = append(out, "  acl: no named user entry  <-- uaccess never tagged this device")
			}
		}
		w := "NO  <-- this is the popup"
		if s.access(node, unix.W_OK) {
			w = "yes"
		}
		out = append(out, "  writable by this process: "+w)

		tags := s.runOut([]string{"udevadm", "info", "--query=property", "--path=" + filepath.Join(sysRoot, name)}, 5*time.Second)
		for _, line := range splitlines(tags) {
			for _, p := range []string{"TAGS=", "CURRENT_TAGS=", "ID_VENDOR_ID=", "ID_MODEL_ID="} {
				if strings.HasPrefix(line, p) {
					out = append(out, "  "+line)
					break
				}
			}
		}
	}
	if found == 0 {
		out = append(out, "", "No SteelSeries device (vendor "+steelseriesVID+") is enumerated on "+
			"this system, the dongle is unplugged, or the kernel did not bind it.")
	}
	return strip(strings.Join(out, "\n"))
}

// UsbAccessInfo is _usb_access_info(sys_usb).
func (s *Sys) UsbAccessInfo(sysUSB string) string {
	var lines []string
	chosen := "libusb"
	if g := s.general(); g != nil {
		if v, ok := asInt(g["usb_transport"]); ok && v == 1 {
			chosen = "hidraw"
		}
	} else {
		lines = append(lines, "setting: (unreadable: OSError('general_settings.yaml'))")
	}
	lines = append(lines, "chosen in Settings: "+chosen)

	statePath := filepath.Join(s.Home, ".config", "arctis_manager", "usb_transport_state.json")
	if s.isFile(statePath) {
		txt, err := s.readText(statePath)
		var st *pwconf.Object
		if err == nil {
			v, jerr := pwconf.JSONLoads(txt)
			if jerr != nil {
				err = jerr
			} else if st = obj(v); st == nil {
				err = fmt.Errorf("AttributeError(\"'%T' object has no attribute 'get'\")", v)
			}
		}
		if err != nil {
			lines = append(lines, "active (daemon): (unreadable: "+exceptionRepr(err)+")")
		} else {
			lines = append(lines, fmt.Sprintf("active (daemon): %s for %s, recorded %s",
				pyStr(st.Get("active", nil)), pyStr(st.Get("device", nil)),
				s.localtime(st.Get("time", pwconf.Int("0")))))
			if fr := st.Get("fallback_reason", nil); pwconf.Truthy(fr) {
				lines = append(lines, "fell back to libusb: "+pyStr(fr))
			}
			nodes := obj(or(st.Get("nodes", nil), nil))
			numberedMap := obj(or(st.Get("numbered_reports", nil), nil))
			if nodes != nil {
				for _, iface := range nodes.Keys {
					kind := "unnumbered"
					if pwconf.Truthy(numberedMap.Get(iface, nil)) {
						kind = "numbered"
					}
					lines = append(lines, fmt.Sprintf("  opened interface %s -> %s (%s reports)", iface, pyStr(nodes.M[iface]), kind))
				}
			}
		}
	} else {
		lines = append(lines, "active (daemon): (no state file: the daemon has not acquired a headset "+
			"since this was added)")
	}

	var devices []string
	all, err := s.listDir(sysUSB)
	if err != nil {
		lines = append(lines, "sysfs: (unreadable: "+errRepr(err)+")")
	}
	for _, d := range all {
		if strings.Contains(filepath.Base(d), ":") || !s.isFile(filepath.Join(d, "idVendor")) {
			continue
		}
		if v, err := s.readStrip(filepath.Join(d, "idVendor")); err == nil && v == steelseriesVID {
			devices = append(devices, d)
		}
	}
	for _, dev := range devices {
		name := filepath.Base(dev)
		pid, _ := s.readStrip(filepath.Join(dev, "idProduct"))
		lines = append(lines, fmt.Sprintf("%s: 1038:%s", name, pid))
		if chosen == "libusb" {
			lines = append(lines, s.usbfsLine(dev))
		}
		for _, intf := range s.glob(filepath.Dir(dev), name+":*") {
			cls, err := s.readStrip(filepath.Join(intf, "bInterfaceClass"))
			if err != nil || cls != "03" {
				continue
			}
			numTxt, err := s.readText(filepath.Join(intf, "bInterfaceNumber"))
			if err != nil {
				continue
			}
			num, ok := parseHexInt(numTxt)
			if !ok {
				continue
			}
			driver := "none"
			if s.exists(filepath.Join(intf, "driver")) {
				if t, err := s.readlink(filepath.Join(intf, "driver")); err == nil {
					driver = filepath.Base(t)
				}
			}
			hidraws := s.glob(intf, "*/hidraw/hidraw*")
			if chosen == "libusb" {
				note := ""
				if driver == "none" || driver == "usbfs" {
					note = "(ASM detached it — expected)"
				}
				lines = append(lines, strings.TrimRight(fmt.Sprintf("  interface %d: driver=%s %s", num, driver, note), " \t\n\r\v\f"))
				continue
			}
			if len(hidraws) == 0 {
				lines = append(lines, fmt.Sprintf("  interface %d: driver=%s, no hidraw node", num, driver))
				continue
			}
			for _, hid := range hidraws {
				node := filepath.Join("/dev", filepath.Base(hid))
				var perm string
				if st, err := s.stat(node); err != nil {
					perm = "(stat failed: " + errRepr(err) + ")"
				} else {
					access := "NO ACCESS"
					if s.access(node, unix.R_OK|unix.W_OK) {
						access = "rw"
					}
					perm = fmt.Sprintf("mode %s uid %d gid %d, this process: %s", filemode(st.Mode), st.Uid, st.Gid, access)
				}
				reports := "descriptor unreadable"
				if b, err := s.readFile(filepath.Join(hid, "device", "report_descriptor")); err == nil {
					reports = "unnumbered"
					if hidraw.DescriptorUsesReportIDs(b) {
						reports = "numbered"
					}
				}
				lines = append(lines, fmt.Sprintf("  interface %d: driver=%s, %s %s, %s reports", num, driver, node, perm, reports))
			}
		}
	}
	if len(devices) == 0 {
		lines = append(lines, "(no SteelSeries USB device found in sysfs)")
	}
	return strings.Join(lines, "\n")
}

func (s *Sys) usbfsLine(dev string) string {
	node := ""
	fail := func(e string) string {
		n := node
		if n == "" {
			n = "node"
		}
		return "  usbfs " + n + ": (unreadable: " + e + ")"
	}
	bt, err := s.readText(filepath.Join(dev, "busnum"))
	if err != nil {
		return fail(errRepr(err))
	}
	busnum, ok := pyInt(bt)
	if !ok {
		return fail(valueErrorRepr(bt))
	}
	dt, err := s.readText(filepath.Join(dev, "devnum"))
	if err != nil {
		return fail(errRepr(err))
	}
	devnum, ok := pyInt(dt)
	if !ok {
		return fail(valueErrorRepr(dt))
	}
	node = fmt.Sprintf("/dev/bus/usb/%03d/%03d", busnum, devnum)
	st, err := s.stat(node)
	if err != nil {
		return fail(errRepr(err))
	}
	w := "NO"
	if s.access(node, unix.W_OK) {
		w = "yes"
	}
	return fmt.Sprintf("  usbfs %s: mode %s uid %d gid %d, writable by this process: %s", node, filemode(st.Mode), st.Uid, st.Gid, w)
}

func valueErrorRepr(s string) string {
	return "ValueError(" + pyRepr("invalid literal for int() with base 10: "+pyRepr(s)) + ")"
}

func exceptionRepr(err error) string {
	if _, ok := errnoOf(err); ok {
		return errRepr(err)
	}
	return "JSONDecodeError(" + pyRepr(err.Error()) + ")"
}

// parseHexInt is int(text, 16).
func parseHexInt(t string) (int, bool) {
	t = strip(t)
	t = strings.TrimPrefix(strings.TrimPrefix(t, "0x"), "0X")
	t = strings.ReplaceAll(t, "_", "")
	if t == "" {
		return 0, false
	}
	n := 0
	for _, c := range strings.ToLower(t) {
		switch {
		case c >= '0' && c <= '9':
			n = n*16 + int(c-'0')
		case c >= 'a' && c <= 'f':
			n = n*16 + int(c-'a'+10)
		default:
			return 0, false
		}
	}
	return n, true
}

// asInt is int(x or 0) for a settings value.
func asInt(v any) (int, bool) {
	switch x := v.(type) {
	case nil:
		return 0, true
	case bool:
		if x {
			return 1, true
		}
		return 0, true
	case int:
		return x, true
	case int64:
		return int(x), true
	case float64:
		return int(x), true
	case string:
		if x == "" {
			return 0, true
		}
		return pyInt(x)
	}
	return 0, false
}

// localtime is time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(t)).
func (s *Sys) localtime(v any) string {
	var secs float64
	switch x := v.(type) {
	case pwconf.Int:
		n, _ := pyInt(string(x))
		secs = float64(n)
	case float64:
		secs = x
	case bool:
		if x {
			secs = 1
		}
	}
	sec := int64(secs)
	if float64(sec) > secs {
		sec--
	}
	return time.Unix(sec, 0).In(s.loc()).Format("2006-01-02 15:04:05")
}

// usbResumeResetInfo is _usb_resume_reset_info. Go port: the device's sysfs
// directory is found by scanning sysfs for the first SteelSeries device
// instead of asking pyusb for its bus/port numbers (same "<bus>-<ports>"
// directory either way).
func (s *Sys) usbResumeResetInfo() string {
	var lines []string
	dir := ""
	if all, err := s.listDir(SysUSB); err == nil {
		for _, d := range all {
			if strings.Contains(filepath.Base(d), ":") {
				continue
			}
			if v, err := s.readStrip(filepath.Join(d, "idVendor")); err == nil && strings.ToLower(v) == steelseriesVID {
				dir = d
				break
			}
		}
	}
	if dir == "" {
		dir = "(no device / unresolved)"
	}
	lines = append(lines, "sysfs path: "+dir)

	statePath := filepath.Join(s.Home, ".config", "arctis_manager", "usb_resume_reset_state.json")
	if s.isFile(statePath) {
		txt, err := s.readText(statePath)
		var st *pwconf.Object
		if err == nil {
			v, jerr := pwconf.JSONLoads(txt)
			if jerr != nil {
				err = jerr
			} else if st = obj(v); st == nil {
				err = fmt.Errorf("not a dict")
			}
		}
		if err != nil {
			lines = append(lines, "reset attempts: (error reading state file: "+exceptionRepr(err)+")")
		} else {
			lines = append(lines, "reset attempts (lifetime): "+pyStr(st.Get("attempts", pwconf.Int("0"))))
			lines = append(lines, fmt.Sprintf("last attempt: reason=%s success=%s epoch=%s",
				pyStr(st.Get("last_reason", nil)), pyStr(st.Get("last_success", nil)), pyStr(st.Get("last_attempt_epoch", nil))))
		}
	} else {
		lines = append(lines, "reset attempts: none recorded (file absent)")
	}
	return strings.Join(lines, "\n")
}

// alsaPcmState is _alsa_pcm_state.
func (s *Sys) alsaPcmState() string {
	var lines []string
	for _, status := range s.glob("/proc/asound", "card*/pcm*/sub*/status") {
		t, err := s.readText(status)
		if err != nil {
			lines = append(lines, status+": (could not read: "+errRepr(err)+")")
			continue
		}
		first := splitlines(strip(t))
		f := "(empty)"
		if len(first) > 0 {
			f = first[0]
		}
		lines = append(lines, status+": "+f)
	}
	if len(lines) == 0 {
		return "(no PCM status files — no ALSA cards?)"
	}
	return strings.Join(lines, "\n")
}
