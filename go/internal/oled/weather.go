package oled

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"net/url"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/loteran/arctis-sound-manager/go/internal/pyfmt"
)

// weather_service.py: Open-Meteo (no API key) + Nominatim geocoding.
const (
	NominatimURL   = "https://nominatim.openstreetmap.org/search"
	OpenMeteoURL   = "https://api.open-meteo.com/v1/forecast"
	weatherTimeout = 8 * time.Second
	WeatherTTL     = 1800 * time.Second
	userAgent      = "ArctisWeather/1.0"
)

var wmoLabel = map[int]string{
	0: "Clear", 1: "Mostly clear", 2: "Partly cloudy", 3: "Overcast",
	45: "Fog", 48: "Icy fog",
	51: "Lt drizzle", 53: "Drizzle", 55: "Hvy drizzle",
	61: "Lt rain", 63: "Rain", 65: "Hvy rain",
	71: "Lt snow", 73: "Snow", 75: "Hvy snow", 77: "Snow grains",
	80: "Showers", 81: "Showers", 82: "Hvy showers",
	85: "Snow shower", 86: "Hvy snow shower",
	95: "Thunderstorm", 96: "T-storm+hail", 99: "T-storm+hail",
}

var wmoIcon = map[int]int{
	0: 0, 1: 0, 2: 1, 3: 1,
	45: 4, 48: 4,
	51: 2, 53: 2, 55: 2,
	61: 2, 63: 2, 65: 2,
	71: 3, 73: 3, 75: 3, 77: 3,
	80: 2, 81: 2, 82: 2,
	85: 3, 86: 3,
	95: 5, 96: 5, 99: 5,
}

// GeoResult is weather_service.GeoResult.
type GeoResult struct {
	Lat, Lon    float64
	DisplayName string
}

// HTTPDoer is what the service fetches with (*http.Client in the daemon, a
// fake in tests).
type HTTPDoer interface {
	Do(*http.Request) (*http.Response, error)
}

// WeatherService is weather_service.WeatherService: one cached reading,
// fresh for 30 minutes, the stale one kept when a fetch fails.
type WeatherService struct {
	Client       HTTPDoer
	Now          func() time.Time
	Log          *slog.Logger
	NominatimURL string
	OpenMeteoURL string

	mu      sync.Mutex
	cache   *WeatherData
	cacheTS time.Time
}

// NewWeatherService uses http.DefaultClient and the real endpoints.
func NewWeatherService(log *slog.Logger) *WeatherService {
	if log == nil {
		log = slog.New(slog.NewTextHandler(io.Discard, nil))
	}
	return &WeatherService{Client: http.DefaultClient, Now: time.Now, Log: log,
		NominatimURL: NominatimURL, OpenMeteoURL: OpenMeteoURL}
}

// urlencode is urllib.parse.urlencode over ordered pairs.
func urlencode(kv ...string) string {
	parts := make([]string, 0, len(kv)/2)
	for i := 0; i+1 < len(kv); i += 2 {
		parts = append(parts, url.QueryEscape(kv[i])+"="+url.QueryEscape(kv[i+1]))
	}
	return strings.Join(parts, "&")
}

// pyStr is str(v) for a coordinate setting (int or float).
func pyStr(v any) string {
	switch x := v.(type) {
	case float64:
		return pyfmt.Float(x)
	case float32:
		return pyfmt.Float(float64(x))
	case int:
		return strconv.Itoa(x)
	case int64:
		return strconv.FormatInt(x, 10)
	case string:
		return x
	}
	return fmt.Sprint(v)
}

func (s *WeatherService) get(rawURL string) ([]byte, error) {
	ctx, cancel := context.WithTimeout(context.Background(), weatherTimeout)
	defer cancel()
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, rawURL, nil)
	if err != nil {
		return nil, err
	}
	req.Header.Set("User-Agent", userAgent)
	resp, err := s.Client.Do(req)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	if resp.StatusCode >= 400 {
		return nil, fmt.Errorf("HTTP Error %d", resp.StatusCode)
	}
	return io.ReadAll(resp.Body)
}

// Geocode is WeatherService.geocode: the first Nominatim hit, its display
// name cut at the first comma; nil on any failure.
func (s *WeatherService) Geocode(city string) *GeoResult {
	body, err := s.get(s.NominatimURL + "?" + urlencode("q", city, "format", "json", "limit", "1"))
	res, err := func() (*GeoResult, error) {
		if err != nil {
			return nil, err
		}
		var results []map[string]any
		if err := json.Unmarshal(body, &results); err != nil {
			return nil, err
		}
		if len(results) == 0 {
			return nil, nil
		}
		r := results[0]
		name := city
		if d, ok := r["display_name"].(string); ok {
			name = d
		}
		short := pyfmt.Strip(strings.SplitN(name, ",", 2)[0])
		lat, err := pyFloat(r["lat"])
		if err != nil {
			return nil, err
		}
		lon, err := pyFloat(r["lon"])
		if err != nil {
			return nil, err
		}
		return &GeoResult{Lat: lat, Lon: lon, DisplayName: short}, nil
	}()
	if err != nil {
		s.Log.Warn(fmt.Sprintf("Geocoding failed for %s: %v", pyfmt.Repr(city), err))
		return nil
	}
	return res
}

