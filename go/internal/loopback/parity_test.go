package loopback

import (
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"syscall"
	"testing"
	"time"
)

// TestParityWithPython replays testdata/parity.json (from
// testdata/gen_parity.py) against this package. The fake world below mirrors
// the World / FakePopen / Backend classes of the generator line for line.

var quiet = slog.New(slog.NewTextHandler(io.Discard, nil))

type parity struct {
	MakeSpecs []struct {
		Sonar, Aux           bool
		Game, Chat, Dev, Exe string
		Specs                []Spec
		Argv                 [][]string
	} `json:"make_specs"`
	Decode []struct {
		RIn []int  `json:"in"`
		Out string `json:"out"`
	} `json:"decode"`
	CaptureName []struct {
		Argv []string
		Name *string
	} `json:"capture_name"`
	Socket []struct {
		UID       int
		Environ   [][2]string
		Exists    []string
		Socket    *string
		Env       *[][2]string
		Signature string
	} `json:"socket"`
	Orphans []struct {
		World   worldJSON
		Exe     string
		Capture string
		Exclude []int
		Found   [][]any
	} `json:"orphans"`
	Terminate []struct {
		World  worldJSON
		Node   string
		Events json.RawMessage
		Errno  *int
	} `json:"terminate"`
	Manager []struct {
		World        worldJSON
		Exe          string
		Ops          [][]json.RawMessage
		Results      json.RawMessage
		Events       json.RawMessage
		FinalSpecs   []Spec   `json:"final_specs"`
		FinalHandles []string `json:"final_handles"`
	} `json:"manager"`
	Which []struct {
		Cmd    string
		Path   *string
		Result *string
	} `json:"which"`
	Realpath []struct{ In, Out string } `json:"realpath"`
	Tree     [][]any                    `json:"tree"`
	EQMode   []struct {
		Content json.RawMessage
		Safe    string
		Result  any
	} `json:"eq_mode"`
	Plans []struct {
		DS         struct{ Game, Chat, Label string } `json:"ds"`
		Sonar, Aux bool
		Setup      [][]json.RawMessage
		GameMedia  [][]json.RawMessage `json:"game_media"`
		Single     map[string][][]json.RawMessage
	} `json:"plans"`
	Ops []opCase `json:"ops"`
}

type procJSON struct {
	Cmdline  *[]int `json:"cmdline"`
	Exe      *string
	UID      *int `json:"uid"`
	Behavior string
}

type worldJSON struct {
	Entries   []string
	Procs     map[string]procJSON
	UID       *int `json:"uid"`
	PID       *int `json:"pid"`
	Environ   [][2]string
	Exists    []string
	ListError bool   `json:"list_error"`
	ChildExe  string `json:"child_exe"`
}

// ── fake world ───────────────────────────────────────────────────────────────

type fproc struct {
	cmdline   []byte
	hasCmd    bool
	exe       *string
	uid       *int
	behavior  string
	dead      bool
	rc        int
	termed    bool
	countdown *int
}

type fakeWorld struct {
	entries      []string
	procs        map[string]*fproc
	uid, pid     int
	environ      [][2]string
	exists       map[string]bool
	listError    bool
	childExe     string
	now          time.Duration
	events       []any
	nextPid      int
	nextBehavior []string
	spawnFail    int
	exe          string
}

func newWorld(w worldJSON, exe string) *fakeWorld {
	f := &fakeWorld{entries: append([]string(nil), w.Entries...), procs: map[string]*fproc{},
		uid: 1000, pid: 1, environ: w.Environ, exists: map[string]bool{}, listError: w.ListError,
		childExe: w.ChildExe, now: 1000 * time.Second, nextPid: 4000, exe: exe, events: []any{}}
	if f.childExe == "" {
		f.childExe = "/usr/bin/pw-loopback"
	}
	if w.UID != nil {
		f.uid = *w.UID
	}
	if w.PID != nil {
		f.pid = *w.PID
	}
	for _, e := range w.Exists {
		f.exists[e] = true
	}
	for k, p := range w.Procs {
		f.procs[k] = fromJSON(p)
	}
	return f
}

