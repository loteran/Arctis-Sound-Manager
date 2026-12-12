// Package devstate is device_state.py: the runtime state of the connected
// Arctis device (physical PCMs, spatial engine, names), set by the engine
// when a device is detected and read by the PipeWire config generators.
//
// Python keeps it in module globals; here a State value holds it, and the
// package-level functions act on Default, the process-wide one.
package devstate

import (
	"log/slog"
	"strings"
	"sync"
)

// DefaultSpatialEngine is the engine name clear() restores.
const DefaultSpatialEngine = "hesuvi"

// State is thread-safe. The zero value is not ready: use New.
type State struct {
	mu              sync.Mutex
	physicalOutGame string
	physicalOutChat string
	physicalIn      string
	spatialEngine   string
	deviceName      string
	channelLabel    string
	Log             *slog.Logger
}

// New returns the cleared state.
func New() *State { return &State{spatialEngine: DefaultSpatialEngine} }

// Default is the process-wide state (Python's module globals).
var Default = New()

// SetCurrentDevice is set_current_device. channelLabel "" falls back to the
// (prefix-stripped) device name.
func (s *State) SetCurrentDevice(outGame, outChat, in, spatialEngine, deviceName, channelLabel string) {
	s.mu.Lock()
	s.physicalOutGame = outGame
	s.physicalOutChat = outChat
	s.physicalIn = in
	s.spatialEngine = spatialEngine
	s.deviceName = strings.ReplaceAll(deviceName, "SteelSeries ", "")
	s.channelLabel = channelLabel
	if s.channelLabel == "" {
		s.channelLabel = s.deviceName
	}
	name := s.deviceName
	s.mu.Unlock()
	log := s.Log
	if log == nil {
		log = slog.Default()
	}
	log.Info("Device state: " + name + " | out_game=" + outGame + " | out_chat=" + outChat + " | engine=" + spatialEngine)
}

// Clear is clear().
func (s *State) Clear() {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.channelLabel = ""
	s.physicalOutGame = ""
	s.physicalOutChat = ""
	s.physicalIn = ""
	s.spatialEngine = DefaultSpatialEngine
	s.deviceName = ""
}

func (s *State) get(f func() string) string {
	s.mu.Lock()
	defer s.mu.Unlock()
	return f()
}

// IsDeviceSet is is_device_set().
func (s *State) IsDeviceSet() bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.physicalOutGame != "" || s.physicalOutChat != ""
}

// PhysicalOutGame is get_physical_out_game().
func (s *State) PhysicalOutGame() string { return s.get(func() string { return s.physicalOutGame }) }

// PhysicalOutChat is get_physical_out_chat().
func (s *State) PhysicalOutChat() string { return s.get(func() string { return s.physicalOutChat }) }

// PhysicalOut is get_physical_out(): game, falling back to chat.
func (s *State) PhysicalOut() string {
	return s.get(func() string {
		if s.physicalOutGame != "" {
			return s.physicalOutGame
		}
		return s.physicalOutChat
	})
}

// PhysicalIn is get_physical_in().
func (s *State) PhysicalIn() string { return s.get(func() string { return s.physicalIn }) }

// SpatialEngine is get_spatial_engine().
func (s *State) SpatialEngine() string { return s.get(func() string { return s.spatialEngine }) }

// DeviceName is get_device_name().
func (s *State) DeviceName() string { return s.get(func() string { return s.deviceName }) }

// ChannelLabel is get_channel_label().
func (s *State) ChannelLabel() string {
	return s.get(func() string {
		if s.channelLabel != "" {
			return s.channelLabel
		}
		return s.deviceName
	})
}

// Package-level wrappers over Default, named after the Python functions.

func SetCurrentDevice(outGame, outChat, in, spatialEngine, deviceName, channelLabel string) {
	Default.SetCurrentDevice(outGame, outChat, in, spatialEngine, deviceName, channelLabel)
}
func Clear()                  { Default.Clear() }
func IsDeviceSet() bool       { return Default.IsDeviceSet() }
func PhysicalOutGame() string { return Default.PhysicalOutGame() }
func PhysicalOutChat() string { return Default.PhysicalOutChat() }
func PhysicalOut() string     { return Default.PhysicalOut() }
func PhysicalIn() string      { return Default.PhysicalIn() }
func SpatialEngine() string   { return Default.SpatialEngine() }
func DeviceName() string      { return Default.DeviceName() }
func ChannelLabel() string    { return Default.ChannelLabel() }
