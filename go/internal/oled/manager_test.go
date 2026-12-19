package oled

import (
	"testing"
	"time"
)

func newTestManager(t *testing.T, cfg *Config, s mapSettings) (*Manager, *fakeHost, *time.Time) {
	t.Helper()
	host := &fakeHost{status: map[string]any{"headset_battery_charge": 50}, profile: "P"}
	now := time.Date(2026, 1, 2, 3, 4, 5, 0, time.Local)
	m, err := NewManager(host, s, &fakeSession{}, cfg, offlineWeather(t, now), nil)
	if err != nil {
		t.Fatal(err)
	}
	m.Now = func() time.Time { return now }
	m.Sleep = func(time.Duration) {}
	return m, host, &now
}

func settingsWith(kv ...any) mapSettings {
	s := mapSettings{"oled_brightness": 8, "oled_screen_timeout": 30, "oled_custom_display": true,
		"oled_off_when_away": true, "oled_time_24h": true, "oled_show_time": true,
		"oled_display_order": []any{"profile", "eq"}, "oled_font_time": 20, "oled_font_battery": 16}
	for i := 0; i+1 < len(kv); i += 2 {
		s[kv[i].(string)] = kv[i+1]
	}
	return s
}

func TestTickCustomDisplayOff(t *testing.T) {
	// Keepalive (Nova Pro): return-to-UI every tick, brightness every tick
	// with timeout 0.
	m, host, _ := newTestManager(t, nil, settingsWith("oled_custom_display", false, "oled_screen_timeout", 0))
	for i := 0; i < 2; i++ {
		m.Tick()
	}
	if len(host.sent) != 4 || host.sent[0][2].(string)[:4] != "0695" || host.sent[1][2].(string)[:4] != "0685" {
		t.Fatalf("keepalive ticks sent %v", host.sent)
	}
	// No keepalive (Elite): once handed back, nothing more.
	cfg := DefaultConfig()
	cfg.Keepalive = false
	m, host, _ = newTestManager(t, &cfg, settingsWith("oled_custom_display", false, "oled_screen_timeout", 0))
	m.Tick()
	m.Tick()
	if len(host.sent) != 2 { // return-to-UI + the first brightness
		t.Fatalf("no-keepalive ticks sent %d reports", len(host.sent))
	}
}

func TestTickTimeoutGoesDark(t *testing.T) {
	m, host, now := newTestManager(t, nil, settingsWith("oled_custom_display", false))
	m.lastUpdate = *now
	*now = now.Add(31 * time.Second)
	m.Tick()
	if !m.screenOff || len(host.sent) != 1 || host.sent[0][2].(string)[:6] != "068500" {
		t.Fatalf("timeout: off=%v sent %v", m.screenOff, host.sent)
	}
	host.sent = nil
	m.Tick()
	if len(host.sent) != 0 {
		t.Fatal("dark panel kept being written")
	}
}

func TestTickCustomDisplayDraws(t *testing.T) {
	m, host, _ := newTestManager(t, nil, settingsWith())
	if err := m.Tick(); err != nil {
		t.Fatal(err)
	}
	// Two 64-column strips, then the brightness.
	if len(host.sent) != 3 || host.sent[2][0] != reportTypeOutput {
		t.Fatalf("sent %d reports", len(host.sent))
	}
	if m.CurrentFrame() == nil {
		t.Fatal("no frame")
	}
}

func TestStartStop(t *testing.T) {
	cfg := DefaultConfig()
	cfg.ReloadOnExit = true
	m, host, _ := newTestManager(t, &cfg, settingsWith())
	m.Now = time.Now
	m.Start()
	done := make(chan struct{})
	go func() { m.Stop(); close(done) }()
	select {
	case <-done:
	case <-time.After(3 * time.Second):
		t.Fatal("Stop did not return")
	}
	host.mu.Lock()
	defer host.mu.Unlock()
	last := host.sent[len(host.sent)-1][2].(string)
	if len(host.sent) < 4 || last[:4] != "0695" {
		t.Fatalf("start/stop sent %v…", len(host.sent))
	}
}
