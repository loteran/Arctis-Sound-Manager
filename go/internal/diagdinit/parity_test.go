package diagdinit

import (
	"bytes"
	"encoding/base64"
	"encoding/json"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
	"time"
)

// testdata/parity.json is written by testdata/gen_parity.py from the real
// diag_dinit.py run on fake systems.

type pyCmd struct {
	RC        int    `json:"rc"`
	Stdout    string `json:"stdout"`
	StdoutB64 string `json:"stdout_b64"`
	Stderr    string `json:"stderr"`
	Exc       string `json:"exc"`
}

type pyCase struct {
	Name string `json:"name"`
	Case struct {
		Files    map[string]string `json:"files"`
		FilesB64 map[string]string `json:"files_b64"`
		Which    []string          `json:"which"`
		Env      map[string]string `json:"env"`
		Cmds     map[string]pyCmd  `json:"cmds"`
	} `json:"case"`
	Stdout string `json:"stdout"`
	Calls  []struct {
		Argv    []string `json:"argv"`
		Timeout float64  `json:"timeout"`
	} `json:"calls"`
	Exit int `json:"exit"`
}

func TestParity(t *testing.T) {
	raw, err := os.ReadFile("testdata/parity.json")
	if err != nil {
		t.Fatal(err)
	}
	var cases []pyCase
	if err := json.Unmarshal(raw, &cases); err != nil {
		t.Fatal(err)
	}
	if len(cases) == 0 {
		t.Fatal("no cases")
	}
	for _, c := range cases {
		t.Run(c.Name, func(t *testing.T) {
			base := t.TempDir()
			home, root := filepath.Join(base, "home"), filepath.Join(base, "root")
			for _, d := range []string{filepath.Join(home, "proj"), root} {
				if err := os.MkdirAll(d, 0o755); err != nil {
					t.Fatal(err)
				}
			}
			put := func(path string, data []byte) {
				p := root + path
				if strings.HasPrefix(path, "~/") {
					p = filepath.Join(home, path[2:])
				}
				if err := os.MkdirAll(filepath.Dir(p), 0o755); err != nil {
					t.Fatal(err)
				}
				if err := os.WriteFile(p, data, 0o644); err != nil {
					t.Fatal(err)
				}
			}
			for p, s := range c.Case.Files {
				put(p, []byte(strings.ReplaceAll(s, "~HOME~", home)))
			}
			for p, s := range c.Case.FilesB64 {
				b, _ := base64.StdEncoding.DecodeString(s)
				put(p, b)
			}
			which := map[string]bool{}
			for _, w := range c.Case.Which {
				which[w] = true
			}
			type call struct {
				Argv    []string
				Timeout float64
			}
			var calls []call
			var out bytes.Buffer
			e := &Env{
				Home: home, Root: root, Out: &out,
				Which: func(n string) string {
					if which[n] {
						return "/usr/bin/" + n
					}
					return ""
				},
				Getenv:              func(k string) string { return c.Case.Env[k] },
				PackageVersion:      func() string { return "" },
				PyprojectCandidates: []string{filepath.Join(home, "proj", "pyproject.toml")},
				Exec: func(argv []string, timeout time.Duration) (Output, error) {
					calls = append(calls, call{argv, timeout.Seconds()})
					r, ok := c.Case.Cmds[strings.Join(argv, " ")]
					if !ok {
						return Output{}, ErrNotFound
					}
					switch r.Exc {
					case "timeout":
						return Output{}, ErrTimeout
					case "oserror":
						return Output{}, os.ErrPermission
					}
					so := []byte(r.Stdout)
					if r.StdoutB64 != "" {
						so, _ = base64.StdEncoding.DecodeString(r.StdoutB64)
					}
					return Output{RC: r.RC, Stdout: so, Stderr: []byte(r.Stderr)}, nil
				},
			}
			code := e.Main(&bytes.Buffer{})
			got := strings.ReplaceAll(strings.ReplaceAll(out.String(), root, ""), home, "~HOME~")
			if got != c.Stdout {
				t.Errorf("stdout differs\n--- go ---\n%s\n--- python ---\n%s", got, c.Stdout)
			}
			if code != c.Exit {
				t.Errorf("exit %d, python %d", code, c.Exit)
			}
			var want []call
			for _, pc := range c.Calls {
				want = append(want, call{pc.Argv, pc.Timeout})
			}
			if !reflect.DeepEqual(calls, want) {
				t.Errorf("calls differ\n go: %v\n py: %v", calls, want)
			}
		})
	}
}
