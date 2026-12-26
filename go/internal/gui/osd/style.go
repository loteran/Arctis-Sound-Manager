// Package osd is the Go port of gui/chatmix_osd.py: the ChatMix bar (and
// the DAC wheel reading) floated at the bottom of the screen for a moment
// whenever the mix moves.
package osd

import (
	"fmt"
	"math"
	"strings"
)

// Style is osd_style / master_osd_style (the GNOME extension's JSON too).
type Style struct {
	LeftLabel   string   `json:"left_label"`
	RightLabel  string   `json:"right_label"`
	LeftColors  []string `json:"left_colors"`
	ChatColor   string   `json:"chat_color"`
	TextColor   string   `json:"text_color"`
	BgColor     string   `json:"bg_color"`
	BorderColor string   `json:"border_color"`
	CapColor    string   `json:"cap_color"`
	Fill        bool     `json:"fill,omitempty"`
	Tick        bool     `json:"-"`
}

// chatmixColorKeys is home_page._CHATMIX_CHANNEL_COLOR_KEYS.
var chatmixColorKeys = map[string]string{"game": "COLOR_GAME", "media": "COLOR_AUX", "aux": "COLOR_AUX2"}

// colorOf is theme.c(key); the theme map is expected to be complete
// (the active palette over steelseries, see app.ThemeColors).
func colorOf(theme map[string]string, key string) string {
	if v, ok := theme[key]; ok {
		return v
	}
	return "#000000"
}

// OSDStyle is osd_style(channels): the mixer page bar's labels and colours.
func OSDStyle(channels []string, theme map[string]string, tr func(string, string) string) Style {
	var included []string
	for _, ch := range []string{"game", "media", "aux"} {
		for _, c := range channels {
			if c == ch {
				included = append(included, ch)
				break
			}
		}
	}
	if len(included) == 0 {
		included = []string{"game"}
	}
	labels := make([]string, len(included))
	colors := make([]string, len(included))
	for i, ch := range included {
		labels[i] = tr("ui", ch)
		colors[i] = colorOf(theme, chatmixColorKeys[ch])
	}
	return Style{
		LeftLabel: strings.Join(labels, ", "), RightLabel: tr("ui", "chat"),
		LeftColors: colors, ChatColor: colorOf(theme, "COLOR_CHAT"),
		TextColor: colorOf(theme, "TEXT_SECONDARY"), BgColor: colorOf(theme, "BG_CARD"),
		BorderColor: colorOf(theme, "BORDER"), CapColor: colorOf(theme, "TEXT_PRIMARY"),
		Tick: true,
	}
}

// MasterStyle is master_osd_style(percent): the DAC wheel in the same frame.
func MasterStyle(percent int, theme map[string]string, tr func(string, string) string) Style {
	s := OSDStyle(nil, theme, tr)
	s.LeftLabel = tr("ui", "dac_wheel")
	s.RightLabel = fmt.Sprintf("%d%%", percent)
	s.LeftColors = []string{colorOf(theme, "COLOR_MASTER")}
	s.ChatColor = colorOf(theme, "BG_BUTTON")
	s.Fill = true
	s.Tick = false
	return s
}

func hexRGB(s string) [3]float64 {
	var x uint32
	if len(s) == 7 && s[0] == '#' {
		fmt.Sscanf(s[1:], "%06x", &x)
	}
	return [3]float64{float64(x>>16) / 255, float64(x>>8&0xff) / 255, float64(x&0xff) / 255}
}

// pyRound is Python's round() (half to even).
func pyRound(f float64) int { return int(math.RoundToEven(f)) }

// PercentagesToBarPosition is chatmix_percentages_to_bar_position.
func PercentagesToBarPosition(channelsPct, chatPct int) int {
	channelsPct = max(0, min(100, channelsPct))
	chatPct = max(0, min(100, chatPct))
	if chatPct <= channelsPct {
		return pyRound(float64(chatPct) / 2)
	}
	return pyRound(100 - float64(channelsPct)/2)
}

// BarPosition is chatmix_bar_position: nil when there is nothing to place
// the bar from.
func BarPosition(levels map[string]*int, channels []string) *int {
	chat := levels["chat"]
	if chat == nil {
		return nil
	}
	var sum, n int
	for _, ch := range channels {
		if v := levels[ch]; v != nil {
			sum += *v
			n++
		}
	}
	if n == 0 {
		return nil
	}
	p := PercentagesToBarPosition(pyRound(float64(sum)/float64(n)), *chat)
	return &p
}

// VolumeToMix is pactl.volume_to_mix.
func VolumeToMix(volume float64) int {
	g := math.Pow(math.Max(0, math.Min(1, volume)), 3)
	return pyRound(200 * g / (1 + g))
}
