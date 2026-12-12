package loopback

import (
	"os"
	"path/filepath"
	"reflect"
	"testing"
)

// TestDirProcFS runs the real /proc reader over a /proc-shaped temp tree.
func TestDirProcFS(t *testing.T) {
	root := t.TempDir()
	exe := "/nonexistent/asm-test/bin/pw-loopback"
	mk := func(pid, cmdline, link string) {
		d := filepath.Join(root, pid)
		os.MkdirAll(d, 0o755)
		os.WriteFile(filepath.Join(d, "cmdline"), []byte(cmdline), 0o600)
		if link != "" {
			os.Symlink(link, filepath.Join(d, "exe"))
		}
	}
	mk("10", exe+"\x00--capture-props=node.name=Arctis_Game media.class=Audio/Sink\x00", exe)
	mk("11", "pw-loopback\x00--capture-props=node.name=Arctis_Game_sink_out\x00", exe)
	mk("12", "pw-loopback\x00--capture-props=node.name=Arctis_Game\x00", "/usr/bin/python3")
	mk("13", "pw-loopback\x00--capture-props=node.name=Arctis_Game\x00", "")
	mk("14", "", exe)
	mk("15", "/x/pw-loopback\x00--capture-props=node.name=Arctis_Game\x00", exe)
	os.MkdirAll(filepath.Join(root, "self"), 0o755)
	d := Deps{Env: OSEnv{}, Proc: DirProcFS{Root: root}, Exe: func() string { return exe }}
	got := FindOrphans(d, quiet, "Arctis_Game", map[int]bool{15: true})
	if want := []Orphan{{10, "Arctis_Game"}}; !reflect.DeepEqual(got, want) {
		t.Fatalf("got %v want %v", got, want)
	}
	if _, err := (DirProcFS{Root: filepath.Join(root, "missing")}).List(); err == nil {
		t.Fatal("expected list error")
	}
}

func TestDebouncerAndHelpers(t *testing.T) {
	var d Debouncer
	if d.Allow(RecreateDebounce - 1) {
		t.Fatal("first call within 5 s of clock zero must be debounced, like Python's 0.0")
	}
	if !d.Allow(RecreateDebounce) || d.Allow(2*RecreateDebounce-1) || !d.Allow(2*RecreateDebounce) {
		t.Fatal("debounce window")
	}
	for in, want := range map[string]string{"/a/b": "/a", "/a//b": "/a", "//b": "//", "b": "", "/": "/"} {
		if got := pyDirname(in); got != want {
			t.Errorf("dirname(%q)=%q want %q", in, got, want)
		}
	}
}
