// Package hidraw talks to a headset's vendor HID interface through
// /dev/hidrawN, the same transport the Python daemon uses for the Nova 7.
package hidraw

import (
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"
	"unsafe"

	"golang.org/x/sys/unix"
)

// Node is one hidraw device node of a USB interface.
type Node struct {
	Path      string
	VendorID  int
	ProductID int
	Interface int
	// USBPath is the USB device's sysfs name, "<bus>-<port>.<port>".
	USBPath string
}

// Identity is core.py's _device_identity: vid:pid@bus-ports.
func (n Node) Identity() string {
	base := fmt.Sprintf("%04x:%04x", n.VendorID, n.ProductID)
	if n.USBPath != "" {
		return base + "@" + n.USBPath
	}
	return base
}

// Scan lists every hidraw node with its USB ids and interface number.
func Scan() ([]Node, error) {
	entries, err := os.ReadDir("/sys/class/hidraw")
	if err != nil {
		return nil, err
	}
	var nodes []Node
	for _, e := range entries {
		dev, err := filepath.EvalSymlinks(filepath.Join("/sys/class/hidraw", e.Name(), "device"))
		if err != nil {
			continue
		}
		// .../<busnum>:<VVVV>:<PPPP>.<seq>
		base := filepath.Base(dev)
		parts := strings.Split(strings.SplitN(base, ".", 2)[0], ":")
		if len(parts) != 3 {
			continue
		}
		var vid, pid, iface int
		fmt.Sscanf(parts[1], "%x", &vid)
		fmt.Sscanf(parts[2], "%x", &pid)
		b, err := os.ReadFile(filepath.Join(dev, "..", "bInterfaceNumber"))
		if err != nil {
			continue
		}
		fmt.Sscanf(strings.TrimSpace(string(b)), "%x", &iface)
		usbPath := strings.SplitN(filepath.Base(filepath.Dir(dev)), ":", 2)[0]
		nodes = append(nodes, Node{Path: "/dev/" + e.Name(), VendorID: vid, ProductID: pid, Interface: iface, USBPath: usbPath})
	}
	sort.Slice(nodes, func(i, j int) bool { return nodes[i].Path < nodes[j].Path })
	return nodes, nil
}

// Find returns the node of vid:pid's interface iface.
func Find(vid, pid, iface int) (Node, bool) {
	nodes, _ := Scan()
	for _, n := range nodes {
		if n.VendorID == vid && n.ProductID == pid && n.Interface == iface {
			return n, true
		}
	}
	return Node{}, false
}

// Device is an open hidraw node.
type Device struct {
	mu       sync.Mutex
	f        *os.File
	path     string
	numbered bool
	padLen   int
	filler   byte
	feature  bool
	closed   bool
	// Locate finds the interface's current node after another program
	// re-bound the HID driver (hidraw_transport.reopen, #383).
	Locate func() (string, bool)
}

// ErrGone means the node disappeared (dongle unplugged or re-enumerated).
var ErrGone = errors.New("hidraw device gone")

// Open opens path for commands. Frames are padded at the end to padLen with
// filler (core.py ignores the padding position). Whether the interface
// numbers its reports comes from its report descriptor, like
// hidraw_transport.py. feature: command_transport ctrl_feature.
func Open(path string, padLen int, filler byte, feature bool) (*Device, error) {
	f, err := os.OpenFile(path, os.O_RDWR|unix.O_CLOEXEC, 0)
	if err != nil {
		return nil, err
	}
	return &Device{f: f, path: path, numbered: readNumbered(path), padLen: padLen, filler: filler, feature: feature}, nil
}

func readNumbered(path string) bool {
	d, err := os.ReadFile(filepath.Join("/sys/class/hidraw", filepath.Base(path), "device", "report_descriptor"))
	if err != nil {
		return true
	}
	return DescriptorUsesReportIDs(d)
}

