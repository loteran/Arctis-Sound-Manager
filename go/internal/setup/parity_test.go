package setup

import (
	"bytes"
	"encoding/base64"
	"encoding/json"
	"os"
	"path/filepath"
	"reflect"
	"sort"
	"strings"
	"testing"
	"time"
	"unicode/utf8"

	"github.com/loteran/arctis-sound-manager/go/internal/svc"
)

// testdata/parity.json is written by testdata/gen_parity.py from the real
// setup.py run on fake systems (temporary $HOME, fake commands, no network).

type pyRule struct {
	Match  string  `json:"match"`
	RC     int     `json:"rc"`
	Stdout string  `json:"stdout"`
	Stderr string  `json:"stderr"`
	Exc    string  `json:"exc"`
	Write  *string `json:"write"`
}

type pyCall struct {
	Argv    []string `json:"argv"`
	Capture bool     `json:"capture"`
	Timeout *float64 `json:"timeout"`
}

type pyCase struct {
	Name string `json:"name"`
	Case struct {
		Euid         *int              `json:"euid"`
		Init         string            `json:"init"`
		Which        []string          `json:"which"`
		Env          map[string]string `json:"env"`
		Files        orderedFiles      `json:"files"`
		Packaged     orderedFiles      `json:"packaged"`
		HRIRAssets   *orderedFiles     `json:"hrir_assets"`
		UdevValid    bool              `json:"udev_valid"`
		ExpectedPIDs []int             `json:"expected_pids"`
		Cmds         []pyRule          `json:"cmds"`
	} `json:"case"`
	Stdout string            `json:"stdout"`
	Stderr *string           `json:"stderr"`
	Exit   int               `json:"exit"`
	Calls  []pyCall          `json:"calls"`
	Sleeps []float64         `json:"sleeps"`
	Files  map[string]string `json:"files"`
}

const pyExe = "/usr/bin/python3"

var (
	riffBig   = "RIFF" + strings.Repeat("x", 10001)
	riffSmall = "RIFF" + strings.Repeat("x", 100)
)

func expand(s string) string {
	return strings.NewReplacer("@RIFF_BIG@", riffBig, "@RIFF_SMALL@", riffSmall).Replace(s)
}

func TestParity(t *testing.T) {
	raw, err := os.ReadFile("testdata/parity.json")
	if err != nil {
		t.Fatal(err)
	}
	var doc struct {
		Unit  string   `json:"unit"`
		Cases []pyCase `json:"cases"`
	}
	if err := json.Unmarshal(raw, &doc); err != nil {
		t.Fatal(err)
	}
	if doc.Unit != FilterChainService {
		t.Errorf("FilterChainService differs from _FILTER_CHAIN_SERVICE")
	}
	if len(doc.Cases) == 0 {
		t.Fatal("no cases")
	}
	for _, c := range doc.Cases {
		t.Run(c.Name, func(t *testing.T) { runCase(t, c) })
	}
}

