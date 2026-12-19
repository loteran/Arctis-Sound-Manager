package cli

// Replays testdata/parity.json, written by testdata/gen_parity.py running the
// real Python asm-cli on fakes, against this package on the same fakes.

import (
	"bytes"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"io/fs"
	"os"
	"path/filepath"
	"reflect"
	"regexp"
	"sort"
	"strings"
	"syscall"
	"testing"
	"time"

	"github.com/loteran/arctis-sound-manager/go/internal/pw"
)

type parityTree struct {
	Dirs     []string                   `json:"dirs"`
	Files    map[string]json.RawMessage `json:"files"`
	Symlinks map[string]string          `json:"symlinks"`
	Modes    map[string]int             `json:"modes"`
}

type parityFile struct {
	Sha  string  `json:"sha"`
	Mode int     `json:"mode"`
	Text *string `json:"text"`
}

type parityCall struct {
	Argv    []string `json:"argv"`
	Timeout *float64 `json:"timeout"`
	Script  *string  `json:"script"`
}

type paritySink struct {
	Index       int64   `json:"index"`
	Node        *string `json:"node"`
	Raws        []int64 `json:"raws"`
	Mute        bool    `json:"mute"`
	Name        string  `json:"name"`
	Description string  `json:"description"`
}

type parityPulse struct {
	Down    bool         `json:"down"`
	Sinks   []paritySink `json:"sinks"`
	Sources []paritySink `json:"sources"`
}

type parityCase struct {
	Name     string            `json:"name"`
	Argv     []string          `json:"argv"`
	Env      map[string]string `json:"env"`
	Stdout   string            `json:"stdout"`
	Stderr   *string           `json:"stderr"`
	Code     int               `json:"code"`
	Exc      *string           `json:"exc"`
	NS       map[string]any    `json:"ns"`
	Tree     *parityTree       `json:"tree"`
	TTY      bool              `json:"tty"`
	Euid     *int              `json:"euid"`
	Which    []string          `json:"which"`
	Table    map[string]any    `json:"table"`
	Rules    []string          `json:"rules_paths"`
	Calls    json.RawMessage   `json:"calls"`
	Init     string            `json:"init"`
	Body     string            `json:"body"`
	Status   *string           `json:"status"`
	Settings *string           `json:"settings"`
	Pulse    *parityPulse      `json:"pulse"`
	ResetErr *int              `json:"reset_errno"`
	Resets   []string          `json:"resets"`
	Sleeps   []float64         `json:"sleeps"`
	Dirs     []string          `json:"dirs"`
	FilesRaw map[string]any    `json:"files"`
}

type parityDiag struct {
	Name       string            `json:"name"`
	Tree       parityTree        `json:"tree"`
	Which      []string          `json:"which"`
	Table      map[string]any    `json:"table"`
	ModulePath string            `json:"module_path"`
	Env        map[string]string `json:"env"`
	Pulse      parityPulse       `json:"pulse"`
	Valid      bool              `json:"valid"`
	Euid       *int              `json:"euid"`
	Rules      []string          `json:"rules"`
	Uaccess    []string          `json:"uaccess"`
	Sections   map[string]string `json:"sections"`
	RC         int               `json:"rc"`
}

type parityData struct {
	Argparse  []parityCase `json:"argparse"`
	DumpRules struct {
		Tree  parityTree   `json:"tree"`
		Cases []parityCase `json:"cases"`
	} `json:"dump_rules"`
	Udev     []parityCase `json:"udev"`
	Desktop  []parityCase `json:"desktop"`
	DBus     []parityCase `json:"dbus"`
	Status   []parityCase `json:"status"`
	Volume   []parityCase `json:"volume"`
	USB      []parityCase `json:"usb"`
	Diagnose []parityDiag `json:"diagnose"`
	JSONErrs [][2]*string `json:"json_errors"`
	Meta     struct {
		Version string `json:"version"`
	} `json:"meta"`
}

func loadParity(t *testing.T) *parityData {
	t.Helper()
	b, err := os.ReadFile(filepath.Join("testdata", "parity.json"))
	if err != nil {
		t.Fatal(err)
	}
	var d parityData
	if err := json.Unmarshal(b, &d); err != nil {
		t.Fatal(err)
	}
	return &d
}

