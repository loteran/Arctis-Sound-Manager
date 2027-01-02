package general

import (
	"log/slog"
	"os"
	"path/filepath"
	"sync"
	"testing"
)

// The daemon keeps its settings in memory; the GUI writes the same file.
func TestSetKeepsWhatAnotherProcessWrote(t *testing.T) {
	t.Setenv("XDG_CONFIG_HOME", t.TempDir())
	t.Setenv("HOME", t.TempDir())
	daemon := Load(slog.Default(), nil)
	if err := daemon.Set("redirect_audio_on_connect", true); err != nil {
		t.Fatal(err)
	}
	gui := Load(slog.Default(), nil)
	if err := gui.Set("theme", "aurora"); err != nil {
		t.Fatal(err)
	}
	if err := daemon.Set("output_volume_left", 90); err != nil {
		t.Fatal(err)
	}
	after := Load(slog.Default(), nil)
	if after.Get("theme") != "aurora" || after.Get("output_volume_left") != 90 || after.Get("redirect_audio_on_connect") != true {
		t.Fatalf("lost a setting: theme=%v left=%v redirect=%v", after.Get("theme"),
			after.Get("output_volume_left"), after.Get("redirect_audio_on_connect"))
	}
	if daemon.Get("theme") != "aurora" {
		t.Error("the writer did not pick up the other process's value")
	}
}

func TestParallelSetsAllLand(t *testing.T) {
	t.Setenv("XDG_CONFIG_HOME", t.TempDir())
	t.Setenv("HOME", t.TempDir())
	values := map[string]any{"theme": "aurora", "output_volume_left": 90, "output_volume_right": 80,
		"redirect_audio_on_connect": true, "aux_enabled": true, "streamer_mode": true}
	var wg sync.WaitGroup
	for k, v := range values {
		wg.Add(1)
		go func() {
			defer wg.Done()
			if err := Load(slog.Default(), nil).Set(k, v); err != nil {
				t.Error(err)
			}
		}()
	}
	wg.Wait()
	after := Load(slog.Default(), nil)
	for k, v := range values {
		if after.Get(k) != v {
			t.Errorf("%s = %v, want %v", k, after.Get(k), v)
		}
	}
	if left, _ := filepath.Glob(filepath.Join(filepath.Dir(Path()), "*.tmp")); len(left) != 0 {
		t.Errorf("temporary files left behind: %v", left)
	}
	if _, err := os.Stat(Path()); err != nil {
		t.Error(err)
	}
}
