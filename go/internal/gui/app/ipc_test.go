package app

import (
	"bufio"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
	"time"
)

func serveInto(t *testing.T, msg string) (*Listener, chan string) {
	t.Helper()
	l, err := Claim(msg)
	if err != nil || l == nil {
		t.Fatalf("claim: %v %v", l, err)
	}
	got := make(chan string, 8)
	go l.Serve(func(c string) { got <- c })
	t.Cleanup(l.Close)
	return l, got
}

func recv(t *testing.T, ch chan string, want string) {
	t.Helper()
	select {
	case c := <-ch:
		if c != want {
			t.Fatalf("got %q, want %q", c, want)
		}
	case <-time.After(5 * time.Second):
		t.Fatalf("no %q", want)
	}
}

func TestIPC(t *testing.T) {
	t.Setenv("TMPDIR", t.TempDir())
	if HandOff(CmdShow, time.Second) {
		t.Fatal("handed off with nobody listening")
	}
	if RequestRestart(time.Second) {
		t.Fatal("restart with nobody listening")
	}
	l, got := serveInto(t, CmdShow)
	for _, m := range []string{CmdShow, CmdAlive, URLPrefix + "arctis-asm://import?x=1"} {
		if !HandOff(m, 5*time.Second) {
			t.Fatal("hand-off refused")
		}
		recv(t, got, m)
	}
	if !RequestRestart(5 * time.Second) {
		t.Fatal("restart refused")
	}
	recv(t, got, CmdRestart)
	// A second instance racing for the socket hands its command over.
	if l2, err := Claim(CmdAlive); l2 != nil || err != nil {
		t.Fatalf("second claim: %v %v", l2, err)
	}
	recv(t, got, CmdAlive)
	l.Close()
	if _, err := os.Stat(SocketPath()); !os.IsNotExist(err) {
		t.Fatal("socket left behind")
	}
}

func TestIPCStaleSocket(t *testing.T) {
	t.Setenv("TMPDIR", t.TempDir())
	// A socket file nobody listens on: an instance that was killed.
	if err := os.WriteFile(SocketPath(), nil, 0o600); err != nil {
		t.Fatal(err)
	}
	_, got := serveInto(t, CmdShow)
	if !HandOff(CmdShow, time.Second) {
		t.Fatal("stale socket not taken over")
	}
	recv(t, got, CmdShow)
}

func pyPeer(t *testing.T) (string, string) {
	_, file, _, _ := runtime.Caller(0)
	root := filepath.Join(filepath.Dir(file), "..", "..", "..", "..")
	if _, err := os.Stat(filepath.Join(root, "src", "arctis_sound_manager")); err != nil {
		t.Skip("no Python sources")
	}
	py, err := exec.LookPath("python3")
	if err != nil || exec.Command(py, "-c", "import PySide6.QtNetwork").Run() != nil {
		t.Skip("no python3 / PySide6")
	}
	return py, root
}

func pyCmd(py, root string, args ...string) *exec.Cmd {
	_, file, _, _ := runtime.Caller(0)
	cmd := exec.Command(py, append([]string{filepath.Join(filepath.Dir(file), "testdata", "ipc_peer.py")}, args...)...)
	cmd.Env = append(os.Environ(), "PYTHONPATH="+filepath.Join(root, "src"), "QT_QPA_PLATFORM=offscreen")
	return cmd
}

// TestIPCWithPython: the Python GUI's own sender and receiver against ours,
// both ways, on the same socket path.
func TestIPCWithPython(t *testing.T) {
	py, root := pyPeer(t)
	t.Setenv("TMPDIR", t.TempDir())
	_, got := serveInto(t, CmdShow)

	out, err := pyCmd(py, root, "restart").Output()
	if err != nil || strings.TrimSpace(string(out)) != "1" {
		t.Fatalf("request_gui_restart: %q %v", out, err)
	}
	recv(t, got, CmdRestart)

	out, err = pyCmd(py, root, "handoff", "url:arctis-asm://preset/abc").Output()
	if err != nil || strings.TrimSpace(string(out)) != "1" {
		t.Fatalf("hand_off_to_running_instance: %q %v", out, err)
	}
	recv(t, got, "url:arctis-asm://preset/abc")
}

func TestIPCToPythonServer(t *testing.T) {
	py, root := pyPeer(t)
	t.Setenv("TMPDIR", t.TempDir())
	cmd := pyCmd(py, root, "serve")
	stdout, _ := cmd.StdoutPipe()
	if err := cmd.Start(); err != nil {
		t.Fatal(err)
	}
	defer cmd.Wait()
	r := bufio.NewReader(stdout)
	if l, _ := r.ReadString('\n'); strings.TrimSpace(l) != "listening" {
		t.Fatalf("python server: %q", l)
	}
	if !HandOff(CmdShow, 5*time.Second) {
		t.Fatal("Go hand-off to the Python GUI refused")
	}
	if l, _ := r.ReadString('\n'); strings.TrimSpace(l) != CmdShow {
		t.Fatalf("python read %q", l)
	}
}
