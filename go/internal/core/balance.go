package core

import (
	"fmt"
	"log/slog"
	"math"
	"strings"

	"github.com/loteran/arctis-sound-manager/go/internal/pw"
)

// output_balance.py: separate left/right level on the headset sink.

const balanceTolerance = 0.01

// BalanceLevels is output_balance.levels(general_settings).
func BalanceLevels(get func(string) any) (float64, float64) {
	if on, _ := get("output_balance_enabled").(bool); !on {
		return 1, 1
	}
	pct := func(name string) float64 {
		var n int
		switch v := get(name).(type) {
		case nil:
			n = 100
		case int:
			n = v
		case bool:
			if v {
				n = 1
			}
		case float64:
			n = int(v)
		default:
			return 1
		}
		if n < 0 {
			n = 0
		}
		if n > 100 {
			n = 100
		}
		return float64(n) / 100
	}
	return pct("output_volume_left"), pct("output_volume_right")
}

func side(ch string) string {
	n := strings.ToLower(ch)
	if strings.Contains(n, "left") {
		return "left"
	}
	if strings.Contains(n, "right") {
		return "right"
	}
	return ""
}

// ChannelValues is output_balance.channel_values.
func ChannelValues(names []string, main float64, f [2]float64) []float64 {
	out := make([]float64, len(names))
	for i, n := range names {
		switch side(n) {
		case "left":
			out[i] = main * f[0]
		case "right":
			out[i] = main * f[1]
		default:
			out[i] = main
		}
	}
	return out
}

func channelNames(s pw.Sink) []string {
	if len(s.Channels) > 0 {
		return s.Channels
	}
	out := make([]string, len(s.Volume))
	for i := range out {
		out[i] = "mono"
	}
	return out
}

func maxf(v []float64) float64 {
	m := math.Inf(-1)
	for _, x := range v {
		m = math.Max(m, x)
	}
	return m
}

// MainVolume is output_balance.main_volume.
func MainVolume(s pw.Sink, f [2]float64) float64 {
	values := s.Volume
	if len(values) == 0 {
		return 0
	}
	lead := math.Max(f[0], f[1])
	if lead <= 0 {
		return maxf(values)
	}
	leadSides := map[string]bool{}
	if f[0] == lead {
		leadSides["left"] = true
	}
	if f[1] == lead {
		leadSides["right"] = true
	}
	var on []float64
	for i, n := range channelNames(s) {
		if i < len(values) && leadSides[side(n)] {
			on = append(on, values[i])
		}
	}
	if len(on) == 0 {
		return maxf(values)
	}
	return math.Min(1, maxf(on)/lead)
}

// IsBalanced is output_balance.is_balanced.
func IsBalanced(s pw.Sink, f [2]float64) bool {
	want := ChannelValues(channelNames(s), MainVolume(s, f), f)
	if len(want) != len(s.Volume) {
		return false
	}
	for i := range want {
		if math.Abs(want[i]-s.Volume[i]) > balanceTolerance {
			return false
		}
	}
	return true
}

// ApplyBalance is output_balance.apply.
func ApplyBalance(t *pw.Tools, log *slog.Logger, sinkNames []string, f [2]float64, current *[2]float64) (bool, error) {
	want := map[string]bool{}
	for _, n := range sinkNames {
		want[n] = true
	}
	sinks, err := t.PulseSinks()
	if err != nil {
		return false, err
	}
	changed := false
	for _, s := range sinks {
		if !want[s.Name] && !want[s.Props["node.name"]] {
			continue
		}
		if IsBalanced(s, f) {
			continue
		}
		read := f
		if current != nil {
			read = *current
		}
		main := math.Max(0, math.Min(1, MainVolume(s, read)))
		if err := t.SetSinkVolumes(s, ChannelValues(channelNames(s), main, f)); err != nil {
			return changed, err
		}
		log.Info(fmt.Sprintf("Output balance: %s → left %d%%, right %d%%", s.Name,
			int(math.RoundToEven(f[0]*100)), int(math.RoundToEven(f[1]*100))))
		changed = true
	}
	return changed, nil
}