func srcPkg(t *testing.T) string {
	p, err := filepath.Abs(filepath.Join("..", "..", "..", "src", "arctis_sound_manager"))
	if err != nil {
		t.Fatal(err)
	}
	return p
}

// ── fixture tree ────────────────────────────────────────────────────────────

func newRoot(t *testing.T) string {
	root := t.TempDir()
	t.Cleanup(func() {
		_ = filepath.WalkDir(root, func(p string, d fs.DirEntry, err error) error {
			if err == nil && d.IsDir() {
				_ = os.Chmod(p, 0o755)
			}
			return nil
		})
	})
	return root
}

func buildTree(t *testing.T, root string, tr *parityTree) {
	t.Helper()
	if tr == nil {
		return
	}
	for _, d := range tr.Dirs {
		if err := os.MkdirAll(filepath.Join(root, d), 0o755); err != nil {
			t.Fatal(err)
		}
	}
	for rel, raw := range tr.Files {
		p := filepath.Join(root, rel)
		if err := os.MkdirAll(filepath.Dir(p), 0o755); err != nil {
			t.Fatal(err)
		}
		var data []byte
		var s string
		if json.Unmarshal(raw, &s) == nil {
			data = []byte(s)
		} else {
			var o struct {
				B64 string `json:"b64"`
			}
			if err := json.Unmarshal(raw, &o); err != nil {
				t.Fatal(err)
			}
			data, _ = base64.StdEncoding.DecodeString(o.B64)
		}
		if err := os.WriteFile(p, data, 0o644); err != nil {
			t.Fatal(err)
		}
	}
	for rel, target := range tr.Symlinks {
		p := filepath.Join(root, rel)
		_ = os.MkdirAll(filepath.Dir(p), 0o755)
		if err := os.Symlink(target, p); err != nil {
			t.Fatal(err)
		}
	}
	rels := make([]string, 0, len(tr.Modes))
	for rel := range tr.Modes {
		rels = append(rels, rel)
	}
	sort.SliceStable(rels, func(i, j int) bool { return strings.Count(rels[i], "/") > strings.Count(rels[j], "/") })
	for _, rel := range rels {
		if err := os.Chmod(filepath.Join(root, rel), fs.FileMode(tr.Modes[rel])); err != nil {
			t.Fatal(err)
		}
	}
}

var (
	reUdevSh   = regexp.MustCompile(`asm-udev-[A-Za-z0-9_]+\.sh`)
	reTmpRules = regexp.MustCompile(`tmp[A-Za-z0-9_]+\.rules`)
)

func normRoot(root, src, s string) string {
	if root != "" {
		s = strings.ReplaceAll(s, root, "@ROOT@")
	}
	if src != "" {
		s = strings.ReplaceAll(s, src, "@SRC@")
	}
	s = reUdevSh.ReplaceAllString(s, "asm-udev-X.sh")
	return reTmpRules.ReplaceAllString(s, "tmpX.rules")
}

func unRoot(root, src, s string) string {
	return strings.ReplaceAll(strings.ReplaceAll(s, "@ROOT@", root), "@SRC@", src)
}

func snapshotTree(t *testing.T, root string, skip ...string) map[string]parityFile {
	out := map[string]parityFile{}
	_ = filepath.WalkDir(root, func(p string, d fs.DirEntry, err error) error {
		if err != nil || d.IsDir() || d.Type()&fs.ModeSymlink != 0 {
			return nil
		}
		rel, _ := filepath.Rel(root, p)
		for _, s := range skip {
			if strings.HasPrefix(rel, s) {
				return nil
			}
		}
		data, err := os.ReadFile(p)
		if err != nil {
			return nil
		}
		st, _ := os.Stat(p)
		sum := sha256.Sum256(data)
		txt := normRoot(root, "", string(data))
		out[normRoot(root, "", rel)] = parityFile{Sha: hex.EncodeToString(sum[:]), Mode: int(st.Mode().Perm()), Text: &txt}
		return nil
	})
	return out
}