func fromJSON(p procJSON) *fproc {
	fp := &fproc{exe: p.Exe, uid: p.UID, behavior: p.Behavior}
	if fp.behavior == "" {
		fp.behavior = "term"
	}
	if p.Cmdline != nil {
		fp.hasCmd = true
		for _, b := range *p.Cmdline {
			fp.cmdline = append(fp.cmdline, byte(b))
		}
	}
	return fp
}

func (w *fakeWorld) deps() Deps {
	return Deps{Env: w, Proc: w, Clock: w, Spawn: w.spawn, Signal: w.kill,
		Exe: func() string { return w.exe }}
}

// Env
func (w *fakeWorld) LookupEnv(k string) (string, bool) {
	v, ok := "", false
	for _, kv := range w.environ {
		if kv[0] == k {
			v, ok = kv[1], true
		}
	}
	return v, ok
}
func (w *fakeWorld) Environ() []string {
	var out []string
	for _, kv := range w.environ {
		out = append(out, kv[0]+"="+kv[1])
	}
	return out
}
func (w *fakeWorld) Getuid() int                       { return w.uid }
func (w *fakeWorld) Getpid() int                       { return w.pid }
func (w *fakeWorld) Exists(p string) bool              { return w.exists[p] }
func (w *fakeWorld) Realpath(p string) (string, error) { return Realpath(p) }

// ProcFS
func (w *fakeWorld) List() ([]string, error) {
	if w.listError {
		return nil, syscall.EACCES
	}
	var out []string
	for _, e := range w.entries {
		if p, ok := w.procs[e]; ok && p.dead {
			continue
		}
		out = append(out, e)
	}
	return out, nil
}
func (w *fakeWorld) live(pid string) (*fproc, error) {
	p, ok := w.procs[pid]
	if !ok || p.dead {
		return nil, syscall.ENOENT
	}
	return p, nil
}
func (w *fakeWorld) Cmdline(pid string) ([]byte, error) {
	p, err := w.live(pid)
	if err != nil {
		return nil, err
	}
	if !p.hasCmd {
		return nil, syscall.EACCES
	}
	return p.cmdline, nil
}
func (w *fakeWorld) ExeLink(pid string) (string, error) {
	p, err := w.live(pid)
	if err != nil {
		return "", err
	}
	if p.exe == nil {
		return "", syscall.EACCES
	}
	return *p.exe, nil
}
func (w *fakeWorld) OwnerUID(pid string) (int, error) {
	p, err := w.live(pid)
	if err != nil {
		return 0, err
	}
	if p.uid == nil {
		return 0, syscall.EACCES
	}
	return *p.uid, nil
}

// Clock
func (w *fakeWorld) Now() time.Duration { return w.now }
func (w *fakeWorld) Sleep(d time.Duration) {
	w.events = append(w.events, []any{"sleep", int64(d)})
	w.now += d
}

// Signals
func (w *fakeWorld) kill(pid int, sig syscall.Signal) error {
	w.events = append(w.events, []any{"kill", pid, int(sig)})
	return w.signal(pid, sig)
}

func (w *fakeWorld) die(pid, rc int) {
	if p, ok := w.procs[itoa(pid)]; ok {
		p.dead, p.rc = true, rc
	}
}

