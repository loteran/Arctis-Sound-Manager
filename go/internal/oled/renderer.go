package oled

import (
	"fmt"
	"math"
	"strconv"
	"strings"
)

// Layout constants from oled_renderer.py.
const (
	fontBigSize   = 20
	fontMedSize   = 16
	fontSmallSize = 10
	iconSize      = 20
	sideGap       = 4
)

// DefaultDisplayOrder is OledRenderer._DEFAULT_DISPLAY_ORDER.
var DefaultDisplayOrder = []string{"sonar_mode", "profile", "eq", "eq_chat", "media", "spare_battery", "anc", "weather"}

// WeatherData is weather_service.WeatherData.
type WeatherData struct {
	Temp      float64
	UnitLabel string // "°C" or "°F"
	Condition string
	IconID    int // 0=sun 1=cloud 2=rain 3=snow 4=fog 5=storm
	City      string
}

// TempText is f"{temp:g}{unit_label}".
func (w *WeatherData) TempText() string { return pyG(w.Temp) + w.UnitLabel }

// pyG is Python's format(x, "g").
func pyG(x float64) string {
	switch {
	case math.IsInf(x, 1):
		return "inf"
	case math.IsInf(x, -1):
		return "-inf"
	case math.IsNaN(x):
		return "nan"
	}
	return strconv.FormatFloat(x, 'g', 6, 64)
}

// RenderParams are render_status_image's keyword arguments. Start from
// DefaultRenderParams() to get Python's defaults.
type RenderParams struct {
	BatteryPercent      int
	Charging            bool
	TimeStr             string
	ActiveProfile       string
	Connected           bool
	BlinkState          bool
	EqPreset            string
	Weather             *WeatherData
	ShowTime            bool
	ShowBattery         bool
	ShowProfile         bool
	ShowEq              bool
	EqLabel             string
	ShowMicStatus       bool
	ShowSonarMode       bool
	ShowEqChat          bool
	ShowWeatherCity     bool
	MicStatus           string
	EqMode              string
	EqChatPreset        string
	EqChatScrollOffset  int
	ShowMedia           bool
	NowPlaying          string
	MediaScrollOffset   int
	DisplayOrder        []string       // nil = DefaultDisplayOrder
	FontSizes           map[string]int // missing keys take the renderer's defaults
	EqScrollOffset      int
	ProfileScrollOffset int
	ShowSpareBattery    bool
	SpareBatteryPercent int
	ShowAnc             bool
	AncMode             string
}

// DefaultRenderParams are render_status_image's defaults for the optional
// arguments.
func DefaultRenderParams() RenderParams {
	return RenderParams{
		Connected: true, BlinkState: true, ShowTime: true, ShowBattery: true,
		ShowProfile: true, ShowEq: true, EqLabel: "EQ", ShowMicStatus: true,
		ShowSonarMode: true, ShowWeatherCity: true, EqMode: "custom",
		SpareBatteryPercent: -1,
	}
}

// Renderer is oled_renderer.OledRenderer.
type Renderer struct {
	Width, Height int
	font          *Font // small (10): city, labels
}

// NewRenderer is OledRenderer(width, height).
func NewRenderer(width, height int) *Renderer {
	return &Renderer{Width: width, Height: height, font: LoadFont(fontSmallSize)}
}

func clampFont(v int) int { return max(7, min(30, v)) }

func floorDiv(a, b int) int {
	q := a / b
	if (a%b != 0) && ((a < 0) != (b < 0)) {
		q--
	}
	return q
}

func clampPct(p int) int { return max(0, min(100, p)) }

func runes(s string, n int) string {
	r := []rune(s)
	if len(r) > n {
		r = r[:n]
	}
	return string(r)
}

// drawBatteryIcon is _draw_battery_icon: the upright headset battery.
func drawBatteryIcon(c *Canvas, x, y, percent int, charging, blink bool) int {
	fillH := max(0, int(float64(8*clampPct(percent))/100))
	bolt := 0
	if charging && blink {
		bolt = 1
	}
	c.Stamp(fmt.Sprintf("battery:%d:%d", fillH, bolt), x, y)
	return 8
}

// drawMicIcon is _draw_mic_icon (size 8-30 after its own max(8, size)).
func drawMicIcon(c *Canvas, x, y, size int, muted bool) int {
	h := max(8, size)
	m := 0
	if muted {
		m = 1
	}
	c.Stamp(fmt.Sprintf("mic:%d:%d", h, m), x, y)
	return max(5, h*65/100)
}