func compareFiles(t *testing.T, want, got map[string]parityFile) {
	t.Helper()
	for k, w := range want {
		g, ok := got[k]
		if !ok {
			t.Errorf("file %s: missing", k)
			continue
		}
		if g.Sha != w.Sha || g.Mode != w.Mode {
			wt, gt := "", ""
			if w.Text != nil {
				wt = *w.Text
			}
			if g.Text != nil {
				gt = *g.Text
			}
			t.Errorf("file %s: mode %o/%o\n--- want\n%s\n--- got\n%s", k, w.Mode, g.Mode, wt, gt)
		}
	}
	for k := range got {
		if _, ok := want[k]; !ok {
			t.Errorf("file %s: unexpected", k)
		}
	}
}

// ── fakes ───────────────────────────────────────────────────────────────────

type fakeProc struct {
	root, src string
	table     map[string]any
	full      map[string]any
	calls     []parityCall
}

func cmdKey(argv []string) string {
	a0 := filepath.Base(argv[0])
	switch a0 {
	case "distrobox-host-exec":
		return "host " + argv[1]
	case "udevadm":
		return "udevadm " + argv[1]
	}
	return a0
}

func (f *fakeProc) record(argv []string, timeout time.Duration) {
	c := parityCall{}
	for _, a := range argv {
		c.Argv = append(c.Argv, normRoot(f.root, f.src, a))
		if strings.HasSuffix(a, ".sh") {
			if st, err := os.Stat(a); err == nil && st.Mode().IsRegular() {
				b, _ := os.ReadFile(a)
				s := normRoot(f.root, f.src, string(b))
				c.Script = &s
			}
		}
	}
	if timeout > 0 {
		s := timeout.Seconds()
		c.Timeout = &s
	}
	f.calls = append(f.calls, c)
}

func (f *fakeProc) answer(ans any, argv []string) (int, error) {
	switch v := ans.(type) {
	case string:
		switch v {
		case "timeout":
			return 0, ErrTimeout
		case "notfound":
			return 0, &fs.PathError{Op: "exec", Path: argv[0], Err: syscall.ENOENT}
		case "perm":
			return 0, syscall.EACCES
		}
		panic("bad answer " + v)
	case float64:
		return int(v), nil
	case nil:
		return 0, nil
	}
	panic(fmt.Sprint("bad answer ", ans))
}

func (f *fakeProc) capture(argv []string, timeout time.Duration) (CmdResult, error) {
	f.record(argv, timeout)
	if e, ok := f.full[strings.Join(argv, " ")].(map[string]any); ok {
		if exc, ok := e["exc"]; ok {
			_, err := f.answer(exc, argv)
			return CmdResult{}, err
		}
		res := CmdResult{}
		res.Stdout, _ = e["stdout"].(string)
		res.Stderr, _ = e["stderr"].(string)
		if rc, ok := e["rc"].(float64); ok {
			res.Code = int(rc)
		}
		return res, nil
	}
	code, err := f.answer(f.table[cmdKey(argv)], argv)
	return CmdResult{Code: code}, err
}

func (f *fakeProc) inherit(argv []string, timeout time.Duration) (int, error) {
	res, err := f.capture(argv, timeout)
	return res.Code, err
}

type fakePulse struct {
	spec  *parityPulse
	calls [][]string
}

func sinksJSON(ss []paritySink) []byte {
	var out []map[string]any
	for _, s := range ss {
		props := map[string]any{}
		if s.Node != nil {
			props["node.name"] = *s.Node
		}
		vol := map[string]any{}
		var keys []string
		for i, r := range s.Raws {
			k := fmt.Sprintf("ch%02d", i)
			keys = append(keys, k)
			vol[k] = map[string]any{"value": r}
		}
		out = append(out, map[string]any{"index": s.Index, "name": s.Name, "description": s.Description,
			"properties": props, "mute": s.Mute, "volume": vol, "channel_map": strings.Join(keys, ",")})
	}
	b, _ := json.Marshal(out)
	if out == nil {
		b = []byte("[]")
	}
	return b
}

func (p *fakePulse) LookPath(string) bool { return true }

func (p *fakePulse) Run(c pw.Cmd) (pw.Result, error) {
	if p.spec == nil || p.spec.Down {
		return pw.Result{Code: 1}, nil
	}
	a := c.Argv[1:]
	switch strings.Join(a, " ") {
	case "--format=json list sinks":
		return pw.Result{Stdout: sinksJSON(p.spec.Sinks)}, nil
	case "--format=json list sources":
		return pw.Result{Stdout: sinksJSON(p.spec.Sources)}, nil
	}
	p.calls = append(p.calls, append([]string{}, a...))
	return pw.Result{}, nil
}

