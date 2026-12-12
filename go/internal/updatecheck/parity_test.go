package updatecheck

import (
	"encoding/json"
	"fmt"
	"io"
	"log/slog"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
	"time"
)

type pyCheck struct {
	Github     string          `json:"github"`
	Cache      json.RawMessage `json:"cache"`
	Current    string          `json:"current"`
	Force      bool            `json:"force"`
	Result     []string        `json:"result"`
	URLs       [][]any         `json:"urls"`
	CacheAfter *string         `json:"cache_after"`
}

type pyMethod struct {
	Pkg           *string `json:"pkg"`
	Cmd           *string `json:"cmd"`
	RepoSetup     *string `json:"repo_setup"`
	UpgradeSource bool    `json:"upgrade_source"`
	RepoVersion   *string `json:"repo_version"`
	Calls         [][]any `json:"calls"`
}

type pySystem struct {
	System    string                     `json:"system"`
	Responses map[string]json.RawMessage `json:"responses"`
	Which     []string                   `json:"which"`
	Methods   []string                   `json:"methods"`
	PerMethod map[string]pyMethod        `json:"per_method"`
	Terminal  []string                   `json:"terminal"`
	Checks    []pyCheck                  `json:"checks"`
}

type parity struct {
	Module string     `json:"module"`
	Cases  []pySystem `json:"cases"`
	GT     [][]any    `json:"gt"`
	Norm   [][]string `json:"norm"`
}

var githubBodies = map[string]map[string]any{}

func str(p *string) string {
	if p == nil {
		return ""
	}
	return *p
}

func TestParityWithPython(t *testing.T) {
	raw, err := os.ReadFile("testdata/parity.json")
	if err != nil {
		t.Fatal(err)
	}
	var p parity
	if err := json.Unmarshal(raw, &p); err != nil {
		t.Fatal(err)
	}
	for _, g := range p.GT {
		if got := VersionGT(g[0].(string), g[1].(string)); got != g[2].(bool) {
			t.Errorf("VersionGT(%q, %q) = %v", g[0], g[1], got)
		}
	}
	for _, n := range p.Norm {
		if got := NormalizePkgVersion(n[0]); got != n[1] {
			t.Errorf("NormalizePkgVersion(%q) = %q want %q", n[0], got, n[1])
		}
	}
	now := time.Date(2026, 5, 4, 12, 0, 0, 123456000, time.UTC)
	gh := ghFixtures()
	for _, sys := range p.Cases {
		var calls [][]any
		which := map[string]bool{}
		for _, w := range sys.Which {
			which[w] = true
		}
		var github map[string]string
		var urls [][]any
		c := &Checker{
			ModulePath: p.Module, Log: slog.New(slog.NewTextHandler(io.Discard, nil)),
			Which: func(n string) string {
				if which[n] {
					return "/usr/bin/" + n
				}
				return ""
			},
			PipUserInstall: func() bool { return false },
			Resolve:        func(s string) string { return s },
			Now:            func() time.Time { return now },
			Run: func(argv []string, timeout time.Duration) (Result, error) {
				calls = append(calls, []any{argv, timeout.Seconds()})
				r, ok := sys.Responses[strings.Join(argv, " ")]
				if !ok {
					return Result{}, ErrNotFound
				}
				var s string
				if json.Unmarshal(r, &s) == nil {
					if s == "timeout" {
						return Result{}, ErrTimeout
					}
					return Result{}, ErrNotFound
				}
				var pair []any
				json.Unmarshal(r, &pair)
				return Result{RC: int(pair[0].(float64)), Stdout: pair[1].(string)}, nil
			},
			Get: func(url string, headers map[string]string, timeout time.Duration) ([]byte, error) {
				h := map[string]any{}
				for k, v := range headers {
					h[k] = v
				}
				urls = append(urls, []any{url, h, timeout.Seconds()})
				b, ok := github[url]
				if !ok {
					return nil, fmt.Errorf("network down")
				}
				return []byte(b), nil
			},
		}
		var methods []string
		for _, m := range c.DetectAllInstallMethods() {
			methods = append(methods, string(m))
		}
		if strings.Join(methods, ",") != strings.Join(sys.Methods, ",") {
			t.Errorf("%s: methods %v want %v", sys.System, methods, sys.Methods)
		}
		for name, want := range sys.PerMethod {
			m := Method(name)
			calls = nil
			got := []string{c.InstalledPackageName(m), c.PackageManagerCommand(m), RepoSetupCommand(m)}
			us := c.UpgradeSourceAvailable(m, "")
			rv := c.RepoAvailableVersion(m, "")
			if got[0] != str(want.Pkg) || got[1] != str(want.Cmd) || got[2] != str(want.RepoSetup) ||
				us != want.UpgradeSource || rv != str(want.RepoVersion) {
				t.Errorf("%s/%s: got %q %v %q want %+v", sys.System, name, got, us, rv, want)
			}
			if !reflect.DeepEqual(norm(calls), norm(want.Calls)) {
				t.Errorf("%s/%s: calls %v\nwant %v", sys.System, name, calls, want.Calls)
			}
		}
		if got := BuildTerminalCmd(c.Which, "sudo pacman -Syu x && asm-setup"); !reflect.DeepEqual(got, sys.Terminal) {
			t.Errorf("%s: terminal %q want %q", sys.System, got, sys.Terminal)
		}
		for i, ck := range sys.Checks {
			dir := t.TempDir()
			c.CacheFile = filepath.Join(dir, "cache")
			var cache any
			json.Unmarshal(ck.Cache, &cache)
			switch v := cache.(type) {
			case string:
				os.WriteFile(c.CacheFile, []byte(v), 0o644)
			case map[string]any:
				os.WriteFile(c.CacheFile, pyDict(ck.Cache), 0o644)
			}
			github = gh[ck.Github]
			urls = nil
			o := c.Check(ck.Current, ck.Force)
			if got := []string{o.Version, o.URL, o.WheelURL}; !reflect.DeepEqual(got, ck.Result) {
				t.Errorf("%s check %d (%s/%s/%s/%v): %q want %q", sys.System, i, ck.Github, ck.Cache, ck.Current, ck.Force, got, ck.Result)
			}
			if !reflect.DeepEqual(norm(urls), norm(ck.URLs)) {
				t.Errorf("%s check %d: urls %v want %v", sys.System, i, urls, ck.URLs)
			}
			b, err := os.ReadFile(c.CacheFile)
			var after *string
			if err == nil {
				s := string(b)
				after = &s
			}
			if str(after) != str(ck.CacheAfter) || (after == nil) != (ck.CacheAfter == nil) {
				t.Errorf("%s check %d: cache %v want %v", sys.System, i, str(after), str(ck.CacheAfter))
			}
		}
	}
}