// drawEqModeIcon is _draw_eq_mode_icon: a fake-bold S (Sonar) or C (Custom).
func drawEqModeIcon(c *Canvas, x, y int, eqMode string, size int) int {
	letter := "C"
	if eqMode == "sonar" {
		letter = "S"
	}
	f := LoadFont(size)
	lw := f.GetLength(letter, "")
	for _, o := range [][2]int{{0, 0}, {1, 0}, {0, 1}, {1, 1}} {
		c.Text(x+o[0], y-1+o[1], letter, f)
	}
	return lw + 1
}

// drawBatteryH is _draw_battery_h: the spare battery, lying on its side.
func drawBatteryH(c *Canvas, x, y, height, percent int) int {
	h := max(5, height)
	w := h * 2
	tipW := 2
	c.Rect(x, y, x+w-1, y+h-1, 1, 0)
	tipY := y + h/4
	c.Rect(x+w, tipY, x+w+tipW-1, y+h-1-h/4, -1, 1)
	fillW := int(float64((w-4)*clampPct(percent)) / 100)
	if fillW > 0 {
		c.Rect(x+2, y+2, x+1+fillW, y+h-3, -1, 1)
	}
	return w + tipW
}

// AncLabel is OledRenderer.anc_label.
func AncLabel(ancMode string) string {
	switch strings.ToLower(strings.TrimSpace(ancMode)) {
	case "on":
		return "ANC: On"
	case "transparent", "transparency":
		return "ANC: Transparency"
	case "off":
		return "ANC: Off"
	}
	return ""
}

// SpareBatteryText is OledRenderer.spare_battery_text.
func SpareBatteryText(percent int) string {
	if percent == 0 {
		return "--"
	}
	return fmt.Sprintf("%d%%", percent)
}

// AncShortLabel is OledRenderer.anc_short_label.
func AncShortLabel(ancMode string) string {
	return map[string]string{"ANC: On": "ANC on", "ANC: Off": "ANC off", "ANC: Transparency": "Transp."}[AncLabel(ancMode)]
}

type sideItem struct {
	kind, text string
	w, h, top  int
}

func sideStackHeight(items []sideItem) int {
	n := 0
	for _, i := range items {
		n += i.h
	}
	return n + sideGap*(len(items)-1)
}

func sideBatteryHeight(glyphH int) int { return max(5, glyphH-2) }

func contains(l []string, s string) bool {
	for _, x := range l {
		if x == s {
			return true
		}
	}
	return false
}

func (r *Renderer) weatherSideItems(w *WeatherData, order []string, showCity bool, szTmp, sparePct, szSpare int, ancMode string, szAnc int) []sideItem {
	if w == nil || !contains(order, "weather") {
		return nil
	}
	if showCity && w.City != "" {
		return nil
	}
	var items []sideItem
	if sparePct >= 0 {
		f := LoadFont(szSpare)
		text := SpareBatteryText(sparePct)
		_, top, _, bottom := f.GetBBox("0", "")
		iconW := sideBatteryHeight(bottom-top)*2 + 2
		items = append(items, sideItem{"spare", text, iconW + 3 + MeasureTextPixels(f, text), bottom - top, top})
	}
	if short := AncShortLabel(ancMode); short != "" {
		f := LoadFont(szAnc)
		_, top, _, bottom := f.GetBBox("A", "")
		items = append(items, sideItem{"anc", short, MeasureTextPixels(f, short), bottom - top, top})
	}
	if len(items) == 0 {
		return nil
	}
	tempW := LoadFont(szTmp).GetLength(w.TempText(), "")
	leftW := iconSize + 4 + tempW
	maxW := 0
	for _, i := range items {
		maxW = max(maxW, i.w)
	}
	if leftW+4+maxW > r.Width-1 {
		return nil
	}
	if sideStackHeight(items) > max(iconSize, szTmp) {
		return nil
	}
	return items
}

// drawWeatherIcon is _draw_weather_icon_id.
func drawWeatherIcon(c *Canvas, x, y, id int) {
	c.Stamp(fmt.Sprintf("weather:%d", id), x, y)
}