func (w *fakeWorld) signal(pid int, sig syscall.Signal) error {
	p, ok := w.procs[itoa(pid)]
	if !ok || p.dead {
		return syscall.ESRCH
	}
	b := p.behavior
	switch b {
	case "eperm":
		return syscall.EPERM
	case "esrch":
		w.die(pid, -int(sig))
		return syscall.ESRCH
	}
	switch sig {
	case 0:
		if b == "probe_eperm" && p.termed {
			return syscall.EPERM
		}
		if b == "probe_eio" && p.termed {
			return syscall.EIO
		}
		if p.countdown != nil {
			if *p.countdown <= 0 {
				w.die(pid, -15)
				return syscall.ESRCH
			}
			*p.countdown--
		}
	case syscall.SIGTERM:
		p.termed = true
		switch {
		case b == "term":
			w.die(pid, -15)
		case strings.HasPrefix(b, "slow:"):
			var n int
			fmt.Sscanf(b[5:], "%d", &n)
			p.countdown = &n
		case b == "replace":
			p.cmdline = []byte("/usr/bin/bash\x00")
		}
	case syscall.SIGKILL:
		switch b {
		case "immortal":
		case "eio_kill":
			return syscall.EIO
		default:
			w.die(pid, -9)
		}
	}
	return nil
}

// Spawn
func (w *fakeWorld) spawn(argv, env []string) (Process, error) {
	var envJ any
	if env != nil {
		pairs := [][]string{}
		for _, kv := range env {
			k, v, _ := strings.Cut(kv, "=")
			pairs = append(pairs, []string{k, v})
		}
		envJ = pairs
	}
	w.events = append(w.events, []any{"spawn", append([]string(nil), argv...), envJ})
	if w.spawnFail > 0 {
		w.spawnFail--
		return nil, syscall.ENOENT
	}
	pid := w.nextPid
	w.nextPid++
	b := "term"
	if len(w.nextBehavior) > 0 {
		b, w.nextBehavior = w.nextBehavior[0], w.nextBehavior[1:]
	}
	exe := w.childExe
	uid := w.uid
	w.procs[itoa(pid)] = &fproc{cmdline: []byte(strings.Join(argv, "\x00") + "\x00"), hasCmd: true,
		exe: &exe, uid: &uid, behavior: b}
	w.entries = append(w.entries, itoa(pid))
	return &fakeProcess{w: w, pid: pid}, nil
}

type fakeProcess struct {
	w      *fakeWorld
	pid    int
	rc     int
	exited bool
}

func (p *fakeProcess) Pid() int { return p.pid }
func (p *fakeProcess) Poll() bool {
	if !p.exited {
		if fp := p.w.procs[itoa(p.pid)]; fp.dead {
			p.exited, p.rc = true, fp.rc
		}
	}
	return p.exited
}
func (p *fakeProcess) ReturnCode() (int, bool) { return p.rc, p.Poll() }
func (p *fakeProcess) sig(name string, s syscall.Signal) error {
	p.w.events = append(p.w.events, []any{name, p.pid})
	if p.Poll() {
		return nil
	}
	if err := p.w.signal(p.pid, s); err != nil && !errors.Is(err, syscall.ESRCH) {
		return err
	}
	return nil
}
func (p *fakeProcess) Terminate() error { return p.sig("terminate", syscall.SIGTERM) }
func (p *fakeProcess) Kill() error      { return p.sig("pkill", syscall.SIGKILL) }
func (p *fakeProcess) Wait(timeout time.Duration) bool {
	p.w.events = append(p.w.events, []any{"wait", p.pid, int64(timeout)})
	return p.Poll()
}

// ── helpers ─────────────────────────────────────────────────────────────────

func load(t *testing.T) *parity {
	t.Helper()
	raw, err := os.ReadFile("testdata/parity.json")
	if err != nil {
		t.Skip("testdata/parity.json missing")
	}
	var p parity
	if err := json.Unmarshal(raw, &p); err != nil {
		t.Fatal(err)
	}
	return &p
}

// norm round-trips v through JSON so Go values compare with decoded Python.
func norm(t *testing.T, v any) any {
	t.Helper()
	b, err := json.Marshal(v)
	if err != nil {
		t.Fatal(err)
	}
	var out any
	if err := json.Unmarshal(b, &out); err != nil {
		t.Fatal(err)
	}
	return out
}

