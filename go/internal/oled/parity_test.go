package oled

import (
	"bytes"
	"compress/gzip"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"os"
	"reflect"
	"strings"
	"sync"
	"syscall"
	"testing"
	"time"
)

// Parity with the Python modules: testdata/parity.json.gz, written by
// testdata/gen_parity.py.

type parityData struct {
	Text []struct {
		Size, X, Y, W, H int
		Text             string
		Img              string
		Len0, Len1       *float64
		BBox0            []int `json:"bbox0"`
		BBox1            []int `json:"bbox1"`
		Measure          *int
	}
	Render []struct {
		W, H    int
		Params  map[string]json.RawMessage
		ImgH    int `json:"img_h"`
		HeaderH int `json:"header_h"`
		Img     string
		Crops   []struct {
			Offset  int
			HeaderH int `json:"header_h"`
			XOffset int `json:"x_offset"`
			Frame   string
		}
		MeasureEq      int `json:"measure_eq"`
		MeasureProfile int `json:"measure_profile"`
		MeasureChat    int `json:"measure_chat"`
		MeasureMedia   int `json:"measure_media"`
	}
	Splash []struct {
		W, H  int
		Frame string
	}
	Protocol []struct {
		Kind       string
		Cfg        map[string]any
		Pixels     string
		Frames     []string
		Brightness map[string]string
		ReturnUI   string `json:"return_ui"`
		Preamble   []string
		Blank      []string
		CanGoDark  bool `json:"can_go_dark"`
	}
	Weather []struct {
		Body   json.RawMessage
		Lat    json.Number
		Lon    json.Number
		Units  string
		Stale  bool
		Calls  []call
		Result *pyWeather
	}
	Geocode []struct {
		Body   json.RawMessage
		Calls  []call
		Result *struct {
			Lat         float64 `json:"lat"`
			Lon         float64 `json:"lon"`
			DisplayName string  `json:"display_name"`
		}
	}
	Manager []struct {
		Cfg      string
		Settings map[string]any
		State    struct {
			Status     map[string]any
			HwEq       bool `json:"hw_eq"`
			Profile    string
			Playing    []string
			Presets    map[string]string
			NowPlaying string `json:"now_playing"`
			Away       bool
		}
		Clock string
		Steps []struct {
			Op     string
			Arg    int
			Params map[string]json.RawMessage
			Sent   [][]any
			Error  *string
		}
	}
	OledCfgs map[string]map[string]any `json:"oled_cfgs"`
}

type call struct {
	URL     string
	UA      string
	Timeout float64
}

type pyWeather struct {
	Temp      float64 `json:"temp"`
	UnitLabel string  `json:"unit_label"`
	Condition string  `json:"condition"`
	IconID    int     `json:"icon_id"`
	City      string  `json:"city"`
}

var (
	parityOnce sync.Once
	parity     *parityData
	parityErr  error
)

func loadParity(t *testing.T) *parityData {
	t.Helper()
	parityOnce.Do(func() {
		raw, err := os.ReadFile("testdata/parity.json.gz")
		if err != nil {
			parityErr = err
			return
		}
		zr, err := gzip.NewReader(bytes.NewReader(raw))
		if err != nil {
			parityErr = err
			return
		}
		dec := json.NewDecoder(zr)
		dec.UseNumber()
		var d parityData
		parityErr = dec.Decode(&d)
		parity = &d
	})
	if parityErr != nil {
		if errors.Is(parityErr, os.ErrNotExist) {
			t.Skip("testdata/parity.json.gz missing")
		}
		t.Fatal(parityErr)
	}
	return parity
}

func unhex(t *testing.T, s string) []byte {
	t.Helper()
	b, err := hex.DecodeString(s)
	if err != nil {
		t.Fatal(err)
	}
	return b
}

