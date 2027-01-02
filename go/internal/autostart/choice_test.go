package autostart

import (
	"io"
	"log/slog"
	"slices"
	"testing"
)

func TestChoiceIsRemembered(t *testing.T) {
	sc := &fakeSC{enabled: map[string]bool{"arctis-manager": true, "arctis-gui": true}}
	e := &Env{Home: t.TempDir(), SC: sc, Log: slog.New(slog.NewTextHandler(io.Discard, nil)),
		Which: func(string) string { return "" }, Lookup: func(string) (string, bool) { return "", false },
		DetectInit: func() string { return "systemd" }, SystemdUserAvailable: func() bool { return true },
		DinitEnabled: func(string) bool { return false }}
	if e.Declined() {
		t.Fatal("declined before any choice")
	}
	e.Choose(false)
	if !e.Declined() {
		t.Error("switching off was not remembered")
	}
	for _, unit := range []string{"arctis-manager", "arctis-gui"} {
		if !slices.ContainsFunc(sc.calls, func(c []string) bool { return c[0] == "disable" && c[1] == unit }) {
			t.Errorf("%s was not disabled: %v", unit, sc.calls)
		}
	}
	e.Choose(true)
	if e.Declined() {
		t.Error("switching on did not clear the choice")
	}
}
