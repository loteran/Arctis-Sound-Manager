package app

import (
	"os"
	"path/filepath"
	"testing"
	"time"
)

func TestUpgradedUnderUs(t *testing.T) {
	exe := filepath.Join(t.TempDir(), "asm-gui")
	os.WriteFile(exe, []byte("x"), 0o755)
	st, _ := os.Stat(exe)
	disk := "1.7.15"
	s := &Staleness{Exe: exe, Running: "1.7.15", stamp: st.ModTime(), InstalledVersion: func() string { return disk }}
	if v := s.UpgradedUnderUs(); v != "" {
		t.Fatalf("unchanged: %q", v)
	}
	disk = "1.7.16"
	if v := s.UpgradedUnderUs(); v != "1.7.16" {
		t.Fatalf("new version: %q", v)
	}
	disk = "1.7.15"
	later := st.ModTime().Add(time.Minute)
	os.Chtimes(exe, later, later)
	if v := s.UpgradedUnderUs(); v != "1.7.15" {
		t.Fatalf("rebuilt same version: %q", v)
	}
	for _, unknown := range []string{"", "dev"} {
		disk = unknown
		if v := s.UpgradedUnderUs(); v != "" {
			t.Fatalf("on disk %q: %q", unknown, v)
		}
	}
	s.Running, disk = "dev", "9.9.9"
	if v := s.UpgradedUnderUs(); v != "" {
		t.Fatalf("dev build: %q", v)
	}
}

func TestMessage(t *testing.T) {
	if Message(false, "") != "show" || Message(true, "") != "alive" || Message(true, "arctis-asm://x") != "url:arctis-asm://x" {
		t.Fatal("gui.py's launch message")
	}
}
