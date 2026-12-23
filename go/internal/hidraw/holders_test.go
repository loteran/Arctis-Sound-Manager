package hidraw

import (
	"errors"
	"os"
	"path/filepath"
	"testing"
	"time"
)

func TestHoldersOf(t *testing.T) {
	proc, node := t.TempDir(), "/dev/bus/usb/001/007"
	for pid, target := range map[string]string{"4242": node, "4243": "/dev/null", "self": node} {
		fd := filepath.Join(proc, pid, "fd")
		if err := os.MkdirAll(fd, 0o755); err != nil {
			t.Fatal(err)
		}
		_ = os.Symlink(target, filepath.Join(fd, "3"))
		_ = os.WriteFile(filepath.Join(proc, pid, "comm"), []byte("tool\n"), 0o644)
	}
	got := holdersOf(proc, node)
	if len(got) != 1 || got[0] != (Holder{PID: 4242, Name: "tool"}) {
		t.Errorf("holders: %v", got)
	}
}

// A reader of a closed device ends instead of polling nothing forever.
func TestClosedDeviceIsGone(t *testing.T) {
	f, err := os.Open(os.DevNull)
	if err != nil {
		t.Fatal(err)
	}
	d := &Device{f: f, path: os.DevNull}
	d.Close()
	if _, err := d.Read(time.Millisecond); !errors.Is(err, ErrGone) {
		t.Errorf("Read: %v", err)
	}
	if err := d.Write([]byte{1}); !errors.Is(err, ErrGone) {
		t.Errorf("Write: %v", err)
	}
}