func same(t *testing.T, got any, want any) bool {
	t.Helper()
	w := want
	if raw, ok := want.(json.RawMessage); ok {
		if err := json.Unmarshal(raw, &w); err != nil {
			t.Fatal(err)
		}
	} else {
		w = norm(t, want)
	}
	return reflect.DeepEqual(norm(t, got), w)
}

func errnoOf(err error) int {
	var e syscall.Errno
	if errors.As(err, &e) {
		return int(e)
	}
	return -1
}

// ── tests ───────────────────────────────────────────────────────────────────

func TestParitySpecsArgv(t *testing.T) {
	p := load(t)
	for i, c := range p.MakeSpecs {
		specs := MakeSpecs(c.Sonar, c.Game, c.Chat, c.Dev, c.Aux)
		if !same(t, specs, c.Specs) {
			t.Fatalf("make_specs %d: go %+v py %+v", i, specs, c.Specs)
		}
		for j, s := range specs {
			if got := BuildArgv(c.Exe, s); !reflect.DeepEqual(got, c.Argv[j]) {
				t.Fatalf("argv %d/%d:\n go %q\n py %q", i, j, got, c.Argv[j])
			}
		}
	}
	t.Logf("%d make_specs cases", len(p.MakeSpecs))
}

func TestParityDecodeAndCaptureName(t *testing.T) {
	p := load(t)
	for i, c := range p.Decode {
		b := make([]byte, len(c.RIn))
		for j, v := range c.RIn {
			b[j] = byte(v)
		}
		if got := decodeReplace(b); got != c.Out {
			t.Errorf("decode %d %x: go %q py %q", i, b, got, c.Out)
		}
	}
	for i, c := range p.CaptureName {
		name, ok := CaptureNodeName(c.Argv)
		if ok != (c.Name != nil) || (ok && name != *c.Name) {
			t.Errorf("capture name %d %q: go %q,%v", i, c.Argv, name, ok)
		}
	}
}

func TestParitySocket(t *testing.T) {
	p := load(t)
	for i, c := range p.Socket {
		w := newWorld(worldJSON{Environ: c.Environ, Exists: c.Exists, UID: &c.UID}, "")
		sock, ok := ResolvePipeWireSocket(w)
		if ok != (c.Socket != nil) || (ok && sock != *c.Socket) {
			t.Errorf("socket %d: go %q,%v py %v", i, sock, ok, c.Socket)
		}
		if sig := CurrentSocketSignature(w); sig != c.Signature {
			t.Errorf("signature %d: go %q py %q", i, sig, c.Signature)
		}
		env := LoopbackEnv(w)
		if (env == nil) != (c.Env == nil) {
			t.Errorf("env %d nil-ness differs", i)
			continue
		}
		if env != nil {
			var pairs [][2]string
			for _, kv := range env {
				k, v, _ := strings.Cut(kv, "=")
				pairs = append(pairs, [2]string{k, v})
			}
			if !reflect.DeepEqual(pairs, *c.Env) {
				t.Errorf("env %d:\n go %q\n py %q", i, pairs, *c.Env)
			}
		}
	}
}

func TestParityOrphans(t *testing.T) {
	p := load(t)
	for i, c := range p.Orphans {
		w := newWorld(c.World, c.Exe)
		ex := map[int]bool{}
		for _, e := range c.Exclude {
			ex[e] = true
		}
		found := FindOrphans(w.deps(), quiet, c.Capture, ex)
		got := [][]any{}
		for _, o := range found {
			got = append(got, []any{o.Pid, o.Name})
		}
		want := c.Found
		if want == nil {
			want = [][]any{}
		}
		if !same(t, got, want) {
			t.Errorf("orphans %d: go %v py %v", i, got, want)
		}
	}
	t.Logf("%d orphan scans", len(p.Orphans))
}