type fakeEnvOpts struct {
	root, src string
	args      []string
	env       map[string]string
	euid      *int
	tty       bool
	which     []string
	proc      *fakeProc
	pulse     *fakePulse
	dbus      func(path, iface, member string, timeout time.Duration) (string, error)
	devDirs   []string
	rules     []string
	version   string
}

func fakeEnv(o fakeEnvOpts, out, errb *bytes.Buffer) *Env {
	envm := map[string]string{}
	for k, v := range o.env {
		envm[k] = v
	}
	home := envm["HOME"]
	if o.root != "" {
		home = filepath.Join(o.root, "home")
		envm["HOME"] = home
	}
	euid := os.Geteuid()
	if o.euid != nil {
		euid = *o.euid
	}
	which := map[string]bool{}
	for _, w := range o.which {
		which[w] = true
	}
	if o.proc == nil {
		o.proc = &fakeProc{root: o.root, src: o.src}
	}
	if o.pulse == nil {
		o.pulse = &fakePulse{}
	}
	if o.dbus == nil {
		o.dbus = func(string, string, string, time.Duration) (string, error) { return "", ErrTimeout }
	}
	return &Env{
		Args: o.args, Prog: "asm-cli", Version: o.version, Stdout: out, Stderr: errb,
		LookupEnv: func(k string) (string, bool) { v, ok := envm[k]; return v, ok },
		Home:      home, Euid: euid, Uid: os.Getuid(),
		StdinIsTTY:  func() bool { return o.tty },
		StdoutIsTTY: func() bool { return false },
		TermColumns: func() (int, bool) { return 0, false },
		Which: func(n string) string {
			if which[n] {
				return "/usr/bin/" + n
			}
			return ""
		},
		RunInherit:     o.proc.inherit,
		RunCapture:     o.proc.capture,
		DBus:           o.dbus,
		Pactl:          o.pulse,
		TempDir:        filepath.Join(o.root, "tmp"),
		SysUSB:         filepath.Join(o.root, "sys"),
		DevUSB:         filepath.Join(o.root, "dev"),
		DevicesDirs:    func() []string { return o.devDirs },
		UdevRulesPaths: o.rules,
		UdevRulesValid: func() bool { return false },
		DetectInit:     func() string { return "systemd" },
		Sleep:          func(time.Duration) {},
		Now:            time.Now,
		PackageFile:    func(rel string) string { return filepath.Join(o.src, rel) },
		ResetUSB:       func(string) error { return nil },
		Hostname:       func() string { return "host" },
		Kernel:         func() string { return "6.0" },
		PlatformDesc:   func() string { return "Linux" },
		RuntimeVer:     "3.0",
		ProcAsound:     filepath.Join(o.root, "proc", "asound"),
	}
}

func checkOutput(t *testing.T, c *parityCase, root, src string, code int, out, errb string) {
	t.Helper()
	wantErr := ""
	if c.Stderr != nil {
		wantErr = *c.Stderr
	}
	if c.Exc != nil {
		wantErr += "Traceback (most recent call last):\n" + *c.Exc + "\n"
	}
	if g := normRoot(root, src, out); g != c.Stdout {
		t.Errorf("stdout:\n--- want\n%s\n--- got\n%s", c.Stdout, g)
	}
	if g := normRoot(root, src, errb); g != wantErr {
		t.Errorf("stderr:\n--- want\n%s\n--- got\n%s", wantErr, g)
	}
	if code != c.Code {
		t.Errorf("code: want %d, got %d", c.Code, code)
	}
}

func filesOf(t *testing.T, c *parityCase) map[string]parityFile {
	b, _ := json.Marshal(c.FilesRaw)
	var m map[string]parityFile
	if err := json.Unmarshal(b, &m); err != nil {
		t.Fatal(err)
	}
	return m
}

// ── tests ───────────────────────────────────────────────────────────────────

