package sysdeps

import (
	"encoding/json"
	"io"
	"log/slog"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
	"time"
)

// Replays testdata/parity.json (written by gen_parity.py from the Python
// sources under the same fake systems).

type pyRule struct {
	Prefix []string `json:"prefix"`
	RC     int      `json:"rc"`
	Stdout string   `json:"stdout"`
	Exc    string   `json:"exc"`
}

type pySpec struct {
	OSRel   *string           `json:"osrel"`
	Which   []string          `json:"which"`
	Files   map[string]int    `json:"files"`
	Dirs    []string          `json:"dirs"`
	Runs    []pyRule          `json:"runs"`
	Env     map[string]string `json:"env"`
	UID     *int              `json:"uid"`
	Init    string            `json:"init"`
	Clips   bool              `json:"clips"`
	Imports []string          `json:"imports"`
	Udev    any               `json:"udev"`
	Libusb  *bool             `json:"libusb"`
}

type pyEvent struct {
	Argv    []string `json:"argv"`
	Timeout float64  `json:"timeout"`
}

type fakeSys struct {
	S      *System
	Root   string
	Events []pyEvent
}

func quietLog() *slog.Logger { return slog.New(slog.NewTextHandler(io.Discard, nil)) }

func matchRule(n []string, p []string) bool {
	if len(n) < len(p) {
		return false
	}
	if len(p) == 0 {
		return true
	}
	for i := 0; i < len(p)-1; i++ {
		if n[i] != p[i] {
			return false
		}
	}
	return strings.HasPrefix(n[len(p)-1], p[len(p)-1])
}