func TestParityTerminate(t *testing.T) {
	p := load(t)
	for i, c := range p.Terminate {
		w := newWorld(c.World, "/nonexistent/asm-parity/bin/pw-loopback")
		err := terminateOrphan(w.deps(), quiet, 77, c.Node)
		var gotErr *int
		if err != nil {
			e := errnoOf(err)
			gotErr = &e
		}
		if !same(t, w.events, c.Events) || !reflect.DeepEqual(gotErr, c.Errno) {
			t.Errorf("terminate %d (%s): go %v err %v\n py %s err %v", i,
				c.World.Procs["77"].Behavior, w.events, gotErr, c.Events, c.Errno)
		}
	}
}

func TestParityManager(t *testing.T) {
	p := load(t)
	for i, c := range p.Manager {
		w := newWorld(c.World, c.Exe)
		m := NewManagerWithDeps(w.deps(), quiet)
		var results []any
		for _, op := range c.Ops {
			var kind string
			_ = json.Unmarshal(op[0], &kind)
			arg := func(j int, v any) {
				if err := json.Unmarshal(op[j], v); err != nil {
					t.Fatal(err)
				}
			}
			res := func(err error) {
				if err != nil {
					results = append(results, fmt.Sprintf("error:%d", errnoOf(err)))
				} else {
					results = append(results, "ok")
				}
			}
			switch kind {
			case "start", "recreate":
				var s Spec
				arg(1, &s)
				if kind == "start" {
					res(m.Start(s))
				} else {
					res(m.Recreate(s))
				}
			case "stop":
				var ch string
				arg(1, &ch)
				m.Stop(ch)
				res(nil)
			case "stop_all":
				m.StopAll()
				res(nil)
			case "recreate_all":
				var ss []Spec
				arg(1, &ss)
				res(m.RecreateAll(ss))
			case "is_running":
				var ch string
				arg(1, &ch)
				results = append(results, m.IsRunning(ch))
			case "restart_dead":
				var skip *[]string
				arg(1, &skip)
				var sk map[string]bool
				if skip != nil {
					sk = map[string]bool{}
					for _, s := range *skip {
						sk[s] = true
					}
				}
				r := m.RestartDead(sk)
				if r == nil {
					r = []string{}
				}
				results = append(results, r)
			case "specs":
				results = append(results, m.Specs())
			case "die":
				var ch string
				arg(1, &ch)
				if pr, ok := m.handles.get(ch); ok {
					w.die(pr.Pid(), 3)
				}
				res(nil)
			case "add_orphan":
				var pid int
				var pj procJSON
				arg(1, &pid)
				arg(2, &pj)
				w.procs[itoa(pid)] = fromJSON(pj)
				found := false
				for _, e := range w.entries {
					found = found || e == itoa(pid)
				}
				if !found {
					w.entries = append(w.entries, itoa(pid))
				}
				res(nil)
			case "behavior_next":
				var b string
				arg(1, &b)
				w.nextBehavior = append(w.nextBehavior, b)
				res(nil)
			case "spawn_fail_next":
				w.spawnFail++
				res(nil)
			default:
				t.Fatalf("unknown op %q", kind)
			}
		}
		if !same(t, results, c.Results) {
			t.Errorf("manager %d results:\n go %v\n py %s", i, norm(t, results), c.Results)
		}
		if !same(t, w.events, c.Events) {
			t.Errorf("manager %d events:\n go %v\n py %s", i, norm(t, w.events), c.Events)
		}
		final := m.Specs()
		if !same(t, final, append([]Spec{}, c.FinalSpecs...)) {
			t.Errorf("manager %d final specs differ", i)
		}
		h := m.handles.order()
		if h == nil {
			h = []string{}
		}
		if !same(t, h, append([]string{}, c.FinalHandles...)) {
			t.Errorf("manager %d handles go %v py %v", i, h, c.FinalHandles)
		}
	}
	t.Logf("%d manager scenarios", len(p.Manager))
}

