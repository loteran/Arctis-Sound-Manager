package core

import (
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"os"
	"path/filepath"
	"reflect"
	"sort"
	"strings"
	"testing"

	"github.com/loteran/arctis-sound-manager/go/internal/pw"
)

type parity struct {
	Mic    [][]any `json:"mic"`
	Jitter [][]any `json:"jitter"`
	Hush   []struct {
		Muted   map[string]bool `json:"muted"`
		Devs    []string        `json:"devs"`
		Outputs map[string]any  `json:"outputs"`
		Fail    []string        `json:"fail"`
		Calls   [][]string      `json:"calls"`
		State   *string         `json:"state"`
	} `json:"hush"`
}

func load(t *testing.T) parity {
	raw, err := os.ReadFile("testdata/parity.json")
	if err != nil {
		t.Fatal(err)
	}
	var p parity
	if err := json.Unmarshal(raw, &p); err != nil {
		t.Fatal(err)
	}
	return p
}

func TestMicAutoswitchParity(t *testing.T) {
	for _, c := range load(t).Mic {
		got := ResolveMicAutoswitchTarget(c[0].(string), c[1].(string), c[2].(string), c[3].(bool), c[4].(bool), c[5].(string))
		if got != c[6].(string) {
			t.Errorf("%v: got %q", c, got)
		}
	}
}

func TestJitterParity(t *testing.T) {
	for _, c := range load(t).Jitter {
		co := &Core{mediaMix: int(c[0].(float64)), chatMix: int(c[1].(float64))}
		if got := co.mixIsJitter(int(c[2].(float64)), int(c[3].(float64))); got != c[4].(bool) {
			t.Errorf("%v: got %v", c, got)
		}
	}
}

type fakePactl struct {
	muted map[string]bool
	fail  map[string]bool
	calls [][]string
}

func (f *fakePactl) LookPath(string) bool { return true }
func (f *fakePactl) Run(c pw.Cmd) (pw.Result, error) {
	a := c.Argv
	f.calls = append(f.calls, append([]string{}, a...))
	dev := ""
	if len(a) > 2 {
		dev = a[2]
	}
	switch a[1] {
	case "get-sink-mute":
		m, ok := f.muted[dev]
		if !ok {
			return pw.Result{Code: 1}, nil
		}
		if m {
			return pw.Result{Stdout: []byte("Mute: yes\n")}, nil
		}
		return pw.Result{Stdout: []byte("Mute: no\n")}, nil
	case "set-sink-mute":
		if f.fail[dev] {
			return pw.Result{}, errors.New("timeout")
		}
		if _, ok := f.muted[dev]; ok {
			f.muted[dev] = a[3] == "1"
		}
	}
	return pw.Result{}, nil
}

func TestHushParity(t *testing.T) {
	for i, sc := range load(t).Hush {
		f := &fakePactl{muted: map[string]bool{}, fail: map[string]bool{}}
		for k, v := range sc.Muted {
			f.muted[k] = v
		}
		for _, d := range sc.Fail {
			f.fail[d] = true
		}
		h := NewHush(f, slog.New(slog.NewTextHandler(io.Discard, nil)))
		h.StateFile = filepath.Join(t.TempDir(), "hush.json")
		h.LookPath = func(n string) (string, error) { return "/usr/bin/" + n, nil }
		h.AfterFunc = nil
		outs := sc.Outputs
		h.ChannelOutputs = func() map[string]any { return outs }
		h.WhileRebuilding(sc.Devs)
		norm := func(c [][]string) []string {
			var s []string
			for _, x := range c {
				s = append(s, strings.Join(x, " "))
			}
			sort.Strings(s)
			return s
		}
		if !reflect.DeepEqual(norm(f.calls), norm(sc.Calls)) {
			t.Errorf("case %d calls:\n go %v\n py %v", i, norm(f.calls), norm(sc.Calls))
		}
		raw, err := os.ReadFile(h.StateFile)
		var got *string
		if err == nil {
			s := string(raw)
			got = &s
		}
		if fmt.Sprint(deref(got)) != fmt.Sprint(deref(sc.State)) {
			t.Errorf("case %d state: go %v py %v", i, deref(got), deref(sc.State))
		}
	}
}

func deref(s *string) string {
	if s == nil {
		return "<none>"
	}
	return *s
}