func TestParityArgparse(t *testing.T) {
	d := loadParity(t)
	for i := range d.Argparse {
		c := &d.Argparse[i]
		t.Run(fmt.Sprintf("%d_%s", i, strings.Join(c.Argv, "_")), func(t *testing.T) {
			var out, errb bytes.Buffer
			e := fakeEnv(fakeEnvOpts{args: c.Argv, env: c.Env, version: d.Meta.Version}, &out, &errb)
			ns, code, exited := Parse(e)
			root := filepath.Dir(c.Env["HOME"])
			checkOutput(t, c, root, "", code, out.String(), errb.String())
			if exited != (c.NS == nil) {
				t.Fatalf("exited=%v, python ns=%v", exited, c.NS)
			}
			if !exited {
				b, _ := json.Marshal(ns)
				var got map[string]any
				_ = json.Unmarshal(b, &got)
				if !reflect.DeepEqual(got, c.NS) {
					t.Errorf("ns:\nwant %v\ngot  %v", c.NS, got)
				}
			}
		})
	}
}

func TestParityDumpRules(t *testing.T) {
	d := loadParity(t)
	src := srcPkg(t)
	root := newRoot(t)
	buildTree(t, root, &d.DumpRules.Tree)
	for i := range d.DumpRules.Cases {
		c := &d.DumpRules.Cases[i]
		t.Run(fmt.Sprint(i), func(t *testing.T) {
			var out, errb bytes.Buffer
			var args, dirs []string
			for _, a := range c.Argv {
				args = append(args, unRoot(root, src, a))
			}
			for _, a := range c.Dirs {
				dirs = append(dirs, unRoot(root, src, a))
			}
			e := fakeEnv(fakeEnvOpts{root: root, src: src, args: args, env: map[string]string{"HOME": ""},
				devDirs: dirs, version: d.Meta.Version}, &out, &errb)
			code := Run(e)
			checkOutput(t, c, root, src, code, out.String(), errb.String())
		})
	}
}

func TestParityUdev(t *testing.T) {
	d := loadParity(t)
	src := srcPkg(t)
	if os.Geteuid() == 0 {
		t.Skip("read-only fixture directories mean nothing to root")
	}
	for i := range d.Udev {
		c := &d.Udev[i]
		t.Run(c.Name, func(t *testing.T) {
			root := newRoot(t)
			buildTree(t, root, c.Tree)
			var args, rules []string
			for _, a := range c.Argv {
				args = append(args, unRoot(root, src, a))
			}
			for _, a := range c.Rules {
				rules = append(rules, unRoot(root, src, a))
			}
			proc := &fakeProc{root: root, src: src, table: c.Table}
			var out, errb bytes.Buffer
			e := fakeEnv(fakeEnvOpts{root: root, src: src, args: args, env: c.Env, euid: c.Euid, tty: c.TTY,
				which: c.Which, proc: proc, devDirs: []string{filepath.Join(root, "devices")}, rules: rules,
				version: d.Meta.Version}, &out, &errb)
			code := Run(e)
			checkOutput(t, c, root, src, code, out.String(), errb.String())
			var want []parityCall
			_ = json.Unmarshal(c.Calls, &want)
			if !reflect.DeepEqual(want, proc.calls) && !(len(want) == 0 && len(proc.calls) == 0) {
				wb, _ := json.MarshalIndent(want, "", " ")
				gb, _ := json.MarshalIndent(proc.calls, "", " ")
				t.Errorf("calls:\n--- want\n%s\n--- got\n%s", wb, gb)
			}
			for _, dir := range []string{"ro"} {
				_ = os.Chmod(filepath.Join(root, dir), 0o755)
			}
			compareFiles(t, filesOf(t, c), snapshotTree(t, root, "devices"))
		})
	}
}

func TestParityDesktop(t *testing.T) {
	d := loadParity(t)
	src := srcPkg(t)
	for i := range d.Desktop {
		c := &d.Desktop[i]
		t.Run(c.Name, func(t *testing.T) {
			root := newRoot(t)
			buildTree(t, root, c.Tree)
			proc := &fakeProc{root: root, src: src, table: c.Table}
			var out, errb bytes.Buffer
			e := fakeEnv(fakeEnvOpts{root: root, src: src, args: c.Argv, env: c.Env, which: c.Which, proc: proc,
				version: d.Meta.Version}, &out, &errb)
			e.DetectInit = func() string { return c.Init }
			code := Run(e)
			checkOutput(t, c, root, src, code, out.String(), errb.String())
			var want []parityCall
			_ = json.Unmarshal(c.Calls, &want)
			if !reflect.DeepEqual(want, proc.calls) && !(len(want) == 0 && len(proc.calls) == 0) {
				wb, _ := json.MarshalIndent(want, "", " ")
				gb, _ := json.MarshalIndent(proc.calls, "", " ")
				t.Errorf("calls:\n--- want\n%s\n--- got\n%s", wb, gb)
			}
			compareFiles(t, filesOf(t, c), snapshotTree(t, root))
		})
	}
}