// MeasureTextPixels is _measure_text_pixels: the rightmost lit column + 1,
// found by rendering on a canvas ceil(getlength) + 32 wide.
func MeasureTextPixels(f *Font, text string) int {
	estimate := f.GetLength(text, "") + 32
	_, _, _, b := f.GetBBox(text, "")
	h := b + 2
	if h <= 0 {
		return estimate
	}
	c := NewCanvas(estimate, h)
	c.Text(0, 0, text, f)
	for x := estimate - 1; x >= 0; x-- {
		for y := 0; y < h; y++ {
			if c.Pix[y*estimate+x] {
				return x + 1
			}
		}
	}
	return estimate
}

// MeasureEqText is measure_eq_text.
func (r *Renderer) MeasureEqText(preset string, sz int, label string) int {
	return MeasureTextPixels(LoadFont(clampFont(sz)), label+": "+preset)
}

// MeasureProfileText is measure_profile_text.
func (r *Renderer) MeasureProfileText(profile string, sz int) int {
	return MeasureTextPixels(LoadFont(clampFont(sz)), "Profile: "+profile)
}

// MeasureEqChatText is measure_eq_chat_text.
func (r *Renderer) MeasureEqChatText(preset string, sz int) int {
	return MeasureTextPixels(LoadFont(clampFont(sz)), "Chat: "+preset)
}

// MeasureMediaText is measure_media_text.
func (r *Renderer) MeasureMediaText(nowPlaying string, sz int) int {
	return MeasureTextPixels(LoadFont(clampFont(sz)), nowPlaying)
}

func fsGet(fs map[string]int, k string, def int) int {
	if v, ok := fs[k]; ok {
		return v
	}
	return def
}

type sizes struct {
	time, battery, profile, eq, wtmp, eqChat, sonar, media, spare, anc int
}

func fontSizes(fs map[string]int) sizes {
	return sizes{
		time:    clampFont(fsGet(fs, "time", fontBigSize)),
		battery: clampFont(fsGet(fs, "battery", fontMedSize)),
		profile: clampFont(fsGet(fs, "profile", 8)),
		eq:      clampFont(fsGet(fs, "eq", 8)),
		wtmp:    clampFont(fsGet(fs, "weather_temp", fontBigSize)),
		eqChat:  clampFont(fsGet(fs, "eq_chat", 8)),
		sonar:   clampFont(fsGet(fs, "sonar_mode", 8)),
		media:   clampFont(fsGet(fs, "media", 8)),
		spare:   clampFont(fsGet(fs, "spare_battery", 10)),
		anc:     clampFont(fsGet(fs, "anc", 10)),
	}
}

