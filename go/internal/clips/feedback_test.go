package clips

import (
	"os"
	"path/filepath"
	"testing"
)

// The desktop's "Notification sounds" mute must not take the shutter with
// it: canberra (event role) is only the last resort.
func TestSoundCommandAvoidsTheNotificationStream(t *testing.T) {
	oldWhich, oldPaths := Which, soundPaths
	defer func() { Which, soundPaths = oldWhich, oldPaths }()
	sound := filepath.Join(t.TempDir(), "shutter.oga")
	if err := os.WriteFile(sound, nil, 0o644); err != nil {
		t.Fatal(err)
	}
	have := map[string]bool{"pw-play": true, "paplay": true, "canberra-gtk-play": true}
	Which = func(n string) string {
		if have[n] {
			return "/bin/" + n
		}
		return ""
	}
	soundPaths = []string{sound}
	for _, want := range []string{"pw-play", "paplay", "canberra-gtk-play"} {
		cmd := SoundCommand()
		if len(cmd) == 0 || cmd[0] != "/bin/"+want {
			t.Fatalf("got %v, want %s", cmd, want)
		}
		have[want] = false
	}
	if cmd := SoundCommand(); cmd != nil {
		t.Fatalf("got %v with no player", cmd)
	}
	have = map[string]bool{"pw-play": true, "canberra-gtk-play": true}
	soundPaths = nil
	if cmd := SoundCommand(); len(cmd) == 0 || cmd[0] != "/bin/canberra-gtk-play" {
		t.Fatalf("got %v without a sound file", cmd)
	}
}