// DescriptorUsesReportIDs walks the HID items for a Report ID item.
func DescriptorUsesReportIDs(d []byte) bool {
	for i := 0; i < len(d); {
		prefix := d[i]
		if prefix == 0xFE {
			if i+1 >= len(d) {
				break
			}
			i += 3 + int(d[i+1])
			continue
		}
		size := []int{0, 1, 2, 4}[prefix&0x03]
		if prefix&0xFC == 0x84 {
			return true
		}
		i += 1 + size
	}
	return false
}

func (d *Device) Close() error {
	d.mu.Lock()
	defer d.mu.Unlock()
	d.closed = true
	return d.f.Close()
}

// stale: the node we hold is no longer the interface's node.
func (d *Device) stale() bool {
	var held, cur unix.Stat_t
	if unix.Fstat(int(d.f.Fd()), &held) != nil {
		return true
	}
	if unix.Stat(d.path, &cur) != nil {
		return true
	}
	return held.Nlink == 0 || held.Ino != cur.Ino || held.Rdev != cur.Rdev
}

// reopen opens the interface's new node onto the same fd number.
func (d *Device) reopen() bool {
	if d.Locate == nil || !d.stale() {
		return false
	}
	deadline := time.Now().Add(2 * time.Second)
	for {
		if path, ok := d.Locate(); ok {
			nf, err := os.OpenFile(path, os.O_RDWR|unix.O_CLOEXEC, 0)
			if err == nil {
				err = unix.Dup3(int(nf.Fd()), int(d.f.Fd()), unix.O_CLOEXEC)
				nf.Close()
				if err != nil {
					return false
				}
				d.path = path
				d.numbered = readNumbered(path)
				return true
			}
		}
		if time.Now().After(deadline) {
			return false
		}
		time.Sleep(100 * time.Millisecond)
	}
}

// call runs op; after a replaced node, reopens and retries once.
func (d *Device) call(op func(fd int) error) error {
	d.mu.Lock()
	defer d.mu.Unlock()
	if d.closed {
		return ErrGone
	}
	err := op(int(d.f.Fd()))
	if err != nil && (errors.Is(err, unix.EIO) || errors.Is(err, unix.ENODEV)) && d.reopen() {
		err = op(int(d.f.Fd()))
	}
	return wrap(err)
}

func (d *Device) framed(data []byte) []byte {
	if d.numbered {
		return data
	}
	return append([]byte{0}, data...)
}

// Write sends one command frame (send_command): padded at the end, then an
// output report, or a feature report for ctrl_feature families.
func (d *Device) Write(frame []byte) error {
	buf := append([]byte{}, frame...)
	for len(buf) < d.padLen {
		buf = append(buf, d.filler)
	}
	if d.feature {
		return d.SetFeature(buf)
	}
	return d.call(func(fd int) error {
		_, err := unix.Write(fd, d.framed(buf))
		return err
	})
}

// WriteOutput is write_output: data as one output report, without the
// command padding.
func (d *Device) WriteOutput(data []byte) error {
	return d.call(func(fd int) error {
		_, err := unix.Write(fd, d.framed(data))
		return err
	})
}

// SetFeature is send_feature: HIDIOCSFEATURE.
func (d *Device) SetFeature(data []byte) error {
	return d.call(func(fd int) error {
		buf := d.framed(data)
		_, _, errno := unix.Syscall(unix.SYS_IOCTL, uintptr(fd), hidioc(0x06, len(buf)), uintptr(unsafe.Pointer(&buf[0])))
		if errno != 0 {
			return errno
		}
		return nil
	})
}

// GetFeature is get_feature: report id first when the interface numbers
// its reports, size bytes at most.
func (d *Device) GetFeature(reportID byte, size int) ([]byte, error) {
	buf := make([]byte, max(size, 1))
	buf[0] = reportID
	var out []byte
	err := d.call(func(fd int) error {
		n, _, errno := unix.Syscall(unix.SYS_IOCTL, uintptr(fd), hidioc(0x07, len(buf)), uintptr(unsafe.Pointer(&buf[0])))
		if errno != 0 {
			return errno
		}
		if int(n) > 0 {
			out = buf[:n]
		} else {
			out = buf
		}
		return nil
	})
	if err != nil {
		return nil, err
	}
	if d.numbered {
		return out, nil
	}
	return out[1:], nil
}

