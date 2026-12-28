package pwconf

import "testing"

func TestAbsentOutputIsNewsOnce(t *testing.T) {
	a := &AbsentOutputs{}
	steps := []struct {
		ch, saved string
		want      bool
	}{
		{"game", "usb", true}, {"game", "usb", false}, {"chat", "usb", true},
		{"game", "hdmi", true}, {"game", "", true}, {"game", "hdmi", true},
	}
	for i, s := range steps {
		if got := a.Note(s.ch, s.saved); got != s.want {
			t.Errorf("step %d (%s=%q): %v, want %v", i, s.ch, s.saved, got, s.want)
		}
	}
	if !(*AbsentOutputs)(nil).Note("game", "usb") {
		t.Error("without a memory every lookup is news")
	}
}
