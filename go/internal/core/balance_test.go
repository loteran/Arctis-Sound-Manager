package core

import (
	"math"
	"testing"

	"github.com/loteran/arctis-sound-manager/go/internal/pw"
)

// The volume is read with the levels that are on the sink, so swapping (or
// removing) the balance keeps the master volume.
func TestChangedBalanceKeepsTheMasterVolume(t *testing.T) {
	s := pw.Sink{Volume: []float64{0.6, 0.3}, Channels: []string{"front-left", "front-right"}}
	main := MainVolume(s, [2]float64{1, 0.5})
	if math.Abs(main-0.6) > 1e-9 {
		t.Fatalf("master = %v, want 0.6", main)
	}
	for _, c := range []struct{ f, want [2]float64 }{
		{[2]float64{0.5, 1}, [2]float64{0.3, 0.6}},
		{[2]float64{1, 1}, [2]float64{0.6, 0.6}}, // switched off
	} {
		got := ChannelValues(s.Channels, main, c.f)
		if math.Abs(got[0]-c.want[0]) > 1e-9 || math.Abs(got[1]-c.want[1]) > 1e-9 {
			t.Errorf("factors %v: %v, want %v", c.f, got, c.want)
		}
	}
}