func runCase(t *testing.T, c pyCase) {
	base := t.TempDir()
	home, root, pkg := filepath.Join(base, "home"), filepath.Join(base, "root"), filepath.Join(base, "pkg")
	for _, d := range []string{home, root, filepath.Join(pkg, "devices")} {
		if err := os.MkdirAll(d, 0o755); err != nil {
			t.Fatal(err)
		}
	}
	norm := func(s string) string {
		return strings.ReplaceAll(strings.ReplaceAll(s, root, ""), home, "~HOME~")
	}
	write := func(p, content string) {
		if err := os.MkdirAll(filepath.Dir(p), 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(p, []byte(content), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	for _, kv := range c.Case.Files {
		p, s := kv[0], kv[1]
		full := root + p
		if strings.HasPrefix(p, "~/") {
			full = filepath.Join(home, p[2:])
		}
		s = strings.ReplaceAll(strings.ReplaceAll(expand(s), "~HOME~", home), "@UNIT@", FilterChainService)
		write(full, s)
	}
	for _, kv := range c.Case.Packaged {
		write(filepath.Join(pkg, "devices", kv[0]), kv[1])
	}
	if c.Case.HRIRAssets != nil {
		if err := os.MkdirAll(filepath.Join(pkg, "hrir_assets"), 0o755); err != nil {
			t.Fatal(err)
		}
		for _, kv := range *c.Case.HRIRAssets {
			write(filepath.Join(pkg, "hrir_assets", kv[0]), expand(kv[1]))
		}
	}

	which := map[string]bool{}
	for _, w := range c.Case.Which {
		which[w] = true
	}
	init := c.Case.Init
	if init == "" {
		init = "systemd"
	}
	euid := 1000
	if c.Case.Euid != nil {
		euid = *c.Case.Euid
	}
	var calls []pyCall
	var sleeps []float64
	var out, errb bytes.Buffer
	e := &Env{
		Home: home, XDGConfig: filepath.Join(home, ".config"), Root: root,
		PackagedDevices: filepath.Join(pkg, "devices"),
		HRIRAssets:      filepath.Join(pkg, "hrir_assets"),
		Euid:            euid,
		Which: func(n string) string {
			if which[n] {
				return "/usr/bin/" + n
			}
			return ""
		},
		Lookup:       func(k string) (string, bool) { v, ok := c.Case.Env[k]; return v, ok },
		DetectInit:   func() string { return init },
		Sleep:        func(d time.Duration) { sleeps = append(sleeps, d.Seconds()) },
		UdevValid:    func() bool { return c.Case.UdevValid },
		ExpectedPIDs: func() []int { return c.Case.ExpectedPIDs },
		PythonExe:    pyExe,
		Out:          &out, Err: &errb,
		Run: func(cmd svc.Cmd) (svc.Result, error) {
			pc := pyCall{Capture: cmd.Capture}
			for _, a := range cmd.Argv {
				pc.Argv = append(pc.Argv, norm(a))
			}
			if cmd.Timeout > 0 {
				s := cmd.Timeout.Seconds()
				pc.Timeout = &s
			}
			calls = append(calls, pc)
			if !which[filepath.Base(cmd.Argv[0])] && cmd.Argv[0] != pyExe {
				return svc.Result{}, svc.ErrNotFound
			}
			joined := norm(strings.Join(cmd.Argv, " "))
			var rule pyRule
			for _, r := range c.Case.Cmds {
				if strings.HasPrefix(joined, r.Match) {
					rule = r
					break
				}
			}
			switch rule.Exc {
			case "notfound":
				return svc.Result{}, svc.ErrNotFound
			case "timeout":
				return svc.Result{}, svc.ErrTimeout
			case "oserror":
				return svc.Result{}, os.ErrPermission
			}
			if rule.Write != nil {
				for i, a := range cmd.Argv {
					if (a == "-o" || a == "-O") && i+1 < len(cmd.Argv) {
						if err := os.WriteFile(cmd.Argv[i+1], []byte(expand(*rule.Write)), 0o644); err != nil {
							t.Fatal(err)
						}
					}
				}
			}
			res := svc.Result{RC: rule.RC}
			if cmd.Capture {
				res.Stdout, res.Stderr = rule.Stdout, rule.Stderr
			}
			return res, nil
		},
	}
	code := e.Main()

	if got := norm(out.String()); got != c.Stdout && canonical(got) != canonical(c.Stdout) {
		t.Errorf("stdout differs\n--- go ---\n%s\n--- python ---\n%s", got, c.Stdout)
	}
	if c.Stderr != nil && errb.String() != *c.Stderr {
		t.Errorf("stderr differs\n--- go ---\n%s\n--- python ---\n%s", errb.String(), *c.Stderr)
	}
	if code != c.Exit {
		t.Errorf("exit %d, python %d", code, c.Exit)
	}
	if !reflect.DeepEqual(calls, c.Calls) && !(len(calls) == 0 && len(c.Calls) == 0) {
		t.Errorf("calls differ\n go: %s\n py: %s", dump(calls), dump(c.Calls))
	}
	if !reflect.DeepEqual(sleeps, c.Sleeps) && !(len(sleeps) == 0 && len(c.Sleeps) == 0) {
		t.Errorf("sleeps %v, python %v", sleeps, c.Sleeps)
	}
	got := snapshot(t, home, root, norm)
	if !reflect.DeepEqual(got, c.Files) && !(len(got) == 0 && len(c.Files) == 0) {
		for k, v := range c.Files {
			if g, ok := got[k]; !ok {
				t.Errorf("file %s missing in Go", k)
			} else if g != v {
				t.Errorf("file %s differs\n--- go ---\n%s\n--- python ---\n%s", k, g, v)
			}
		}
		for k := range got {
			if _, ok := c.Files[k]; !ok {
				t.Errorf("file %s only in Go", k)
			}
		}
	}
}

// orderedFiles keeps a JSON object's key order: files are created in the
// same order as the Python generator, so directory listings (os.scandir /
// Readdirnames, unsorted in both) come back alike on the same filesystem.
type orderedFiles [][2]string

func (o *orderedFiles) UnmarshalJSON(b []byte) error {
	dec := json.NewDecoder(bytes.NewReader(b))
	if _, err := dec.Token(); err != nil {
		return err
	}
	for dec.More() {
		k, err := dec.Token()
		if err != nil {
			return err
		}
		var v string
		if err := dec.Decode(&v); err != nil {
			return err
		}
		*o = append(*o, [2]string{k.(string), v})
	}
	return nil
}

// canonical is stdout with its directory-order-dependent parts made
// order-free (lines sorted, the invalid-YAML list sorted): the fallback
// comparison for filesystems whose readdir order is not creation order.
func canonical(s string) string {
	lines := strings.Split(s, "\n")
	for i, l := range lines {
		if a, b, ok := strings.Cut(l, ": ['"); ok && strings.Contains(b, "'] — daemon") {
			list, rest, _ := strings.Cut(b, "'] — daemon")
			items := strings.Split(list, "', '")
			sort.Strings(items)
			lines[i] = a + ": ['" + strings.Join(items, "', '") + "'] — daemon" + rest
		}
	}
	sort.Strings(lines)
	return strings.Join(lines, "\n")
}

func dump(v any) string { b, _ := json.Marshal(v); return string(b) }

func snapshot(t *testing.T, home, root string, norm func(string) string) map[string]string {
	out := map[string]string{}
	for _, top := range []struct{ dir, label string }{{home, "~"}, {root, ""}} {
		filepath.Walk(top.dir, func(p string, info os.FileInfo, err error) error {
			if err != nil || info.IsDir() {
				return nil
			}
			b, err := os.ReadFile(p)
			if err != nil {
				t.Fatal(err)
			}
			text := string(b)
			if !utf8.Valid(b) {
				text = "b64:" + base64.StdEncoding.EncodeToString(b)
			}
			switch text {
			case riffBig:
				text = "@RIFF_BIG@"
			case riffSmall:
				text = "@RIFF_SMALL@"
			}
			out[top.label+strings.TrimPrefix(p, top.dir)] = norm(text)
			return nil
		})
	}
	return out
}
