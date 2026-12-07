package cli

import (
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"syscall"
	"time"

	"golang.org/x/sys/unix"

	"github.com/loteran/arctis-sound-manager/go/internal/pyfmt"
)

// libusbErr is pyusb's USBError for the errno libusb maps an ioctl/open
// failure to: (errno, libusb_strerror).
func libusbErrRepr(err error) string {
	en, _ := errnoOf(err)
	var code, msg string
	switch en {
	case syscall.EACCES, syscall.EPERM:
		code, msg = "13", "Access denied (insufficient permissions)"
	case syscall.ENODEV, syscall.ESHUTDOWN:
		code, msg = "19", "No such device (it may have been disconnected)"
	case syscall.ENOENT:
		code, msg = "2", "Entity not found"
	case syscall.EBUSY:
		code, msg = "16", "Resource busy"
	case syscall.EIO:
		code, msg = "5", "Input/Output Error"
	case syscall.EINVAL:
		code, msg = "22", "Invalid parameter"
	case syscall.ETIMEDOUT:
		code, msg = "110", "Operation timed out"
	case syscall.ENOMEM:
		code, msg = "12", "Insufficient memory"
	default:
		code, msg = "None", "Other error"
	}
	return "USBError(" + code + ", " + pyfmt.ReprString(msg) + ")"
}

// usbReset is cli_tools.usb_reset_current_device.
func (r *runCtx) usbReset(vendor int) int {
	devs := r.findUSB(vendor)
	if len(devs) == 0 {
		r.println(fmt.Sprintf("No device found with vendor ID %s.", pyHex4(vendor)))
		return 1
	}
	if err := r.env.ResetUSB(devs[0].name); err != nil {
		fmt.Fprintf(r.env.Stderr, "usb_reenumerate: reset failed: %s — not escalating\n", libusbErrRepr(err))
		r.println("USB reset failed — see the warning above for the reason.")
		return 1
	}
	r.println("USB reset sent successfully.")
	r.println("The daemon may need a restart to pick the device back up:")
	r.println("  systemctl --user restart arctis-manager")
	return 0
}

// usbReenumerate is cli_tools.usb_reenumerate_current_device.
func (r *runCtx) usbReenumerate(vendor int) int {
	devs := r.findUSB(vendor)
	if len(devs) == 0 {
		r.println(fmt.Sprintf("No device found with vendor ID %s.", pyHex4(vendor)))
		return 1
	}
	d := devs[0]
	if !d.portNumbersOK {
		r.println("Could not resolve the device sysfs path (no bus/port info).")
		return 1
	}
	dir := filepath.Join(r.env.SysUSB, d.name)
	auth := filepath.Join(dir, "authorized")
	if unix.Access(auth, unix.W_OK) != nil {
		r.println(auth + " is not writable by this user.")
		r.println("This needs root. Run:")
		r.println("  sudo asm-cli usb reenumerate")
		return 1
	}
	write := func(v string) error {
		f, err := os.OpenFile(auth, os.O_WRONLY|os.O_TRUNC, 0)
		if err != nil {
			return err
		}
		_, err = f.WriteString(v)
		if cerr := f.Close(); err == nil {
			err = cerr
		}
		return err
	}
	err := write("0")
	if err == nil {
		r.env.Sleep(2 * time.Second)
		err = write("1")
	}
	if err != nil {
		var pe *os.PathError
		if !errors.As(err, &pe) {
			err = &os.PathError{Op: "write", Path: auth, Err: err}
		}
		fmt.Fprintf(r.env.Stderr, "usb_reenumerate: authorized is not writable (root required); see docs (%s)\n", osErrRepr(err))
		r.println("Re-enumeration failed — see the warning above for the reason.")
		return 1
	}
	r.println("Device re-enumerated successfully.")
	r.println("The daemon may need a restart to pick the device back up:")
	r.println("  systemctl --user restart arctis-manager")
	return 0
}
