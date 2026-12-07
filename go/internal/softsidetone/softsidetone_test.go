package softsidetone

import (
	"strings"
	"testing"
)

func TestParseMinQuantum(t *testing.T) {
	out := []byte("Found \"settings\" metadata 31\nupdate: id:0 key:'clock.min-quantum' value:'1440' type:''\n")
	if got := parseMinQuantum(out); got != "1440" {
		t.Fatalf("got %q", got)
	}
	// our own value is never what gets restored
	if got := parseMinQuantum([]byte("update: id:0 key:'clock.min-quantum' value:'128' type:''")); got != "" {
		t.Fatalf("got %q", got)
	}
	if got := parseMinQuantum([]byte("nothing")); got != "" {
		t.Fatalf("got %q", got)
	}
}

func TestGainsRiseWithLevel(t *testing.T) {
	for i := 1; i < len(Gains); i++ {
		if Gains[i] <= Gains[i-1] {
			t.Fatalf("level %d is not louder than level %d", i+1, i)
		}
	}
}

func TestConf(t *testing.T) {
	c := Conf(Want{Level: 3, Source: "alsa_input.x", Sink: `alsa_output."y"`})
	for _, want := range []string{
		`"Gain 1" = 15.6`,
		`target.object = "alsa_input.x"`,
		`target.object = "alsa_output.\"y\""`,
		`node.name = "input.asm-sidetone"`,
		`node.name = "output.asm-sidetone"`,
		`node.latency = 128/48000`,
		`plugin = gate_1410`,
	} {
		if !strings.Contains(c, want) {
			t.Errorf("conf lacks %s", want)
		}
	}
	if !strings.Contains(Conf(Want{Level: 1, Source: "a", Sink: "b"}), `"Gain 1" = 2.2`) {
		t.Error("level 1 gain")
	}
}