// pyFloat is float(v) for a JSON value.
func pyFloat(v any) (float64, error) {
	switch x := v.(type) {
	case float64:
		return x, nil
	case bool:
		if x {
			return 1, nil
		}
		return 0, nil
	case string:
		if f, ok := pyfmt.ParseFloat(x); ok {
			return f, nil
		}
		return 0, fmt.Errorf("could not convert string to float: %s", pyfmt.Repr(x))
	}
	return 0, fmt.Errorf("float() argument must be a string or a real number")
}

// pyInt is int(v) for a JSON value.
func pyInt(v any) (int, error) {
	switch x := v.(type) {
	case float64:
		return int(x), nil
	case bool:
		if x {
			return 1, nil
		}
		return 0, nil
	case string:
		if n, ok := pyfmt.Int(x); ok {
			return n, nil
		}
		return 0, fmt.Errorf("invalid literal for int() with base 10: %s", pyfmt.Repr(x))
	}
	return 0, fmt.Errorf("int() argument must be a string or a real number")
}

// round1 is Python's round(x, 1) (correctly rounded, like FormatFloat).
func round1(x float64) float64 {
	f, _ := strconv.ParseFloat(strconv.FormatFloat(x, 'f', 1, 64), 64)
	return f
}

// Fetch is WeatherService.fetch: the current temperature and WMO code; on
// failure the last good reading (possibly nil).
func (s *WeatherService) Fetch(lat, lon any, units, city string) *WeatherData {
	unit := "fahrenheit"
	if units == "celsius" {
		unit = "celsius"
	}
	q := urlencode("latitude", pyStr(lat), "longitude", pyStr(lon),
		"current", "temperature_2m,weathercode", "temperature_unit", unit,
		"timezone", "auto", "forecast_days", "1")
	body, err := s.get(s.OpenMeteoURL + "?" + q)
	res, err := func() (*WeatherData, error) {
		if err != nil {
			return nil, err
		}
		var data any
		if err := json.Unmarshal(body, &data); err != nil {
			return nil, err
		}
		obj, ok := data.(map[string]any)
		if !ok {
			return nil, fmt.Errorf("'%T' object has no attribute 'get'", data)
		}
		current := map[string]any{}
		if c, ok := obj["current"]; ok {
			m, ok := c.(map[string]any)
			if !ok {
				return nil, fmt.Errorf("current is not an object")
			}
			current = m
		}
		var tv, cv any = 0.0, 0.0
		if v, ok := current["temperature_2m"]; ok {
			tv = v
		}
		if v, ok := current["weathercode"]; ok {
			cv = v
		}
		t, err := pyFloat(tv)
		if err != nil {
			return nil, err
		}
		code, err := pyInt(cv)
		if err != nil {
			return nil, err
		}
		label := "°F"
		if units == "celsius" {
			label = "°C"
		}
		cond, ok := wmoLabel[code]
		if !ok {
			cond = "Unknown"
		}
		icon, ok := wmoIcon[code]
		if !ok {
			icon = 1
		}
		return &WeatherData{Temp: round1(t), UnitLabel: label, Condition: cond, IconID: icon, City: city}, nil
	}()
	s.mu.Lock()
	defer s.mu.Unlock()
	if err != nil {
		s.Log.Warn(fmt.Sprintf("Weather fetch failed: %v", err))
		return s.cache
	}
	s.cache = res
	s.cacheTS = s.Now()
	return res
}

// Get is WeatherService.get: the cached reading while fresh, else Fetch.
func (s *WeatherService) Get(lat, lon any, units, city string) *WeatherData {
	s.mu.Lock()
	if s.cache != nil && !s.cacheTS.IsZero() && s.Now().Sub(s.cacheTS) < WeatherTTL {
		c := s.cache
		s.mu.Unlock()
		return c
	}
	s.mu.Unlock()
	return s.Fetch(lat, lon, units, city)
}

// Invalidate is WeatherService.invalidate: the next Get fetches.
func (s *WeatherService) Invalidate() {
	s.mu.Lock()
	s.cacheTS = time.Time{}
	s.mu.Unlock()
}