// diffRows shows where two mode-1 images differ.
func diffRows(a, b []byte, w int) string {
	stride := (w + 7) / 8
	var sb strings.Builder
	for y := 0; y*stride < len(a) && y*stride < len(b); y++ {
		ra, rb := a[y*stride:(y+1)*stride], b[y*stride:(y+1)*stride]
		if !bytes.Equal(ra, rb) {
			fmt.Fprintf(&sb, "row %d\n go %s\n py %s\n", y, bitsStr(ra, w), bitsStr(rb, w))
			if sb.Len() > 2000 {
				break
			}
		}
	}
	return sb.String()
}

func bitsStr(r []byte, w int) string {
	s := make([]byte, w)
	for x := 0; x < w; x++ {
		s[x] = '.'
		if r[x/8]&(0x80>>(x%8)) != 0 {
			s[x] = '#'
		}
	}
	return string(s)
}

func TestTextParity(t *testing.T) {
	d := loadParity(t)
	bad := 0
	for i, c := range d.Text {
		f := LoadFont(c.Size)
		cv := NewCanvas(c.W, c.H)
		cv.Text(c.X, c.Y, c.Text, f)
		want := unhex(t, c.Img)
		if got := cv.Bytes(); !bytes.Equal(got, want) {
			bad++
			if bad < 4 {
				t.Errorf("text %d size %d %q at (%d,%d):\n%s", i, c.Size, c.Text, c.X, c.Y, diffRows(got, want, c.W))
			}
		}
		if c.Len0 == nil {
			continue
		}
		if g := f.GetLength(c.Text, ""); float64(g) != *c.Len0 {
			t.Errorf("text %d getlength: go %d py %v", i, g, *c.Len0)
		}
		if g := f.GetLength(c.Text, "1"); float64(g) != *c.Len1 {
			t.Errorf("text %d getlength(1): go %d py %v", i, g, *c.Len1)
		}
		x0, y0, x1, y1 := f.GetBBox(c.Text, "")
		if g := []int{x0, y0, x1, y1}; !reflect.DeepEqual(g, c.BBox0) {
			t.Errorf("text %d getbbox: go %v py %v", i, g, c.BBox0)
		}
		x0, y0, x1, y1 = f.GetBBox(c.Text, "1")
		if g := []int{x0, y0, x1, y1}; !reflect.DeepEqual(g, c.BBox1) {
			t.Errorf("text %d getbbox(1): go %v py %v", i, g, c.BBox1)
		}
		if g := MeasureTextPixels(f, c.Text); g != *c.Measure {
			t.Errorf("text %d measure: go %d py %d", i, g, *c.Measure)
		}
	}
	if bad > 0 {
		t.Errorf("%d/%d text renders differ", bad, len(d.Text))
	}
	t.Logf("%d text cases", len(d.Text))
}

func decodeParams(t *testing.T, raw map[string]json.RawMessage) RenderParams {
	t.Helper()
	p := DefaultRenderParams()
	get := func(k string, dst any) {
		if err := json.Unmarshal(raw[k], dst); err != nil {
			t.Fatalf("%s: %v", k, err)
		}
	}
	get("battery_percent", &p.BatteryPercent)
	get("charging", &p.Charging)
	get("time_str", &p.TimeStr)
	get("active_profile", &p.ActiveProfile)
	get("connected", &p.Connected)
	get("blink_state", &p.BlinkState)
	get("eq_preset", &p.EqPreset)
	var w *pyWeather
	get("weather", &w)
	if w != nil {
		p.Weather = &WeatherData{Temp: w.Temp, UnitLabel: w.UnitLabel, Condition: w.Condition, IconID: w.IconID, City: w.City}
	}
	get("show_time", &p.ShowTime)
	get("show_battery", &p.ShowBattery)
	get("show_profile", &p.ShowProfile)
	get("show_eq", &p.ShowEq)
	get("eq_label", &p.EqLabel)
	get("show_mic_status", &p.ShowMicStatus)
	get("show_sonar_mode", &p.ShowSonarMode)
	get("show_eq_chat", &p.ShowEqChat)
	get("show_weather_city", &p.ShowWeatherCity)
	get("mic_status", &p.MicStatus)
	get("eq_mode", &p.EqMode)
	get("eq_chat_preset", &p.EqChatPreset)
	get("eq_chat_scroll_offset", &p.EqChatScrollOffset)
	get("show_media", &p.ShowMedia)
	get("now_playing", &p.NowPlaying)
	get("media_scroll_offset", &p.MediaScrollOffset)
	get("display_order", &p.DisplayOrder)
	get("font_sizes", &p.FontSizes)
	get("eq_scroll_offset", &p.EqScrollOffset)
	get("profile_scroll_offset", &p.ProfileScrollOffset)
	get("show_spare_battery", &p.ShowSpareBattery)
	get("spare_battery_percent", &p.SpareBatteryPercent)
	get("show_anc", &p.ShowAnc)
	get("anc_mode", &p.AncMode)
	return p
}

