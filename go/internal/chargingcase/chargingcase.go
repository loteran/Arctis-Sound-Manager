// Package chargingcase is charging_case.py: the GameBuds charging case,
// read on the side over its own USB product (never a device profile), and
// its GetStatus "charging_case" category.
//
// The USB access is an interface mirroring the pyusb calls the Python makes
// (USB / Device); the orchestrator supplies a libusb-backed implementation.
package chargingcase

import (
	"errors"
	"fmt"
	"log/slog"
	"sync"
	"time"

	"github.com/loteran/arctis-sound-manager/go/internal/pyfmt"
)

// Protocol constants, verbatim.
const (
	CmdBattery    = 0xB7
	CmdBudsInCase = 0xB8
	CmdLid        = 0xBC
	PollInterval  = 5 * time.Second
	ReportLength  = 64
	ReadTimeout   = 500 * time.Millisecond
	// SET_REPORT, class, interface, host-to-device (build_request_type).
	RequestType = 0x21
	SetReport   = 0x09
	ReportValue = 0x0200
	SteelSeries = 0x1038
)

// Commands are polled in this order.
var Commands = []byte{CmdBattery, CmdBudsInCase, CmdLid}

var charging = map[byte]string{0: "discharging", 1: "charging", 2: "plugged_in"}

// CaseConfig is config.ChargingCaseConfig.
type CaseConfig struct {
	ProductIDs            []int
	HIDUsagePage          *int
	CommandInterfaceIndex int
}

// Profile is what the monitor needs of a DeviceConfiguration: its vendor id
// and its charging_case (nil when it declares none).
type Profile struct {
	VendorID int
	Case     *CaseConfig
}

// ParseFrame is parse_frame: the fields one reply carries (in Python's key
// order), or an empty Obj for a frame that is not a reply.
func ParseFrame(frame []byte) pyfmt.Obj {
	out := pyfmt.Obj{}
	if len(frame) < 2 {
		return out
	}
	switch cmd := frame[0]; {
	case cmd == CmdBattery && len(frame) >= 7:
		for _, f := range []struct {
			prefix   string
			pct, chg int
		}{{"case_left", 1, 4}, {"case_right", 2, 5}, {"case", 3, 6}} {
			if frame[f.pct] <= 100 {
				out.Set(f.prefix+"_battery_charge", int(frame[f.pct]))
			}
			if s, ok := charging[frame[f.chg]]; ok {
				out.Set(f.prefix+"_charging_status", s)
			}
		}
	case cmd == CmdBudsInCase && len(frame) >= 3:
		l, r := frame[1], frame[2]
		if l > 1 || r > 1 {
			return out
		}
		seated := map[[2]byte]string{{1, 1}: "both", {1, 0}: "left", {0, 1}: "right", {0, 0}: "none"}
		out.Set("buds_in_case", seated[[2]byte{l, r}])
	case cmd == CmdLid:
		if frame[1] > 1 {
			return out
		}
		lid := "open"
		if frame[1] == 1 {
			lid = "closed"
		}
		out.Set("case_lid_status", lid)
	}
	return out
}

// ChooseInterface is choose_interface: the only interface on the declared
// usage page, else the profile's command interface. pages maps HID
// interface number -> usage page (nil = unknown).
func ChooseInterface(pages map[int]*int, c CaseConfig) int {
	if c.HIDUsagePage != nil {
		var exact []int
		for n, page := range pages {
			if page != nil && *page == *c.HIDUsagePage {
				exact = append(exact, n)
			}
		}
		if len(exact) == 1 {
			return exact[0]
		}
	}
	return c.CommandInterfaceIndex
}

// WithoutUnseatedBuds is without_unseated_buds.
func WithoutUnseatedBuds(state pyfmt.Obj) pyfmt.Obj {
	v, ok := state.Get("buds_in_case")
	if !ok || v == nil {
		return state
	}
	out := state.Clone()
	for _, side := range []string{"left", "right"} {
		if v != side && v != "both" {
			out.Delete("case_" + side + "_battery_charge")
			out.Delete("case_" + side + "_charging_status")
		}
	}
	return out
}