func TestParityDBusTools(t *testing.T) {
	d := loadParity(t)
	for i := range d.DBus {
		c := &d.DBus[i]
		t.Run(fmt.Sprintf("%d_%s", i, c.Argv[1]), func(t *testing.T) {
			root := newRoot(t)
			_ = os.MkdirAll(filepath.Join(root, "home"), 0o755)
			var args []string
			for _, a := range c.Argv {
				args = append(args, unRoot(root, "", a))
			}
			var calls [][]any
			dbus := func(path, iface, member string, timeout time.Duration) (string, error) {
				calls = append(calls, []any{member, timeout.Seconds()})
				return c.Body, nil
			}
			var out, errb bytes.Buffer
			e := fakeEnv(fakeEnvOpts{root: root, args: args, env: map[string]string{"HOME": ""}, dbus: dbus,
				version: d.Meta.Version}, &out, &errb)
			code := Run(e)
			checkOutput(t, c, root, "", code, out.String(), errb.String())
			var want [][]any
			_ = json.Unmarshal(c.Calls, &want)
			if !reflect.DeepEqual(want, calls) {
				t.Errorf("calls: want %v, got %v", want, calls)
			}
			compareFiles(t, filesOf(t, c), snapshotTree(t, root))
		})
	}
}

func TestParityStatus(t *testing.T) {
	d := loadParity(t)
	for i := range d.Status {
		c := &d.Status[i]
		t.Run(fmt.Sprintf("%s_%d", c.Name, i), func(t *testing.T) {
			root := newRoot(t)
			dbus := func(path, iface, member string, timeout time.Duration) (string, error) {
				v := c.Settings
				if member == "GetStatus" {
					v = c.Status
				}
				if v == nil {
					return "", ErrTimeout
				}
				return *v, nil
			}
			var out, errb bytes.Buffer
			e := fakeEnv(fakeEnvOpts{root: root, args: c.Argv, env: map[string]string{"HOME": ""}, dbus: dbus,
				pulse: &fakePulse{spec: c.Pulse}, version: d.Meta.Version}, &out, &errb)
			code := Run(e)
			checkOutput(t, c, root, "", code, out.String(), errb.String())
		})
	}
}

func TestParityVolume(t *testing.T) {
	d := loadParity(t)
	for i := range d.Volume {
		c := &d.Volume[i]
		t.Run(c.Name, func(t *testing.T) {
			root := newRoot(t)
			buildTree(t, root, c.Tree)
			pulse := &fakePulse{spec: c.Pulse}
			var out, errb bytes.Buffer
			e := fakeEnv(fakeEnvOpts{root: root, args: c.Argv, env: map[string]string{"HOME": ""}, pulse: pulse,
				version: d.Meta.Version}, &out, &errb)
			code := Run(e)
			checkOutput(t, c, root, "", code, out.String(), errb.String())
			var want [][]string
			_ = json.Unmarshal(c.Calls, &want)
			if !reflect.DeepEqual(want, pulse.calls) && !(len(want) == 0 && len(pulse.calls) == 0) {
				t.Errorf("pactl calls:\nwant %v\ngot  %v", want, pulse.calls)
			}
			compareFiles(t, filesOf(t, c), snapshotTree(t, root))
		})
	}
}