func buildTree(t *testing.T, tree [][]any) string {
	root, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	for _, e := range tree {
		kind, rel := e[0].(string), e[1].(string)
		path := pyJoin(root, rel)
		switch kind {
		case "dir":
			os.MkdirAll(path, 0o755)
		case "file":
			os.MkdirAll(pyDirname(path), 0o755)
			os.WriteFile(path, []byte("#!/bin/sh\n"), 0o600)
			os.Chmod(path, os.FileMode(int(e[2].(float64))))
		case "link":
			os.MkdirAll(pyDirname(path), 0o755)
			if err := os.Symlink(strings.ReplaceAll(e[2].(string), "{R}", root), path); err != nil {
				t.Fatal(err)
			}
		}
	}
	return root
}

func TestParityWhichRealpath(t *testing.T) {
	p := load(t)
	root := buildTree(t, p.Tree)
	sub := func(s string) string { return strings.ReplaceAll(s, root, "{R}") }
	for i, c := range p.Which {
		var path *string
		if c.Path != nil {
			s := strings.ReplaceAll(*c.Path, "{R}", root)
			path = &s
		}
		got, ok := Which(strings.ReplaceAll(c.Cmd, "{R}", root), path)
		if ok != (c.Result != nil) || (ok && sub(got) != *c.Result) {
			t.Errorf("which %d (%s, %v): go %q,%v py %v", i, c.Cmd, c.Path, sub(got), ok, c.Result)
		}
	}
	for i, c := range p.Realpath {
		got, err := Realpath(strings.ReplaceAll(c.In, "{R}", root))
		if err != nil || sub(got) != c.Out {
			t.Errorf("realpath %d %s: go %q py %q", i, c.In, sub(got), c.Out)
		}
	}
}

func TestParityEQMode(t *testing.T) {
	p := load(t)
	for i, c := range p.EQMode {
		dir := t.TempDir()
		f := filepath.Join(dir, ".eq_mode")
		var content any
		_ = json.Unmarshal(c.Content, &content)
		switch v := content.(type) {
		case string: // "dir"
			os.Mkdir(f, 0o755)
		case []any:
			b := make([]byte, len(v))
			for j, x := range v {
				b[j] = byte(x.(float64))
			}
			os.WriteFile(f, b, 0o600)
		}
		safe := func() (bool, error) {
			if c.Safe == "raise" {
				return false, errors.New("boom")
			}
			return c.Safe == "on", nil
		}
		got, err := EQModeIsSonar(safe, f)
		var g any = got
		if errors.Is(err, ErrModeFileEncoding) {
			g = "decode_error"
		}
		if g != c.Result {
			t.Errorf("eq_mode %d (%s, safe=%s): go %v py %v", i, c.Content, c.Safe, g, c.Result)
		}
	}
}

func TestParityPlans(t *testing.T) {
	p := load(t)
	for i, c := range p.Plans {
		ds := DeviceState{c.DS.Game, c.DS.Chat, c.DS.Label}
		specs, hush, ok := PlanSetup(ds, c.Sonar, c.Aux)
		var want []any
		if ok {
			var chans []string
			for _, s := range specs {
				chans = append(chans, s.Channel)
			}
			want = []any{[]any{"hush", hush}, []any{"recreate_all", specs},
				[]any{"link", chans}, []any{"volume", chans}}
		}
		if !same(t, nonNil(want), c.Setup) {
			t.Errorf("setup %d: go %v py %s", i, norm(t, want), mustJSON(c.Setup))
		}
		gm, ok := PlanGameMedia(ds, c.Sonar, c.Aux)
		want = nil
		if ok {
			if c.Sonar {
				want = append(want, []any{"repair"})
			}
			var chans []string
			for _, s := range gm {
				want = append(want, []any{"recreate", s})
				chans = append(chans, s.Channel)
			}
			want = append(want, []any{"link", chans})
		}
		if !same(t, nonNil(want), c.GameMedia) {
			t.Errorf("game_media %d: go %v py %s", i, norm(t, want), mustJSON(c.GameMedia))
		}
		for ch, log := range c.Single {
			want = nil
			if SingleEligible(ch) {
				if s, ok := PlanSingle(ch, ds, c.Sonar, c.Aux); ok {
					want = []any{[]any{"recreate", s}, []any{"link", []string{ch}}}
				}
			}
			if !same(t, nonNil(want), log) {
				t.Errorf("single %d %s: go %v py %s", i, ch, norm(t, want), mustJSON(log))
			}
		}
	}
}

