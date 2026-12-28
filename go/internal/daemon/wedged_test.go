package daemon

import (
	"bytes"
	"errors"
	"io/fs"
	"log/slog"
	"strings"
	"syscall"
	"testing"
	"time"

	"github.com/loteran/arctis-sound-manager/go/internal/device"
	"github.com/loteran/arctis-sound-manager/go/internal/hidraw"
)

func logTo(b *bytes.Buffer) *slog.Logger { return slog.New(slog.NewTextHandler(b, nil)) }

func TestPollStreak(t *testing.T) {
	var b bytes.Buffer
	s := pollStreak{log: logTo(&b)}
	wedged := 0
	for i := 0; i < 60; i++ {
		if s.note(syscall.ETIMEDOUT) {
			wedged++
			if i != wedgedPolls-1 {
				t.Errorf("wedged at poll %d", i+1)
			}
		}
	}
	if wedged != 1 {
		t.Errorf("reported wedged %d times", wedged)
	}
	if n := strings.Count(b.String(), "Status poll USB error"); n != 3 {
		t.Errorf("%d log lines for 60 failed polls, want 3", n)
	}
	s.note(nil)
	if !strings.Contains(b.String(), "recovered after 60") {
		t.Error("the recovery is not logged")
	}
	for i := 0; i < 20; i++ { // refused, not hanging
		if s.note(syscall.EPIPE) {
			t.Fatal("an EPIPE streak is no hang")
		}
	}
}

func TestOneResetPerHang(t *testing.T) {
	var b bytes.Buffer
	d := &Daemon{Log: logTo(&b)}
	if d.claimWedgedReset("x", []hidraw.Holder{{PID: 1, Name: "other"}}) {
		t.Error("reset under another program")
	}
	if !d.claimWedgedReset("x", nil) {
		t.Fatal("no reset for a hung headset")
	}
	d.sleep.lastReset = time.Now().Add(-2 * usbResetMinInterval)
	if d.claimWedgedReset("x", nil) {
		t.Error("second reset although the first did not help")
	}
	d.rearmWedgedReset()
	if !d.claimWedgedReset("x", nil) {
		t.Error("no reset for a new hang")
	}
	d.rearmWedgedReset()
	if d.claimWedgedReset("x", nil) {
		t.Error("two resets within a minute")
	}
}

func TestAttachErrorLoggedOnce(t *testing.T) {
	var b bytes.Buffer
	d := &Daemon{Log: logTo(&b)}
	denied := &fs.PathError{Op: "open", Path: "/dev/hidraw3", Err: syscall.EACCES}
	for i := 0; i < 5; i++ {
		d.noteAttach(device.ErrNoHeadset)
	}
	if b.Len() != 0 {
		t.Errorf("no headset is not an error: %s", b.String())
	}
	for i := 0; i < 5; i++ {
		d.noteAttach(denied)
	}
	if n := strings.Count(b.String(), "Could not open"); n != 1 || !strings.Contains(b.String(), "udev") {
		t.Errorf("%d lines: %s", n, b.String())
	}
	d.noteAttach(nil)
	d.noteAttach(errors.New("busy"))
	if !strings.Contains(b.String(), "busy") {
		t.Error("a new reason is not logged")
	}
}