// pyDict re-serialises a cache fixture the way json.dumps wrote it.
func pyDict(raw json.RawMessage) []byte {
	var m map[string]string
	json.Unmarshal(raw, &m)
	var parts []string
	for _, k := range []string{"last_check", "latest_version", "release_url", "wheel_url"} {
		if v, ok := m[k]; ok {
			parts = append(parts, fmt.Sprintf("%q: %q", k, v))
		}
	}
	return []byte("{" + strings.Join(parts, ", ") + "}")
}

func norm(v any) string {
	b, _ := json.Marshal(v)
	if string(b) == "null" {
		return "[]"
	}
	var x any
	json.Unmarshal(b, &x)
	b, _ = json.Marshal(x)
	return string(b)
}

// ghFixtures mirrors GITHUB in gen_parity.py.
func ghFixtures() map[string]map[string]string {
	const latest = "https://api.github.com/repos/loteran/Arctis-Sound-Manager/releases/latest"
	const beta = "https://api.github.com/repos/loteran/Arctis-Sound-Manager/releases?per_page=5"
	rel := func(tag string, wheel, draft bool) map[string]any {
		assets := []any{}
		if wheel {
			assets = []any{map[string]any{"name": "other.tar.gz", "browser_download_url": "u0"},
				map[string]any{"name": "arctis_sound_manager-" + tag + "-py3-none-any.whl", "browser_download_url": "https://w/" + tag + ".whl"}}
		}
		return map[string]any{"tag_name": tag, "html_url": "https://github.com/x/releases/tag/" + tag, "draft": draft, "assets": assets}
	}
	j := func(v any) string { b, _ := json.Marshal(v); return string(b) }
	return map[string]map[string]string{
		"ok":   {latest: j(rel("v1.8.0", true, false)), beta: j([]any{rel("v1.9.0b", true, true), rel("v1.8.1b", true, false)})},
		"old":  {latest: j(rel("v1.0.0", false, false)), beta: j([]any{rel("v0.1", true, true)})},
		"down": {},
	}
}