func newFake(t *testing.T, spec pySpec) *fakeSys {
	root := t.TempDir()
	if err := os.MkdirAll(filepath.Join(root, "home"), 0o755); err != nil {
		t.Fatal(err)
	}
	for rel, size := range spec.Files {
		p := filepath.Join(root, rel)
		_ = os.MkdirAll(filepath.Dir(p), 0o755)
		if err := os.WriteFile(p, []byte(strings.Repeat("x", size)), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	for _, d := range spec.Dirs {
		_ = os.MkdirAll(filepath.Join(root, d), 0o755)
	}
	if spec.OSRel != nil {
		_ = os.WriteFile(filepath.Join(root, "os-release"), []byte(*spec.OSRel), 0o644)
	}
	f := &fakeSys{Root: root}
	which := map[string]bool{}
	for _, w := range spec.Which {
		which[w] = true
	}
	env := map[string]string{}
	for k, v := range spec.Env {
		env[k] = strings.ReplaceAll(v, "<ROOT>", root)
	}
	imports := map[string]bool{}
	for _, m := range spec.Imports {
		imports[m] = true
	}
	uid := 987654
	if spec.UID != nil {
		uid = *spec.UID
	}
	init := spec.Init
	if init == "" {
		init = "systemd"
	}
	norm := func(s string) string { return strings.ReplaceAll(s, root, "<ROOT>") }
	f.S = &System{
		Run: func(argv []string, timeout time.Duration) (RunResult, error) {
			n := make([]string, len(argv))
			for i, a := range argv {
				n[i] = norm(a)
			}
			f.Events = append(f.Events, pyEvent{Argv: n, Timeout: timeout.Seconds()})
			for _, r := range spec.Runs {
				if matchRule(n, r.Prefix) {
					switch r.Exc {
					case "notfound", "oserror":
						return RunResult{}, ErrNotFound
					case "timeout":
						return RunResult{}, ErrTimeout
					}
					return RunResult{Code: r.RC, Stdout: r.Stdout}, nil
				}
			}
			return RunResult{}, ErrNotFound
		},
		Which: func(n string) string {
			if which[n] {
				return "/usr/bin/" + n
			}
			return ""
		},
		LookupEnv:    func(k string) (string, bool) { v, ok := env[k]; return v, ok },
		Getuid:       func() int { return uid },
		Home:         filepath.Join(root, "home"),
		OSRelease:    filepath.Join(root, "os-release"),
		LadspaDirs:   []string{root + "/lad/usr/lib64/ladspa", root + "/lad/usr/lib/ladspa", root + "/lad/usr/lib/x86_64-linux-gnu/ladspa"},
		DockerEnv:    filepath.Join(root, "dockerenv"),
		DetectInit:   func() string { return init },
		ClipsEnabled: func() bool { return spec.Clips },
		UdevRulesValid: func() bool {
			if spec.Udev == "raise" {
				panic("udev boom")
			}
			if b, ok := spec.Udev.(bool); ok {
				return b
			}
			return true
		},
		CanImport:      func(m string) bool { return imports[m] },
		LibusbLoadable: func() bool { return spec.Libusb == nil || *spec.Libusb },
		Python:         "python3",
		Machine:        "x86_64",
		Download:       func(string) ([]byte, error) { panic("no network in tests") },
		Log:            quietLog(),
	}
	return f
}

func (f *fakeSys) norm(s string) string { return strings.ReplaceAll(s, f.Root, "<ROOT>") }

// jsonEq compares two values through their JSON form.
func jsonEq(t *testing.T, what string, got, want any) {
	t.Helper()
	g, _ := json.Marshal(got)
	w, _ := json.Marshal(want)
	var gv, wv any
	_ = json.Unmarshal(g, &gv)
	_ = json.Unmarshal(w, &wv)
	if !reflect.DeepEqual(gv, wv) {
		t.Errorf("%s:\n got  %s\n want %s", what, g, w)
	}
}

type parityFile struct {
	Distro []struct {
		OSRel  *string `json:"osrel"`
		Distro string  `json:"distro"`
		PkgMgr *string `json:"pkgmgr"`
	} `json:"distro"`
	Commands []struct {
		Spec   pySpec           `json:"spec"`
		Checks []map[string]any `json:"checks"`
		Clips  []map[string]any `json:"clips"`
		Events []pyEvent        `json:"events"`
	} `json:"commands"`
	Systems []struct {
		Name            string             `json:"name"`
		Spec            pySpec             `json:"spec"`
		Results         []map[string]any   `json:"results"`
		Results2        []map[string]any   `json:"results2"`
		Failing         []string           `json:"failing"`
		FailingOptional []string           `json:"failing_optional"`
		FailingBlocking []string           `json:"failing_blocking"`
		Finds           map[string]*string `json:"finds"`
		BestDeepfilter  *string            `json:"best_deepfilter"`
		Helpers         map[string]any     `json:"helpers"`
		Events          []pyEvent          `json:"events"`
	} `json:"systems"`
	Flows []struct {
		Action   string   `json:"action"`
		Spec     pySpec   `json:"spec"`
		Fails    []string `json:"fails"`
		Outcomes [][2]any `json:"outcomes"`
		HostID   *string  `json:"host_id"`
		Events   [][]any  `json:"events"`
	} `json:"flows"`
	Batch []struct {
		In  [][]string `json:"in"`
		Out [][]string `json:"out"`
	} `json:"batch"`
	UserRun []struct {
		In  []string `json:"in"`
		Out bool     `json:"out"`
	} `json:"user_run"`
	Immutable []struct {
		Immutable bool    `json:"immutable"`
		ID        *string `json:"id"`
		Out       *string `json:"out"`
	} `json:"immutable"`
	Marker []struct {
		Content *string `json:"content"`
		Version string  `json:"version"`
		Out     bool    `json:"out"`
	} `json:"marker"`
	Mirror []struct {
		In  string `json:"in"`
		Out bool   `json:"out"`
	} `json:"mirror"`
	Copy []struct {
		Argv        []string `json:"argv"`
		InContainer bool     `json:"in_container"`
		Host        bool     `json:"host"`
		Out         *string  `json:"out"`
	} `json:"copy"`
	ScriptLine map[string]string `json:"script_line"`
}

func loadParity(t *testing.T) *parityFile {
	raw, err := os.ReadFile("testdata/parity.json")
	if err != nil {
		t.Skip("testdata/parity.json missing; run gen_parity.py")
	}
	var p parityFile
	if err := json.Unmarshal(raw, &p); err != nil {
		t.Fatal(err)
	}
	return &p
}

func opt(s string) any {
	if s == "" {
		return nil
	}
	return s
}

func optArgv(a []string) any {
	if a == nil {
		return nil
	}
	return a
}

func meta(s *System, c *DepCheck) map[string]any {
	return map[string]any{
		"name": c.Name, "severity": string(c.Severity), "feature": c.Feature, "scope": string(c.Scope),
		"user_action": c.UserAction, "install": optArgv(s.InstallCommandFor(c)), "remove": optArgv(s.RemoveCommandFor(c)),
	}
}

func TestParityDistro(t *testing.T) {
	p := loadParity(t)
	for i, c := range p.Distro {
		f := newFake(t, pySpec{OSRel: c.OSRel})
		d := f.S.DetectDistro()
		if d != c.Distro {
			t.Errorf("distro %d: got %q want %q", i, d, c.Distro)
		}
		jsonEq(t, "pkgmgr", opt(PackageManagerFor(d)), c.PkgMgr)
	}
}

func TestParityCommands(t *testing.T) {
	p := loadParity(t)
	for i, c := range p.Commands {
		f := newFake(t, c.Spec)
		checks := f.S.BuildChecks()
		ev := append([]pyEvent{}, f.Events...)
		var got, gotClips []map[string]any
		for _, ch := range checks {
			got = append(got, meta(f.S, ch))
		}
		for _, ch := range f.S.ClipDepChecks() {
			gotClips = append(gotClips, meta(f.S, ch))
		}
		jsonEq(t, "checks "+string(rune('A'+i)), got, c.Checks)
		jsonEq(t, "clips", gotClips, c.Clips)
		jsonEq(t, "build events", ev, c.Events)
	}
}

func names(rs []CheckResult) []string {
	out := []string{}
	for _, r := range rs {
		out = append(out, r.Name())
	}
	return out
}

func resultsJSON(rs []CheckResult) []map[string]any {
	var out []map[string]any
	for _, r := range rs {
		out = append(out, map[string]any{"name": r.Name(), "ok": r.OK})
	}
	return out
}

func TestParitySystems(t *testing.T) {
	p := loadParity(t)
	for _, c := range p.Systems {
		t.Run(c.Name, func(t *testing.T) {
			f := newFake(t, c.Spec)
			f.S.ResetHostLadspaCache()
			r1 := f.S.RunAllChecks()
			r2 := f.S.RunAllChecks()
			jsonEq(t, "results", resultsJSON(r1), c.Results)
			jsonEq(t, "results2", resultsJSON(r2), c.Results2)
			jsonEq(t, "failing", names(Failing(r1, Degraded)), c.Failing)
			jsonEq(t, "failing optional", names(Failing(r1, Optional)), c.FailingOptional)
			jsonEq(t, "failing blocking", names(Failing(r1, Blocking)), c.FailingBlocking)
			finds := map[string]any{}
			for pat := range c.Finds {
				finds[pat] = opt(f.norm(f.S.FindLadspaPlugin(pat)))
			}
			jsonEq(t, "finds", finds, c.Finds)
			jsonEq(t, "best deepfilter", opt(f.norm(f.S.FindBestDeepFilter())), c.BestDeepfilter)
			he, ok := f.S.HostExec()
			var heV any = he
			if !ok {
				heV = nil
			}
			helpers := map[string]any{
				"in_container": f.S.RunningInContainer(), "host_exec": heV,
				"host_distro": opt(f.S.HostDistro()), "host_is_immutable": f.S.HostIsImmutable(),
				"container_env": f.S.ContainerEnv(),
			}
			jsonEq(t, "helpers", helpers, c.Helpers)
			jsonEq(t, "events", append([]pyEvent{}, f.Events...), c.Events)
		})
	}
}

var flowTemplates = map[string]string{
	"sysdeps_no_path_for":       "no_path_for[{names}]",
	"sysdeps_immutable_blocked": "immutable_blocked[{host}|{names}]",
}

func renderMsgs(ms []Msg) string {
	var parts []string
	for _, m := range ms {
		if m.Key == "" {
			parts = append(parts, m.Text)
			continue
		}
		s, ok := flowTemplates[m.Key]
		if !ok {
			s = m.Key
		}
		for k, v := range m.Args {
			s = strings.ReplaceAll(s, "{"+k+"}", v)
		}
		parts = append(parts, s)
	}
	return strings.Join(parts, " ")
}

func TestParityFlows(t *testing.T) {
	p := loadParity(t)
	for i, c := range p.Flows {
		spec := c.Spec
		spec.Clips = true
		f := newFake(t, spec)
		checks := append(f.S.BuildChecks(), f.S.ClipDepChecks()...)
		fails := map[string]bool{}
		for _, n := range c.Fails {
			fails[n] = true
		}
		var results []CheckResult
		for _, ch := range checks {
			results = append(results, CheckResult{Check: ch, OK: !fails[ch.Name]})
		}
		hostID := f.S.DialogHostDistro()
		jsonEq(t, "host id", opt(hostID), c.HostID)
		outcomes := append([][2]any(nil), c.Outcomes...)
		var events [][]any
		d := &Driver{
			S: f.S, HostDistroID: hostID,
			Status: func(m []Msg) { events = append(events, []any{"status", renderMsgs(m)}) },
			Busy:   func(b bool) { events = append(events, []any{"busy", b}) },
			Elevate: func(argv []string) (string, int) {
				events = append(events, []any{"elevate", argv})
				if len(outcomes) == 0 {
					return "", 0
				}
				o := outcomes[0]
				outcomes = outcomes[1:]
				return o[1].(string), int(o[0].(float64))
			},
			User:    func(cmds [][]string) { events = append(events, []any{"user", cmds}) },
			Refresh: func() { events = append(events, []any{"refresh"}) },
		}
		if c.Action == "all" {
			d.InstallAll(results)
		} else {
			name := strings.TrimPrefix(c.Action, "one:")
			for _, r := range results {
				if r.Name() == name {
					d.InstallOne(r)
				}
			}
		}
		if events == nil {
			events = [][]any{}
		}
		jsonEq(t, "flow "+c.Action+" #"+string(rune('0'+i%10)), events, c.Events)
	}
}

func TestParityHelpers(t *testing.T) {
	p := loadParity(t)
	for _, c := range p.Batch {
		in := c.In
		jsonEq(t, "batch", optList(BatchByPkgmgr(in)), c.Out)
	}
	for _, c := range p.UserRun {
		if got := IsUserRun(c.In); got != c.Out {
			t.Errorf("is_user_run %q: got %v", c.In, got)
		}
	}
	for _, c := range p.Immutable {
		id := ""
		if c.ID != nil {
			id = *c.ID
		}
		jsonEq(t, "immutable script", opt(ImmutableScriptFor(c.Immutable, id)), c.Out)
	}
	dir := t.TempDir()
	for _, c := range p.Marker {
		path := filepath.Join(dir, "marker")
		_ = os.Remove(path)
		if c.Content != nil {
			_ = os.WriteFile(path, []byte(*c.Content), 0o644)
		}
		if got := SkipMarkerMatches(path, c.Version); got != c.Out {
			t.Errorf("marker %v/%q: got %v", c.Content, c.Version, got)
		}
	}
	for _, c := range p.Mirror {
		if got := PacmanMirrorErrorRE.MatchString(c.In); got != c.Out {
			t.Errorf("mirror regex %q: got %v", c.In, got)
		}
	}
	for _, c := range p.Copy {
		jsonEq(t, "copy line", opt(CopyLine(c.Argv, c.Host, c.InContainer)), c.Out)
	}
	jsonEq(t, "immutable scripts", ImmutableHostScripts, p.ScriptLine)
}

func optList(b [][]string) [][]string {
	if b == nil {
		return [][]string{}
	}
	return b
}