func TestRenderParity(t *testing.T) {
	d := loadParity(t)
	bad, frames := 0, 0
	for i, c := range d.Render {
		r := NewRenderer(c.W, c.H)
		p := decodeParams(t, c.Params)
		img, hh := r.RenderStatusImage(p)
		if img.H != c.ImgH || hh != c.HeaderH {
			t.Errorf("render %d: size/header go %d/%d py %d/%d", i, img.H, hh, c.ImgH, c.HeaderH)
			bad++
			continue
		}
		want := unhex(t, c.Img)
		if got := img.Bytes(); !bytes.Equal(got, want) {
			bad++
			if bad < 4 {
				t.Errorf("render %d (%dx%d) differs:\n%s", i, c.W, c.H, diffRows(got, want, c.W))
			}
		}
		for j, cr := range c.Crops {
			frames++
			if got := r.CropFrame(img, cr.Offset, cr.HeaderH, cr.XOffset); !bytes.Equal(got, unhex(t, cr.Frame)) {
				t.Errorf("render %d crop %d differs", i, j)
			}
		}
		fs := p.FontSizes
		if g := r.MeasureEqText(p.EqPreset, fsGet(fs, "eq", 8), p.EqLabel); g != c.MeasureEq {
			t.Errorf("render %d measure_eq go %d py %d", i, g, c.MeasureEq)
		}
		if g := r.MeasureProfileText(p.ActiveProfile, fsGet(fs, "profile", 8)); g != c.MeasureProfile {
			t.Errorf("render %d measure_profile go %d py %d", i, g, c.MeasureProfile)
		}
		if g := r.MeasureEqChatText(p.EqChatPreset, fsGet(fs, "eq_chat", 8)); g != c.MeasureChat {
			t.Errorf("render %d measure_chat go %d py %d", i, g, c.MeasureChat)
		}
		if g := r.MeasureMediaText(p.NowPlaying, fsGet(fs, "media", 8)); g != c.MeasureMedia {
			t.Errorf("render %d measure_media go %d py %d", i, g, c.MeasureMedia)
		}
	}
	for _, s := range d.Splash {
		if got := NewRenderer(s.W, s.H).RenderSplashImage(); !bytes.Equal(got, unhex(t, s.Frame)) {
			t.Errorf("splash %dx%d differs:\n%s", s.W, s.H, diffRows(got, unhex(t, s.Frame), s.W))
		}
	}
	t.Logf("%d states, %d cropped frames, %d splashes", len(d.Render), frames, len(d.Splash))
}

func cfgInt(m map[string]any, k string) int {
	n, _ := m[k].(json.Number).Int64()
	return int(n)
}