func hidioc(nr, length int) uintptr {
	return uintptr(3<<30 | length<<16 | 'H'<<8 | nr)
}

// Read returns the next input report, or nil after timeout.
func (d *Device) Read(timeout time.Duration) ([]byte, error) {
	d.mu.Lock()
	if d.closed {
		d.mu.Unlock()
		return nil, ErrGone
	}
	fd := int(d.f.Fd())
	d.mu.Unlock()
	fds := []unix.PollFd{{Fd: int32(fd), Events: unix.POLLIN}}
	n, err := unix.Poll(fds, int(timeout.Milliseconds()))
	if err != nil {
		if errors.Is(err, unix.EINTR) {
			return nil, nil
		}
		return nil, err
	}
	if n == 0 {
		return nil, nil
	}
	var out []byte
	hungUp := fds[0].Revents&(unix.POLLHUP|unix.POLLERR) != 0
	retried := false
	err = d.call(func(fd int) error {
		if hungUp && !retried {
			retried = true
			return unix.ENODEV
		}
		if hungUp { // reopened: the poll was about the old handle
			return nil
		}
		buf := make([]byte, 4096)
		m, err := unix.Read(fd, buf)
		if err != nil {
			return err
		}
		out = buf[:m]
		return nil
	})
	return out, err
}

func wrap(err error) error {
	if err == nil {
		return nil
	}
	if errors.Is(err, unix.ENODEV) || errors.Is(err, unix.EIO) {
		return ErrGone
	}
	return err
}

// Holder is another process with the USB device open.
type Holder struct {
	PID  int
	Name string
}

// USBHolders is usbfs_holders: the other processes holding the usbfs node of
// usbPath open. Processes this user cannot inspect are skipped.
func USBHolders(usbPath string) []Holder {
	bus, devnum, err := usbAddress(usbPath)
	if err != nil {
		return nil
	}
	return holdersOf("/proc", fmt.Sprintf("/dev/bus/usb/%03d/%03d", bus, devnum))
}

func holdersOf(proc, node string) []Holder {
	entries, err := os.ReadDir(proc)
	if err != nil {
		return nil
	}
	var out []Holder
	for _, e := range entries {
		pid, err := strconv.Atoi(e.Name())
		if err != nil || pid == os.Getpid() {
			continue
		}
		dir := filepath.Join(proc, e.Name())
		fds, err := os.ReadDir(filepath.Join(dir, "fd"))
		if err != nil {
			continue
		}
		for _, fd := range fds {
			if target, err := os.Readlink(filepath.Join(dir, "fd", fd.Name())); err != nil || target != node {
				continue
			}
			name := "?"
			if b, err := os.ReadFile(filepath.Join(dir, "comm")); err == nil {
				name = strings.TrimSpace(string(b))
			}
			out = append(out, Holder{PID: pid, Name: name})
			break
		}
	}
	return out
}

// usbAddress reads the bus and device number of a sysfs USB device.
func usbAddress(usbPath string) (bus, devnum int, err error) {
	readNum := func(name string) (int, error) {
		b, err := os.ReadFile(filepath.Join("/sys/bus/usb/devices", usbPath, name))
		if err != nil {
			return 0, err
		}
		return strconv.Atoi(strings.TrimSpace(string(b)))
	}
	if bus, err = readNum("busnum"); err != nil {
		return 0, 0, err
	}
	devnum, err = readNum("devnum")
	return bus, devnum, err
}

// ResetUSB is reset_via_usbfs: USBDEVFS_RESET on the USB device whose sysfs
// name is usbPath. The device re-enumerates; every open handle is stale.
func ResetUSB(usbPath string) error {
	bus, devnum, err := usbAddress(usbPath)
	if err != nil {
		return err
	}
	f, err := os.OpenFile(fmt.Sprintf("/dev/bus/usb/%03d/%03d", bus, devnum), os.O_WRONLY, 0)
	if err != nil {
		return err
	}
	defer f.Close()
	const usbdevfsReset = 0x5514 // _IO('U', 20)
	return unix.IoctlSetInt(int(f.Fd()), usbdevfsReset, 0)
}