// StatusCategory is status_category: {key: {"value", "type"}} in state's
// order, type "percentage" for *_battery_charge keys, else "label".
func StatusCategory(state pyfmt.Obj) pyfmt.Obj {
	out := make(pyfmt.Obj, 0, len(state))
	for _, kv := range state {
		typ := "label"
		if len(kv.Key) >= len("_battery_charge") && kv.Key[len(kv.Key)-len("_battery_charge"):] == "_battery_charge" {
			typ = "percentage"
		}
		out = append(out, pyfmt.KV{Key: kv.Key, Value: pyfmt.Obj{{Key: "value", Value: kv.Value}, {Key: "type", Value: typ}}})
	}
	return out
}

// ErrReadTimeout is what Device.Read returns on a timeout
// (usb.core.USBTimeoutError); any other error ends the worker.
var ErrReadTimeout = errors.New("usb read timeout")

// USB finds devices.
type USB interface {
	// Present lists (vendor, product) of every 0x1038 device plugged in.
	Present() ([][2]int, error)
	// Open is usb.core.find(idVendor, idProduct): nil, nil when absent.
	Open(vendorID, productID int) (Device, error)
}

// Device mirrors the pyusb calls _poll makes, one method each.
type Device interface {
	// InterfacePages: HID interfaces (bInterfaceClass 3) of the active
	// configuration -> sysfs usage page (nil unknown); empty when the
	// sysfs device dir is not found.
	InterfacePages() (map[int]*int, error)
	// InEndpoint: the first IN endpoint of interface (iface, alt 0);
	// ok=false when it has none; an error when the interface does not
	// exist (Python's KeyError).
	InEndpoint(iface int) (addr, maxPacket int, ok bool, err error)
	KernelDriverActive(iface int) (bool, error)
	DetachKernelDriver(iface int) error
	ClaimInterface(iface int) error
	CtrlTransfer(requestType, request, value, index int, data []byte) error
	Read(endpoint, size int, timeout time.Duration) ([]byte, error)
	ReleaseInterface(iface int) error
	AttachKernelDriver(iface int) error
	Dispose()
}

// Monitor is ChargingCaseMonitor.
type Monitor struct {
	configurations func() []Profile
	usb            USB
	Log            *slog.Logger
	// Wait is stop.wait(PollInterval): returns true when stopped. Defaults
	// to a select on stop / a timer.
	Wait func(stop <-chan struct{}, d time.Duration) bool

	mu       sync.Mutex
	state    map[int]pyfmt.Obj
	workers  map[int]chan struct{}
	stopping bool
}

// NewMonitor: configurations lists the loaded profiles.
func NewMonitor(configurations func() []Profile, usb USB, log *slog.Logger) *Monitor {
	if log == nil {
		log = slog.Default()
	}
	return &Monitor{configurations: configurations, usb: usb, Log: log,
		state: map[int]pyfmt.Obj{}, workers: map[int]chan struct{}{}}
}

func (m *Monitor) caseFor(vid, pid int) *CaseConfig {
	for _, p := range m.configurations() {
		if p.Case != nil && p.VendorID == vid {
			for _, x := range p.Case.ProductIDs {
				if x == pid {
					return p.Case
				}
			}
		}
	}
	return nil
}

// IsCase is is_case.
func (m *Monitor) IsCase(vid, pid int) bool { return m.caseFor(vid, pid) != nil }

// StateFor is state_for(config): the merged readings of config's plugged-in
// case(s), unseated buds dropped. Empty when none.
func (m *Monitor) StateFor(p *Profile) pyfmt.Obj {
	out := pyfmt.Obj{}
	if p == nil || p.Case == nil {
		return out
	}
	m.mu.Lock()
	for _, pid := range p.Case.ProductIDs {
		out.Update(m.state[pid])
	}
	m.mu.Unlock()
	return WithoutUnseatedBuds(out)
}

// Scan is scan(): pick up a case plugged in before the daemon started.
func (m *Monitor) Scan() {
	present, err := m.usb.Present()
	if err != nil {
		m.Log.Debug(fmt.Sprintf("Charging case scan failed: %v", err))
		return
	}
	for _, d := range present {
		m.OnDeviceConnected(d[0], d[1])
	}
}

// OnDeviceConnected is on_device_connected: starts one worker per case PID.
func (m *Monitor) OnDeviceConnected(vid, pid int) {
	c := m.caseFor(vid, pid)
	m.mu.Lock()
	if c == nil || m.stopping {
		m.mu.Unlock()
		return
	}
	if _, ok := m.workers[pid]; ok {
		m.mu.Unlock()
		return
	}
	stop := make(chan struct{})
	m.workers[pid] = stop
	m.mu.Unlock()
	go m.run(vid, pid, *c, stop)
}