func TestProtocolParity(t *testing.T) {
	d := loadParity(t)
	hexes := func(ps [][]byte) []string {
		out := []string{}
		for _, p := range ps {
			out = append(out, hex.EncodeToString(p))
		}
		return out
	}
	for i, c := range d.Protocol {
		base := NovaProtocol{ReportID: cfgInt(c.Cfg, "report_id"), Width: cfgInt(c.Cfg, "width"),
			Height: cfgInt(c.Cfg, "height"), FrameReportSize: cfgInt(c.Cfg, "frame_report_size"),
			ControlReportSize: cfgInt(c.Cfg, "control_report_size"), MinBrightness: cfgInt(c.Cfg, "min_brightness")}
		var p Protocol
		if c.Kind == "nova" {
			base.Transpose, _ = c.Cfg["transpose"].(bool)
			base.YOffset = cfgInt(c.Cfg, "y_offset")
			p = &base
		} else {
			sp, err := NewSiberiaProtocol(base, c.Cfg["packing"].(string))
			if err != nil {
				t.Fatal(err)
			}
			p = sp
		}
		px := unhex(t, c.Pixels)
		if g := hexes(p.BuildFramePackets(px, base.Width, base.Height)); !reflect.DeepEqual(g, c.Frames) {
			t.Errorf("protocol %d (%s %v) frames differ", i, c.Kind, c.Cfg)
		}
		for l, want := range c.Brightness {
			var lv int
			fmt.Sscan(l, &lv)
			if g := hex.EncodeToString(p.BuildBrightnessPacket(lv)); g != want {
				t.Errorf("protocol %d brightness %d: go %s py %s", i, lv, g, want)
			}
		}
		if g := hex.EncodeToString(p.BuildReturnToUIPacket()); g != c.ReturnUI {
			t.Errorf("protocol %d return-to-ui differs", i)
		}
		if g := hexes(p.BuildPreamblePackets()); !reflect.DeepEqual(g, c.Preamble) {
			t.Errorf("protocol %d preamble: go %v py %v", i, g, c.Preamble)
		}
		if g := hexes(p.BuildBlankFramePackets()); !reflect.DeepEqual(g, c.Blank) {
			t.Errorf("protocol %d blank frame differs", i)
		}
		if p.CanGoDark() != c.CanGoDark {
			t.Errorf("protocol %d can_go_dark", i)
		}
	}
	t.Logf("%d protocol configurations", len(d.Protocol))
}

// fakeHTTP answers every request with body (raw JSON text; JSON null =
// transport error) and records the requests.
type fakeHTTP struct {
	body  json.RawMessage
	calls []call
}

func (f *fakeHTTP) Do(req *http.Request) (*http.Response, error) {
	dl, _ := req.Context().Deadline()
	f.calls = append(f.calls, call{URL: req.URL.String(), UA: req.Header.Get("User-Agent"),
		Timeout: time.Until(dl).Round(time.Second).Seconds()})
	if string(f.body) == "null" {
		return nil, errors.New("HTTP Error 503")
	}
	text := []byte(f.body)
	var s string
	if json.Unmarshal(f.body, &s) == nil {
		text = []byte(s) // a str body is sent as is
	}
	return &http.Response{StatusCode: 200, Body: io.NopCloser(bytes.NewReader(text))}, nil
}

func numArg(n json.Number) any {
	if i, err := n.Int64(); err == nil && !strings.ContainsAny(string(n), ".eE") {
		return int(i)
	}
	f, _ := n.Float64()
	return f
}

func TestWeatherParity(t *testing.T) {
	d := loadParity(t)
	for i, c := range d.Weather {
		fh := &fakeHTTP{body: c.Body}
		s := NewWeatherService(nil)
		s.Client = fh
		if c.Stale {
			s.cache = &WeatherData{Temp: 1.5, UnitLabel: "°C", Condition: "Clear", IconID: 0, City: "Old"}
		}
		res := s.Fetch(numArg(c.Lat), numArg(c.Lon), c.Units, "Paris")
		var got *pyWeather
		if res != nil {
			got = &pyWeather{res.Temp, res.UnitLabel, res.Condition, res.IconID, res.City}
		}
		if !reflect.DeepEqual(got, c.Result) {
			t.Errorf("weather %d (%s): go %+v py %+v", i, c.Body, got, c.Result)
		}
		if !reflect.DeepEqual(fh.calls, c.Calls) {
			t.Errorf("weather %d requests: go %+v py %+v", i, fh.calls, c.Calls)
		}
	}
	for i, c := range d.Geocode {
		fh := &fakeHTTP{body: c.Body}
		s := NewWeatherService(nil)
		s.Client = fh
		r := s.Geocode("Paris & Co, FR")
		if (r == nil) != (c.Result == nil) || (r != nil && (r.Lat != c.Result.Lat || r.Lon != c.Result.Lon || r.DisplayName != c.Result.DisplayName)) {
			t.Errorf("geocode %d: go %+v py %+v", i, r, c.Result)
		}
		if !reflect.DeepEqual(fh.calls, c.Calls) {
			t.Errorf("geocode %d requests: go %+v py %+v", i, fh.calls, c.Calls)
		}
	}
}