func nonNil(v []any) []any {
	if v == nil {
		return []any{}
	}
	return v
}

func mustJSON(v any) string { b, _ := json.Marshal(v); return string(b) }

// ── core_loopbacks ops ──────────────────────────────────────────────────────

type opCase struct {
	Kind      string
	Script    map[string][]any
	Specs     []Spec
	Attempts  int
	DelayNs   int64 `json:"delay_ns"`
	Names     []string
	TimeoutNs int64 `json:"timeout_ns"`
	Game      string
	Chat      string
	Current   *[2]float64
	Device    bool
	Locked    bool
	Calls     [][2]any
	CallsLog  json.RawMessage `json:"calls_log"`
	Result    any
}

var backendDefaults = map[string]any{
	"ensure_loopback_link": false, "pw_node_exists": false,
	"check_and_fix_stale_configs": []any{false, false}, "restart": nil,
	"apply_spatial_audio_change": false, "ensure_spatial_eq_links": nil,
	"spatial_channels": []any{}, "read_settings": false, "sync_stream_mix_conf": false,
	"restart_filter_chain": nil, "ensure_physical_output_links": nil,
	"ensure_micro_capture_link": nil, "ensure_stream_mix_links": nil,
	"apply_stream_mix": true, "regenerate_hesuvi_if_changed": false,
	"apply_output_balance": false,
}

type fakeBackend struct {
	script map[string][]any
	calls  []any
	now    time.Duration
}

var errRaise = errors.New("raise")

func (b *fakeBackend) call(name string, args ...any) (any, error) {
	b.calls = append(b.calls, append([]any{name}, args...))
	v := backendDefaults[name]
	if q := b.script[name]; len(q) > 0 {
		v, b.script[name] = q[0], q[1:]
	}
	if v == "raise" {
		return nil, errRaise
	}
	return v, nil
}
func (b *fakeBackend) boolCall(name string, args ...any) (bool, error) {
	v, err := b.call(name, args...)
	if err != nil {
		return false, err
	}
	return v.(bool), nil
}
func (b *fakeBackend) errCall(name string) error { _, err := b.call(name); return err }

func (b *fakeBackend) Now() time.Duration { return b.now }
func (b *fakeBackend) Sleep(d time.Duration) {
	b.calls = append(b.calls, []any{"sleep", int64(d)})
	b.now += d
}