// RenderStatusImage is render_status_image: all content at natural height,
// and the height of the pinned header (time row + separator).
func (r *Renderer) RenderStatusImage(p RenderParams) (*Canvas, int) {
	order := p.DisplayOrder
	if order == nil {
		order = DefaultDisplayOrder
	}
	fs := p.FontSizes
	sz := fontSizes(fs)

	fontTime := LoadFont(sz.time)
	fontBattery := LoadFont(sz.battery)
	fontProfile := LoadFont(sz.profile)
	fontEq := LoadFont(sz.eq)
	fontWtmp := LoadFont(sz.wtmp)
	fontEqChat := LoadFont(sz.eqChat)
	fontMedia := LoadFont(sz.media)
	fontSpare := LoadFont(sz.spare)
	fontAnc := LoadFont(sz.anc)
	ancText := ""
	if p.ShowAnc {
		ancText = AncLabel(p.AncMode)
	}
	spareShown := p.ShowSpareBattery && p.SpareBatteryPercent >= 0
	sparePct := -1
	if spareShown {
		sparePct = p.SpareBatteryPercent
	}
	ancArg := ""
	if ancText != "" {
		ancArg = p.AncMode
	}
	side := r.weatherSideItems(p.Weather, order, p.ShowWeatherCity, sz.wtmp, sparePct, sz.spare, ancArg, sz.anc)
	sideKinds := map[string]bool{}
	for _, i := range side {
		sideKinds[i.kind] = true
	}
	spareRow := spareShown && !sideKinds["spare"]
	ancRow := ancText != "" && !sideKinds["anc"]

	naturalH := r.naturalHeight(p, sz, order, spareRow, ancRow)
	bufH := max(r.Height, naturalH)
	c := NewCanvas(r.Width, bufH)
	y := 1
	headerH := 0

	if p.ShowTime || p.ShowBattery {
		batLeft := r.Width
		if p.ShowBattery {
			if !p.Connected {
				label := "Offline"
				batLeft = r.Width - fontBattery.GetLength(label, "") - 2
				c.Text(batLeft, y, label, fontBattery)
			} else {
				label := "?%"
				if p.BatteryPercent >= 0 {
					label = fmt.Sprintf("%d%%", max(0, p.BatteryPercent))
				}
				labelW := fontBattery.GetLength(label, "")
				iconW := 10
				batX := r.Width - iconW - labelW - 4
				batLeft = batX
				iconY := y + max(0, floorDiv(sz.time-14, 2))
				labelY := y + max(0, floorDiv(sz.time-sz.battery, 2))
				pct := p.BatteryPercent
				if pct < 0 {
					pct = 0
				}
				drawBatteryIcon(c, batX, iconY, pct, p.Charging, p.BlinkState)
				c.Text(batX+iconW, labelY, label, fontBattery)
			}
		}
		topRowRight := batLeft
		if p.ShowMicStatus && p.MicStatus != "" && p.ShowTime {
			micSize := max(6, min(sz.time, fsGet(fs, "mic", 12)))
			micWApprox := max(4, floorDiv(micSize*57, 100))
			micX := batLeft - micWApprox - 5
			timeRight := fontTime.GetLength(p.TimeStr, "") + 8
			if micX >= timeRight {
				micY := y + max(0, floorDiv(sz.time-micSize, 2))
				drawMicIcon(c, micX, micY, micSize, p.MicStatus == "muted")
				topRowRight = micX
			}
		}
		if p.ShowTime {
			c.Text(1, y-1, p.TimeStr, fontTime)
			if p.ShowSonarMode {
				modeSize := max(7, min(sz.time, sz.sonar))
				modeX := 1 + fontTime.GetLength(p.TimeStr, "") + 10
				modeY := y + max(0, floorDiv(sz.time-modeSize, 2))
				if modeX+modeSize+4 <= topRowRight {
					drawEqModeIcon(c, modeX, modeY, p.EqMode, modeSize)
				}
			}
			y += sz.time + 2
		} else {
			y += sz.battery + 2
		}
		c.HLine(0, r.Width-1, y)
		y += 3
		headerH = y
	}

	for _, el := range order {
		switch {
		case el == "profile" && p.ShowProfile:
			c.Text(1-p.ProfileScrollOffset, y, "Profile: "+p.ActiveProfile, fontProfile)
			y += sz.profile + 3
		case el == "eq" && p.ShowEq && p.EqPreset != "":
			c.Text(1-p.EqScrollOffset, y, p.EqLabel+": "+p.EqPreset, fontEq)
			y += sz.eq + 3
		case el == "weather" && p.Weather != nil:
			w := p.Weather
			y += 2
			iconH := max(iconSize, sz.wtmp)
			drawWeatherIcon(c, 1, y+floorDiv(iconH-iconSize, 2), w.IconID)
			temp := w.TempText()
			c.Text(iconSize+4, y, temp, fontWtmp)
			if p.ShowWeatherCity && w.City != "" {
				city := runes(w.City, 10)
				if r.weatherCityBelow(w, fontWtmp) {
					c.Text(iconSize+4, y+sz.wtmp+2, city, r.font)
				} else {
					tempW := fontWtmp.GetLength(temp, "")
					c.Text(iconSize+4+tempW+4, y+sz.wtmp-8, city, r.font)
				}
			}
			if len(side) > 0 {
				sy := y + max(0, floorDiv(iconH-sideStackHeight(side), 2))
				for _, it := range side {
					sx := r.Width - 1 - it.w
					if it.kind == "spare" {
						ih := sideBatteryHeight(it.h)
						iw := drawBatteryH(c, sx, sy+floorDiv(it.h-ih, 2), ih, p.SpareBatteryPercent)
						c.Text(sx+iw+3, sy-it.top, it.text, fontSpare)
					} else {
						c.Text(sx, sy-it.top, it.text, fontAnc)
					}
					sy += it.h + sideGap
				}
			}
			y += r.weatherRowHeight(w, p.ShowWeatherCity, sz.wtmp) + 1
		case el == "sonar_mode":
			// Drawn on the time row.
		case el == "eq_chat" && p.ShowEqChat && p.EqChatPreset != "":
			c.Text(1-p.EqChatScrollOffset, y, "Chat: "+p.EqChatPreset, fontEqChat)
			y += sz.eqChat + 3
		case el == "media" && p.ShowMedia && p.NowPlaying != "":
			c.Text(1-p.MediaScrollOffset, y, p.NowPlaying, fontMedia)
			y += sz.media + 3
		case el == "spare_battery" && spareRow:
			label := "Spare:"
			c.Text(1, y, label, fontSpare)
			iconX := 1 + fontSpare.GetLength(label, "") + 4
			iconH := max(5, sz.spare-1)
			iconW := drawBatteryH(c, iconX, y+1, iconH, p.SpareBatteryPercent)
			c.Text(iconX+iconW+4, y, SpareBatteryText(p.SpareBatteryPercent), fontSpare)
			y += sz.spare + 3
		case el == "anc" && ancRow:
			c.Text(1, y, ancText, fontAnc)
			y += sz.anc + 3
		}
	}
	return c, headerH
}