func TestWeatherCache(t *testing.T) {
	fh := &fakeHTTP{body: json.RawMessage(`{"current": {"temperature_2m": 10, "weathercode": 0}}`)}
	now := time.Unix(1_000_000, 0)
	s := NewWeatherService(nil)
	s.Client, s.Now = fh, func() time.Time { return now }
	s.Get(1.0, 2.0, "celsius", "X")
	s.Get(1.0, 2.0, "celsius", "X")
	if len(fh.calls) != 1 {
		t.Fatalf("fresh cache refetched: %d calls", len(fh.calls))
	}
	now = now.Add(WeatherTTL)
	s.Get(1.0, 2.0, "celsius", "X")
	s.Invalidate()
	s.Get(1.0, 2.0, "celsius", "X")
	if len(fh.calls) != 3 {
		t.Fatalf("expired / invalidated cache not refetched: %d calls", len(fh.calls))
	}
}

// noNetwork fails the test on any request: tests never go online.
type noNetwork struct{ t *testing.T }

func (n noNetwork) Do(req *http.Request) (*http.Response, error) {
	n.t.Errorf("unexpected HTTP request: %s", req.URL)
	return nil, errors.New("no network in tests")
}

func offlineWeather(t *testing.T, now time.Time) *WeatherService {
	s := NewWeatherService(nil)
	s.Client, s.Now = noNetwork{t}, func() time.Time { return now }
	return s
}

// ── manager ─────────────────────────────────────────────────────────────

type fakeHost struct {
	mu      sync.Mutex
	sent    [][]any
	status  map[string]any
	hwEq    bool
	profile string
	playing []string
	presets map[string]string
	err     error
}

func (h *fakeHost) SendReport(iface, rt int, data []byte, _ time.Duration) error {
	h.mu.Lock()
	defer h.mu.Unlock()
	h.sent = append(h.sent, []any{rt, iface, hex.EncodeToString(data)})
	return h.err
}
func (h *fakeHost) DeviceID() uint64                     { return 1 }
func (h *fakeHost) ParsedStatus() (map[string]any, bool) { return h.status, h.status != nil }
func (h *fakeHost) ActiveProfileName() string            { return h.profile }
func (h *fakeHost) PlayingChannels() []string            { return h.playing }
func (h *fakeHost) HardwareEqActive() bool               { return h.hwEq }
func (h *fakeHost) SonarPreset(ch string) string {
	if p, ok := h.presets[ch]; ok {
		return p
	}
	return "Flat"
}

type mapSettings map[string]any

func (s mapSettings) Get(k string) any { return s[k] }

type fakeSession struct {
	np   string
	away bool
}

func (s *fakeSession) NowPlaying() string { return s.np }
func (s *fakeSession) UserAway() bool     { return s.away }
func (s *fakeSession) Close()             {}

// jsonValue turns json.Number into int / float64, as Python had them.
func jsonValue(v any) any {
	switch x := v.(type) {
	case json.Number:
		return numArg(x)
	case []any:
		out := make([]any, len(x))
		for i, e := range x {
			out[i] = jsonValue(e)
		}
		return out
	case map[string]any:
		out := map[string]any{}
		for k, e := range x {
			out[k] = jsonValue(e)
		}
		return out
	}
	return v
}

