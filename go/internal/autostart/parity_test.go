package autostart

import (
	"encoding/json"
	"io"
	"log/slog"
	"os"
	"path/filepath"
	"reflect"
	"testing"
)

type pyCase struct {
	Env         map[string]string `json:"env"`
	Which       []string          `json:"which"`
	Init        string            `json:"init"`
	SystemdUser bool              `json:"systemd_user"`
	Pre         map[string]string `json:"pre"`
	Op          string            `json:"op"`
	Enabled     map[string]bool   `json:"enabled"`
	Calls       [][]string        `json:"calls"`
	Files       map[string]string `json:"files"`
	Result      *bool             `json:"result"`
	Backend     string            `json:"backend"`
}

type fakeSC struct {
	calls   [][]string
	enabled map[string]bool
}

func (f *fakeSC) Enable(s string, now bool) bool {
	f.calls = append(f.calls, []string{"enable", s})
	return true
}
func (f *fakeSC) Disable(s string) bool {
	f.calls = append(f.calls, []string{"disable", s})
	return true
}
func (f *fakeSC) IsEnabled(s string) bool {
	f.calls = append(f.calls, []string{"is_enabled", s})
	return f.enabled[s]
}
func (f *fakeSC) DaemonReload() bool {
	f.calls = append(f.calls, []string{"daemon_reload"})
	return true
}

func snapshot(t *testing.T, home string) map[string]string {
	out := map[string]string{}
	filepath.Walk(home, func(p string, info os.FileInfo, err error) error {
		if err == nil && !info.IsDir() {
			b, _ := os.ReadFile(p)
			rel, _ := filepath.Rel(home, p)
			out[rel] = string(b)
		}
		return nil
	})
	return out
}

func TestParityWithPython(t *testing.T) {
	raw, err := os.ReadFile("testdata/parity.json")
	if err != nil {
		t.Fatal(err)
	}
	var cases []pyCase
	if err := json.Unmarshal(raw, &cases); err != nil {
		t.Fatal(err)
	}
	for i, c := range cases {
		home := t.TempDir()
		for rel, content := range c.Pre {
			p := filepath.Join(home, rel)
			os.MkdirAll(filepath.Dir(p), 0o755)
			os.WriteFile(p, []byte(content), 0o644)
		}
		sc := &fakeSC{enabled: c.Enabled}
		which := map[string]bool{}
		for _, w := range c.Which {
			which[w] = true
		}
		e := &Env{Home: home, SC: sc, Log: slog.New(slog.NewTextHandler(io.Discard, nil)),
			Which: func(n string) string {
				if which[n] {
					return "/usr/bin/" + n
				}
				return ""
			},
			Lookup:               func(k string) (string, bool) { v, ok := c.Env[k]; return v, ok },
			DetectInit:           func() string { return c.Init },
			SystemdUserAvailable: func() bool { return c.SystemdUser },
			DinitEnabled:         func(s string) bool { return c.Enabled[s] },
		}
		var result *bool
		switch c.Op {
		case "enable":
			e.Set(true)
		case "disable":
			e.Set(false)
		default:
			r := e.Enabled()
			result = &r
		}
		files := snapshot(t, home)
		calls := sc.calls
		if calls == nil {
			calls = [][]string{}
		}
		if c.Calls == nil {
			c.Calls = [][]string{}
		}
		if !reflect.DeepEqual(calls, c.Calls) || !reflect.DeepEqual(files, c.Files) ||
			!reflect.DeepEqual(result, c.Result) || e.ActiveBackendName() != c.Backend {
			t.Fatalf("case %d %+v\n calls %v\n want  %v\n files %v\n want  %v\n result %v want %v backend %s want %s",
				i, c, calls, c.Calls, files, c.Files, result, c.Result, e.ActiveBackendName(), c.Backend)
		}
	}
}
