package device

import (
	"fmt"
	"log/slog"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"

	"github.com/loteran/arctis-sound-manager/go/internal/profile"

	"gopkg.in/yaml.v3"
)

// Store is DeviceSettings: the profile defaults, overlaid with the
// per-headset file ~/.config/arctis_manager/settings/<vid>_<pid>.yaml.
type Store struct {
	mu     sync.Mutex
	path   string
	values map[string]any
	// order: insertion order, as the Python dict keeps it.
	order []string
	// chosen: keys that came from the file, i.e. the user's, not defaults.
	chosen map[string]bool
	log    *slog.Logger
}

func SettingsDir() string {
	cfg := os.Getenv("XDG_CONFIG_HOME")
	if cfg == "" {
		home, _ := os.UserHomeDir()
		cfg = filepath.Join(home, ".config")
	}
	return filepath.Join(cfg, "arctis_manager", "settings")
}

// OpenStore loads defaults (as ints, like DeviceSettings.__setattr__), then
// the file's values for keys the profile knows.
func OpenStore(vid, pid int, defaults []profile.Setting, log *slog.Logger) *Store {
	s := &Store{
		path:   filepath.Join(SettingsDir(), fmt.Sprintf("%04x_%04x.yaml", vid, pid)),
		values: map[string]any{"dial_interface": -1},
		chosen: map[string]bool{},
		log:    log,
	}
	s.order = []string{"dial_interface"}
	for _, d := range defaults {
		if _, dup := s.values[d.Name]; !dup {
			s.order = append(s.order, d.Name)
		}
		s.values[d.Name] = pyInt(d.Default)
	}
	raw, err := os.ReadFile(s.path)
	if err != nil {
		return s
	}
	var file map[string]any
	if err := yaml.Unmarshal(raw, &file); err != nil || file == nil {
		log.Warn("device settings file is unreadable; backing up and using defaults", "file", s.path, "err", err)
		os.Rename(s.path, s.path+".broken")
		return s
	}
	for k, v := range file {
		if _, known := s.values[k]; !known {
			continue
		}
		n, ok := intOf(v)
		if !ok {
			log.Warn("device setting is not a valid integer; skipping this key", "file", s.path, "key", k, "value", v)
			continue
		}
		s.values[k] = n
		s.chosen[k] = true
	}
	return s
}

func intOf(v any) (int, bool) {
	switch x := v.(type) {
	case int:
		return x, true
	case int64:
		return int(x), true
	case uint64:
		return int(x), true
	case float64:
		return int(x), true
	case bool:
		if x {
			return 1, true
		}
		return 0, true
	case string:
		n, err := strconv.Atoi(strings.TrimSpace(x))
		return n, err == nil
	}
	return 0, false
}

// pyInt is int(default): None stays None (int(None) would raise in Python,
// and the profile loader never lets a setting through without a default).
func pyInt(v any) any {
	if n, ok := intOf(v); ok {
		return n
	}
	return v
}

// Get returns the current value (saved, adopted or default).
func (s *Store) Get(name string) (any, bool) {
	s.mu.Lock()
	defer s.mu.Unlock()
	v, ok := s.values[name]
	return v, ok
}

// Chosen: the value came from the settings file, not a profile default.
func (s *Store) Chosen(name string) bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.chosen[name]
}

// Adopt stores a value in memory only (a readback), like assigning into the
// ObservableDict without write_to_file.
func (s *Store) Adopt(name string, value int) {
	s.mu.Lock()
	s.values[name] = value
	s.mu.Unlock()
}

// Set saves one value chosen by the user and writes the whole file.
func (s *Store) Set(name string, value any) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.values[name] = value
	s.chosen[name] = true
	out, err := yaml.Marshal(s.values)
	if err != nil {
		return err
	}
	return AtomicWrite(s.path, out)
}

func (s *Store) All() map[string]any {
	s.mu.Lock()
	defer s.mu.Unlock()
	out := make(map[string]any, len(s.values))
	for k, v := range s.values {
		out[k] = v
	}
	return out
}

// Ordered is All in the order DeviceSettings holds its keys.
func (s *Store) Ordered() *profile.OrderedMap {
	s.mu.Lock()
	defer s.mu.Unlock()
	m := &profile.OrderedMap{M: map[string]any{}}
	for _, k := range s.order {
		m.Set(k, s.values[k])
	}
	return m
}

// AtomicWrite writes a sibling tempfile, fsyncs it and renames it over path,
// so a crash never leaves a half-written settings file.
func AtomicWrite(path string, data []byte) error {
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		return err
	}
	// A name of its own: two writers must not share (and rename away) one file.
	f, err := os.CreateTemp(filepath.Dir(path), filepath.Base(path)+".*.tmp")
	if err != nil {
		return err
	}
	tmp := f.Name()
	_ = f.Chmod(0o644)
	if _, err := f.Write(data); err != nil {
		f.Close()
		os.Remove(tmp)
		return err
	}
	f.Sync()
	if err := f.Close(); err != nil {
		os.Remove(tmp)
		return err
	}
	if err := os.Rename(tmp, path); err != nil {
		os.Remove(tmp)
		return err
	}
	return nil
}