func toConfig(m map[string]any) *Config {
	if m == nil {
		return nil
	}
	c := DefaultConfig()
	c.Interface, c.ReportID, c.WValue = cfgInt(m, "interface"), cfgInt(m, "report_id"), cfgInt(m, "wvalue")
	c.Width, c.Height = cfgInt(m, "width"), cfgInt(m, "height")
	c.FrameReportSize, c.ControlReportSize = cfgInt(m, "frame_report_size"), cfgInt(m, "control_report_size")
	c.MinBrightness, c.YOffset = cfgInt(m, "min_brightness"), cfgInt(m, "y_offset")
	c.ReloadOnExit, c.Transpose = m["reload_on_exit"].(bool), m["transpose"].(bool)
	c.Protocol, c.Packing = m["protocol"].(string), m["packing"].(string)
	c.Keepalive = m["keepalive"].(bool)
	return &c
}

func TestManagerParity(t *testing.T) {
	d := loadParity(t)
	steps := 0
	for i, mc := range d.Manager {
		st := mc.State
		var status map[string]any
		if st.Status != nil {
			status = jsonValue(st.Status).(map[string]any)
		}
		host := &fakeHost{status: status, hwEq: st.HwEq, profile: st.Profile, playing: st.Playing, presets: st.Presets}
		settings := mapSettings(jsonValue(mc.Settings).(map[string]any))
		sess := &fakeSession{np: st.NowPlaying, away: st.Away}
		clock, err := time.ParseInLocation("2006-01-02 15:04:05", mc.Clock, time.Local)
		if err != nil {
			t.Fatal(err)
		}
		m, err := NewManager(host, settings, sess, toConfig(d.OledCfgs[mc.Cfg]), offlineWeather(t, clock), nil)
		if err != nil {
			t.Fatal(err)
		}
		m.Now = func() time.Time { return clock }
		m.Sleep = func(time.Duration) {}
		m.weather.cache = &WeatherData{Temp: 18.5, UnitLabel: "°C", Condition: "x", IconID: 2, City: "Paris"}
		m.weather.cacheTS = clock.Add(time.Hour)
		for j, s := range mc.Steps {
			steps++
			host.sent = nil
			var err error
			switch s.Op {
			case "brightness":
				m.SetBrightness(s.Arg)
			case "splash":
				m.showSplash()
				m.splashUntil = time.Time{}
			case "update":
				err = m.UpdateDisplay(true)
			case "update_idle":
				err = m.UpdateDisplay(false)
			case "dark":
				m.goDark()
			case "hand_back":
				m.handBackScreen()
			case "away":
				m.lastUpdate = time.Unix(0, 0)
				m.applyAway()
			case "refresh":
				err = m.Refresh()
			case "custom_off":
				err = m.SetCustomDisplay(false)
			case "custom_on":
				err = m.SetCustomDisplay(true)
			case "wheel":
				m.screenOff = true
				m.wakePend.Set()
				m.OnStatusChanged("chat_mix", 1)
				m.OnStatusChanged("chat_mix", 2)
				m.wakePend.Clear()
				m.wake()
			case "keep":
				m.keepBrightness(m.gsInt("oled_brightness"))
			case "stop":
				m.running = true
				m.Stop()
			}
			if (err != nil) != (s.Error != nil) {
				t.Errorf("manager %d step %d %s: error go %v py %v", i, j, s.Op, err, s.Error)
			}
			if len(s.Params) > 0 && m.lastParams != nil {
				for _, k := range []string{"eq_chat_scroll_offset", "media_scroll_offset", "eq_scroll_offset", "profile_scroll_offset"} {
					s.Params[k] = json.RawMessage("0")
				}
				wp := decodeParams(t, s.Params)
				gp := *m.lastParams
				if (gp.Weather == nil) != (wp.Weather == nil) || (gp.Weather != nil && *gp.Weather != *wp.Weather) {
					t.Errorf("manager %d step %d: weather go %+v py %+v", i, j, gp.Weather, wp.Weather)
				}
				gp.Weather, wp.Weather = nil, nil
				if !reflect.DeepEqual(gp, wp) {
					t.Errorf("manager %d step %d %s: render params\n go %+v\n py %+v", i, j, s.Op, gp, wp)
				}
			}
			want := make([][]any, len(s.Sent))
			for k, x := range s.Sent {
				want[k] = []any{numArg(x[0].(json.Number)), numArg(x[1].(json.Number)), x[2]}
			}
			got := host.sent
			if got == nil {
				got = [][]any{}
			}
			if !reflect.DeepEqual(got, want) {
				t.Errorf("manager %d (%s) step %d %s: %d reports, py %d", i, mc.Cfg, j, s.Op, len(got), len(want))
				for k := 0; k < len(got) && k < len(want); k++ {
					if !reflect.DeepEqual(got[k], want[k]) {
						g, w := got[k][2].(string), want[k][2].(string)
						t.Errorf("  report %d: go %v/%v %.60s… py %v/%v %.60s…", k, got[k][0], got[k][1], g, want[k][0], want[k][1], w)
					}
				}
			}
		}
	}
	t.Logf("%d manager scenarios, %d steps", len(d.Manager), steps)
}