func (b *fakeBackend) EnsureLoopbackLink(pb, t string) (bool, error) {
	return b.boolCall("ensure_loopback_link", pb, t)
}
func (b *fakeBackend) NodeExists(n string) (bool, error) { return b.boolCall("pw_node_exists", n) }
func (b *fakeBackend) Restart(names []string, timeout time.Duration, force bool) error {
	_, err := b.call("restart", names, int64(timeout), force)
	return err
}
func (b *fakeBackend) CheckAndFixStaleConfigs() (bool, bool, error) {
	v, err := b.call("check_and_fix_stale_configs")
	if err != nil {
		return false, false, err
	}
	a := v.([]any)
	return a[0].(bool), a[1].(bool), nil
}
func (b *fakeBackend) ApplySpatialAudioChange() (bool, error) {
	return b.boolCall("apply_spatial_audio_change")
}
func (b *fakeBackend) EnsureSpatialEQLinks(ch []string) error {
	var arg any
	if ch != nil {
		arg = ch
	}
	_, err := b.call("ensure_spatial_eq_links", arg)
	return err
}
func (b *fakeBackend) SpatialChannels() ([]string, error) {
	v, err := b.call("spatial_channels")
	if err != nil {
		return nil, err
	}
	out := []string{}
	for _, x := range v.([]any) {
		out = append(out, x.(string))
	}
	return out, nil
}
func (b *fakeBackend) StreamerModeEnabled() (bool, error) { return b.boolCall("read_settings") }
func (b *fakeBackend) SyncStreamMixConf(e bool) (bool, error) {
	return b.boolCall("sync_stream_mix_conf", e)
}
func (b *fakeBackend) RestartFilterChain() error { return b.errCall("restart_filter_chain") }
func (b *fakeBackend) EnsurePhysicalOutputLinks() error {
	return b.errCall("ensure_physical_output_links")
}
func (b *fakeBackend) EnsureMicroCaptureLink() error { return b.errCall("ensure_micro_capture_link") }
func (b *fakeBackend) EnsureStreamMixLinks() error   { return b.errCall("ensure_stream_mix_links") }
func (b *fakeBackend) ApplyStreamMix() (bool, error) { return b.boolCall("apply_stream_mix") }
func (b *fakeBackend) RegenerateHesuviIfChanged() (bool, error) {
	return b.boolCall("regenerate_hesuvi_if_changed")
}
func (b *fakeBackend) ApplyOutputBalance(sinks []string, cur *[2]float64) (bool, error) {
	var c any
	if cur != nil {
		c = []float64{cur[0], cur[1]}
	}
	return b.boolCall("apply_output_balance", sinks, c)
}

func TestParityOps(t *testing.T) {
	p := load(t)
	for i, c := range p.Ops {
		b := &fakeBackend{script: map[string][]any{}, calls: []any{}, now: 1000 * time.Second}
		for k, v := range c.Script {
			b.script[k] = v
		}
		o := NewOps(b, b, quiet)
		var result any
		boolOrErr := func(v bool, err error) any {
			if err != nil {
				return "error"
			}
			return v
		}
		switch c.Kind {
		case "link":
			o.LinkLoopbacks(c.Specs, c.Attempts, time.Duration(c.DelayNs))
		case "repair":
			o.RepairSonarConfigs()
		case "wait":
			result = boolOrErr(o.WaitForNodes(c.Names, time.Duration(c.TimeoutNs)))
		case "balance":
			result = o.ApplyOutputBalance(DeviceState{PhysicalOutGame: c.Game, PhysicalOutChat: c.Chat}, c.Current)
		case "spatial":
			if c.Locked {
				o.spatialMu.Lock()
			}
			o.ApplySpatialAudio(c.Device)
		case "streamer":
			if c.Locked {
				o.streamerMu.Lock()
			}
			o.ApplyStreamerMode()
		case "mixup":
			result = boolOrErr(o.LinkStreamMixWhenUp(time.Duration(c.TimeoutNs)))
		case "hesuvi":
			result = o.RegenerateHesuvi(c.Device)
		case "recreate":
			var ran []bool
			for _, call := range c.Calls {
				b.now = time.Duration(int64(call[0].(float64)))
				fail := call[1].(bool)
				ran = append(ran, o.RecreateLoopbacks(func() error {
					if fail {
						return errRaise
					}
					return nil
				}))
			}
			result = ran
		}
		if !same(t, b.calls, c.CallsLog) || !same(t, result, c.Result) {
			t.Errorf("ops %d (%s):\n go %v -> %v\n py %s -> %v", i, c.Kind,
				norm(t, b.calls), result, c.CallsLog, c.Result)
		}
	}
	t.Logf("%d core_loopbacks op cases", len(p.Ops))
}