// OnDeviceDisconnected is on_device_disconnected.
func (m *Monitor) OnDeviceDisconnected(vid, pid int) {
	m.mu.Lock()
	stop := m.workers[pid]
	m.mu.Unlock()
	if stop != nil {
		closeOnce(stop)
	}
}

// Stop is stop(): every worker ends.
func (m *Monitor) Stop() {
	m.mu.Lock()
	defer m.mu.Unlock()
	m.stopping = true
	for _, s := range m.workers {
		closeOnce(s)
	}
}

func closeOnce(c chan struct{}) {
	defer func() { _ = recover() }()
	select {
	case <-c:
	default:
		close(c)
	}
}

func (m *Monitor) isStopping() bool {
	m.mu.Lock()
	defer m.mu.Unlock()
	return m.stopping
}

func (m *Monitor) wait(stop <-chan struct{}, d time.Duration) bool {
	if m.Wait != nil {
		return m.Wait(stop, d)
	}
	t := time.NewTimer(d)
	defer t.Stop()
	select {
	case <-stop:
		return true
	case <-t.C:
		return false
	}
}

// run is _run: poll until stopped or the device errors, then forget it.
func (m *Monitor) run(vid, pid int, c CaseConfig, stop chan struct{}) {
	defer func() {
		m.mu.Lock()
		delete(m.state, pid)
		delete(m.workers, pid)
		m.mu.Unlock()
	}()
	if err := m.poll(vid, pid, c, stop); err != nil {
		m.Log.Info(fmt.Sprintf("Charging case %04x:%04x: stopped (%v)", vid, pid, err))
	}
}

func stopped(stop <-chan struct{}) bool {
	select {
	case <-stop:
		return true
	default:
		return false
	}
}

func (m *Monitor) poll(vid, pid int, c CaseConfig, stop chan struct{}) (err error) {
	dev, err := m.usb.Open(vid, pid)
	if err != nil || dev == nil {
		return err
	}
	pages, err := dev.InterfacePages()
	if err != nil {
		return err
	}
	iface := ChooseInterface(pages, c)
	ep, maxp, ok, err := dev.InEndpoint(iface)
	if err != nil {
		return err
	}
	if !ok {
		m.Log.Warn(fmt.Sprintf("Charging case %04x:%04x: interface %d has no IN endpoint", vid, pid, iface))
		return nil
	}
	reattach := false
	active, err := dev.KernelDriverActive(iface)
	if err != nil {
		return err
	}
	if active {
		if err := dev.DetachKernelDriver(iface); err != nil {
			return err
		}
		reattach = true
	}
	if err := dev.ClaimInterface(iface); err != nil {
		return err
	}
	m.Log.Info(fmt.Sprintf("Charging case %04x:%04x: reading on interface %d", vid, pid, iface))
	defer func() {
		if dev.ReleaseInterface(iface) == nil && reattach {
			_ = dev.AttachKernelDriver(iface)
		}
		dev.Dispose()
	}()
	for !stopped(stop) && !m.isStopping() {
		readings := pyfmt.Obj{}
		for _, cmd := range Commands {
			report := make([]byte, ReportLength)
			report[0] = cmd
			if err := dev.CtrlTransfer(RequestType, SetReport, ReportValue, iface, report); err != nil {
				return err
			}
			r, err := m.readReply(dev, ep, maxp, cmd)
			if err != nil {
				return err
			}
			readings.Update(r)
		}
		m.mu.Lock()
		merged := m.state[pid].Clone()
		merged.Update(readings)
		m.state[pid] = merged
		m.mu.Unlock()
		m.wait(stop, PollInterval)
	}
	return nil
}

// readReply is _read_reply: up to four reads, skipping the case's own
// unsolicited frames; a timeout ends the wait without error.
func (m *Monitor) readReply(dev Device, ep, maxp int, cmd byte) (pyfmt.Obj, error) {
	readings := pyfmt.Obj{}
	for range 4 {
		frame, err := dev.Read(ep, maxp, ReadTimeout)
		if errors.Is(err, ErrReadTimeout) {
			break
		}
		if err != nil {
			return nil, err
		}
		readings.Update(ParseFrame(frame))
		if len(frame) > 0 && frame[0] == cmd {
			break
		}
	}
	return readings, nil
}