func TestSendRetriesAndBreaker(t *testing.T) {
	host := &fakeHost{status: map[string]any{}, profile: "P", err: fmt.Errorf("busy: %w", syscall.EBUSY)}
	m, _ := NewManager(host, mapSettings{"oled_custom_display": true}, nil, nil, offlineWeather(t, time.Now()), nil)
	m.Sleep = func(time.Duration) {}
	if m.sendPacket([]byte{1}, true) {
		t.Fatal("failing send reported ok")
	}
	if len(host.sent) != maxSendAttempts || m.lastSendErrno != syscall.EBUSY {
		t.Fatalf("attempts %d errno %v", len(host.sent), m.lastSendErrno)
	}
	m.currentImage, m.headerH = NewCanvas(128, 64), 0
	for i := 0; i < busyFailThreshold; i++ {
		m.sendCurrentFrame()
	}
	if m.suspendUntil.IsZero() {
		t.Fatal("breaker did not open after busy frames")
	}
	host.sent = nil
	m.sendCurrentFrame()
	if len(host.sent) != 0 {
		t.Fatal("frame sent while suspended")
	}
	// ETIMEDOUT: delivered, and after two the short timeout.
	host.err = fmt.Errorf("t: %w", syscall.ETIMEDOUT)
	m.sendPacket([]byte{1}, true)
	m.sendPacket([]byte{1}, true)
	if m.sendTimeout != SendTimeoutUnacked {
		t.Fatalf("timeout %v", m.sendTimeout)
	}
	host.err = nil
	m.sendPacket([]byte{1}, true)
	if m.sendTimeout != SendTimeout {
		t.Fatalf("timeout not restored: %v", m.sendTimeout)
	}
	host.err = ErrNoDevice
	host.sent = nil
	if m.sendPacket([]byte{1}, true) || len(host.sent) != 1 {
		t.Fatal("no-device send retried or reported ok")
	}
}

func TestConfigFromProfiles(t *testing.T) {
	want := map[string]Config{
		"nova_pro_wired.yaml": func() Config {
			c := DefaultConfig()
			c.Height, c.YOffset, c.FrameReportSize, c.ReloadOnExit = 52, 12, 521, true
			return c
		}(),
		"arctis_pro_wireless.yaml": func() Config {
			c := DefaultConfig()
			c.Protocol, c.Interface, c.ReportID, c.Height = "siberia_840", 0, 0, 48
			c.FrameReportSize, c.ControlReportSize, c.Packing = 1025, 33, "page_lsb"
			return c
		}(),
	}
	for f, w := range want {
		name := map[string]string{"nova_pro_wired.yaml": "arctis_nova_pro_wired.yaml"}[f]
		if name == "" {
			name = f
		}
		c, err := LoadConfig("../../../src/arctis_sound_manager/devices/" + name)
		if err != nil {
			t.Skip(err)
		}
		if c == nil || *c != w {
			t.Errorf("%s: %+v", name, c)
		}
	}
	if c, err := ParseConfig([]byte("device:\n  name: x\n")); c != nil || err != nil {
		t.Errorf("screenless profile: %v %v", c, err)
	}
}