func TestParityUSB(t *testing.T) {
	d := loadParity(t)
	if os.Geteuid() == 0 {
		t.Skip("device node permissions mean nothing to root")
	}
	for i := range d.USB {
		c := &d.USB[i]
		t.Run(c.Name, func(t *testing.T) {
			root := newRoot(t)
			buildTree(t, root, c.Tree)
			var resets []string
			var sleeps []float64
			var out, errb bytes.Buffer
			e := fakeEnv(fakeEnvOpts{root: root, args: c.Argv, env: map[string]string{"HOME": ""},
				version: d.Meta.Version}, &out, &errb)
			e.ResetUSB = func(name string) error {
				resets = append(resets, name)
				if c.ResetErr != nil {
					return syscall.Errno(*c.ResetErr)
				}
				return nil
			}
			e.Sleep = func(dd time.Duration) { sleeps = append(sleeps, dd.Seconds()) }
			code := Run(e)
			checkOutput(t, c, root, "", code, out.String(), errb.String())
			if fmt.Sprint(resets) != fmt.Sprint(c.Resets) {
				t.Errorf("resets: want %v, got %v", c.Resets, resets)
			}
			if fmt.Sprint(sleeps) != fmt.Sprint(c.Sleeps) {
				t.Errorf("sleeps: want %v, got %v", c.Sleeps, sleeps)
			}
			compareFiles(t, filesOf(t, c), snapshotTree(t, root, "dev"))
		})
	}
}

func TestParityDiagnose(t *testing.T) {
	d := loadParity(t)
	if os.Geteuid() == 0 {
		t.Skip("device node permissions mean nothing to root")
	}
	for i := range d.Diagnose {
		c := &d.Diagnose[i]
		t.Run(c.Name, func(t *testing.T) {
			root := newRoot(t)
			buildTree(t, root, &c.Tree)
			full := map[string]any{}
			for k, v := range c.Table {
				full[strings.ReplaceAll(k, "@MODULE@", c.ModulePath)] = v
			}
			proc := &fakeProc{root: root, full: full}
			var rules, uaccess []string
			for _, p := range c.Rules {
				rules = append(rules, unRoot(root, "", p))
			}
			for _, p := range c.Uaccess {
				uaccess = append(uaccess, unRoot(root, "", p))
			}
			var out, errb bytes.Buffer
			e := fakeEnv(fakeEnvOpts{root: root, env: c.Env, euid: c.Euid, which: c.Which, proc: proc,
				pulse: &fakePulse{spec: &c.Pulse}, rules: rules, version: d.Meta.Version}, &out, &errb)
			e.UdevUaccessRulesPaths = uaccess
			e.UdevRulesValid = func() bool { return c.Valid }
			e.RuntimeVer = "3.99.1"
			e.PlatformDesc = func() string { return "Linux-6.0-x86_64-with-glibc2.40" }
			e.Kernel = func() string { return "6.0-test" }
			e.Hostname = func() string { return "host-x" }
			e.ModulePath = c.ModulePath
			us := 345678
			if c.Name == "nothing" {
				us = 0
			}
			e.Now = func() time.Time { return time.Date(2026, 12, 7, 10, 11, 12, us*1000, time.UTC) }
			r := &runCtx{env: e}
			got := map[string]string{
				"versions":         runSection(r.sectionVersions),
				"lsusb":            runSection(r.sectionLsusb),
				"udev":             runSection(r.sectionUdev),
				"pulseaudio":       runSection(r.sectionPulseaudio),
				"pipewire_runtime": runSection(r.sectionPipewireRuntime),
				"audio_graph":      runSection(func() string { return r.sectionAudioGraph("ALSA-FAKE") }),
				"journalctl":       runSection(r.sectionJournalctl),
			}
			secs := r.diagSections()
			for j := range secs {
				switch secs[j].title {
				case "Audio graph — node states and links":
					secs[j].fn = func() string { return r.sectionAudioGraph("ALSA-FAKE") }
				case "User device YAML overrides":
					secs[j].fn = func() string { return "YAMLS-FAKE\n" }
				case "Settings (redacted)":
					secs[j].fn = func() string { return "SETTINGS-FAKE  \n\n" }
				}
			}
			var buf bytes.Buffer
			rc := r.diagnoseWith(&buf, secs)
			got["full"] = buf.String()
			if rc != c.RC {
				t.Errorf("rc: want %d, got %d", c.RC, rc)
			}
			for k, want := range c.Sections {
				if g := normRoot(root, "", got[k]); g != want {
					t.Errorf("section %s:\n--- want\n%s\n--- got\n%s", k, want, g)
				}
			}
		})
	}
}

func TestParityJSONErrors(t *testing.T) {
	d := loadParity(t)
	for _, c := range d.JSONErrs {
		want := ""
		if c[1] != nil {
			want = *c[1]
		}
		if got := pyJSONError(*c[0]); got != want {
			t.Errorf("%q: want %q, got %q", *c[0], want, got)
		}
	}
}