func (r *Renderer) weatherCityBelow(w *WeatherData, fontWtmp *Font) bool {
	tempW := fontWtmp.GetLength(w.TempText(), "")
	cityX := iconSize + 4 + tempW + 4
	return cityX+r.font.GetLength(runes(w.City, 10), "") > r.Width
}

func (r *Renderer) weatherRowHeight(w *WeatherData, showCity bool, szTmp int) int {
	rowH := max(iconSize, szTmp)
	if !(showCity && w.City != "") {
		return rowH
	}
	if r.weatherCityBelow(w, LoadFont(szTmp)) {
		return max(rowH, szTmp+2+fontSmallSize+2)
	}
	return max(rowH, szTmp-8+fontSmallSize+2)
}

func (r *Renderer) naturalHeight(p RenderParams, sz sizes, order []string, spareShown, ancShown bool) int {
	y := 1
	if p.ShowTime || p.ShowBattery {
		top := sz.battery + 2
		if p.ShowTime {
			top = sz.time + 2
		}
		y += top + 3
	}
	for _, el := range order {
		switch {
		case el == "profile" && p.ShowProfile:
			y += sz.profile + 3
		case el == "eq" && p.ShowEq: // no preset test here, as in Python
			y += sz.eq + 3
		case el == "weather" && p.Weather != nil:
			y += 2 + r.weatherRowHeight(p.Weather, p.ShowWeatherCity, sz.wtmp) + 1
		case el == "sonar_mode":
		case el == "eq_chat" && p.ShowEqChat && p.EqChatPreset != "":
			y += sz.eqChat + 3
		case el == "media" && p.ShowMedia && p.NowPlaying != "":
			y += sz.media + 3
		case el == "spare_battery" && spareShown:
			y += sz.spare + 3
		case el == "anc" && ancShown:
			y += sz.anc + 3
		}
	}
	return y
}

// RenderSplashImage is render_splash_image: "ASM" over "By Loteran".
func (r *Renderer) RenderSplashImage() []byte {
	c := NewCanvas(r.Width, r.Height)
	fontBy := LoadFont(16)
	by := "By Loteran"
	byY := r.Height - 18
	byW := fontBy.GetLength(by, "")
	c.Text(r.Width-byW-2, byY, by, fontBy)
	available := byY - 4
	asmSize := max(8, available-2)
	fontAsm := LoadFont(asmSize)
	asmW := fontAsm.GetLength("ASM", "")
	asmX := floorDiv(r.Width-asmW, 2)
	asmY := max(0, floorDiv(available-asmSize, 2)+2)
	c.Text(asmX, asmY, "ASM", fontAsm)
	c.Text(asmX+1, asmY, "ASM", fontAsm)
	return c.Bytes()
}

// CropFrame is crop_frame: Height rows from offset, the top headerH rows
// pinned, as panel bytes (row-major, MSB first).
func (r *Renderer) CropFrame(img *Canvas, offset, headerH, xOffset int) []byte {
	if headerH > 0 {
		header := img.Crop(xOffset, 0, r.Width, headerH)
		bodyH := max(0, r.Height-headerH)
		body := img.Crop(xOffset, headerH+offset, r.Width, bodyH)
		out := NewCanvas(r.Width, r.Height)
		out.Paste(header, 0, 0)
		out.Paste(body, 0, headerH)
		return out.Bytes()
	}
	return img.Crop(xOffset, offset, r.Width, r.Height).Bytes()
}

// RenderStatus is render_status, the legacy one-call wrapper.
func (r *Renderer) RenderStatus(p RenderParams, scrollOffset int) []byte {
	img, headerH := r.RenderStatusImage(p)
	return r.CropFrame(img, scrollOffset, headerH, 0)
}
