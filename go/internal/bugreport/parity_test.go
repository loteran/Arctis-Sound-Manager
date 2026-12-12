package bugreport

import (
	"encoding/base64"
	"encoding/json"
	"fmt"
	"io/fs"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"syscall"
	"testing"
	"time"

	"github.com/loteran/arctis-sound-manager/go/internal/pyfmt"
)

// parity.json is written by testdata/gen_parity.py (bug_reporter.py run on
// a fake system); see that file.

type pyResp struct {
	RC     int    `json:"rc"`
	Stdout string `json:"stdout"`
	Stderr string `json:"stderr"`
	Exc    string `json:"exc"`
}

type pyFile struct {
	Text *string `json:"text"`
	B64  string  `json:"b64"`
	Mode uint32  `json:"mode"`
}

type pyTree struct {
	Dirs     []string          `json:"dirs"`
	Files    map[string]pyFile `json:"files"`
	Symlinks map[string]string `json:"symlinks"`
}

type pyScenario struct {
	Name         string            `json:"name"`
	Tree         pyTree            `json:"tree"`
	Run          map[string]pyResp `json:"run"`
	Which        []string          `json:"which"`
	Env          map[string]string `json:"env"`
	General      map[string]any    `json:"general"`
	Libs         [][2]string       `json:"libs"`
	Version      string            `json:"version"`
	Python       string            `json:"python"`
	Kernel       string            `json:"kernel"`
	UID          int               `json:"uid"`
	Portal       bool              `json:"portal"`
	ExpectedPIDs []int             `json:"expected_pids"`
	ModulePath   string            `json:"module_path"`
	Out          struct {
		Snapshot        LiveSnapshot `json:"snapshot"`
		Report          string       `json:"report"`
		ReportTbLive    string       `json:"report_tb_live"`
		Short           string       `json:"short"`
		ShortFull       string       `json:"short_full"`
		UsbAccessDirect string       `json:"usb_access_direct"`
		UsbAccessInfo   string       `json:"usb_access_info"`
		WrittenPath     string       `json:"written_path"`
		Written         string       `json:"written"`
	} `json:"out"`
}

type parity struct {
	Scenarios []pyScenario `json:"scenarios"`
	Graphs    []struct {
		PwDump  *string `json:"pw_dump"`
		Graph   string  `json:"graph"`
		Clients string  `json:"clients"`
		Arctis  *string `json:"arctis"`
	} `json:"graphs"`
	URLs []struct {
		Title string  `json:"title"`
		Body  *string `json:"body"`
		URL   string  `json:"url"`
	} `json:"urls"`
	Routing []struct {
		Text string `json:"text"`
		Out  string `json:"out"`
	} `json:"routing"`
	Gh []struct {
		Name   string            `json:"name"`
		Run    map[string]pyResp `json:"run"`
		Events [][]string        `json:"events"`
		Result *string           `json:"result"`
	} `json:"gh"`
	GhReady []struct {
		Run    map[string]pyResp `json:"run"`
		Result bool              `json:"result"`
	} `json:"gh_ready"`
	CrashWrites []struct {
		Now       string `json:"now"`
		Traceback string `json:"traceback"`
		Source    string `json:"source"`
		Version   string `json:"version"`
		File      string `json:"file"`
	} `json:"crash_writes"`
	CrashReads []struct {
		Running     string  `json:"running"`
		Content     *string `json:"content"`
		Result      any     `json:"result"`
		ExistsAfter bool    `json:"exists_after"`
	} `json:"crash_reads"`
	Now string `json:"now"`
}

// TRACEBACK of gen_parity.py.
var pyTraceback = func() string {
	var b strings.Builder
	b.WriteString("Traceback (most recent call last):\n")
	for i := 0; i < 20; i++ {
		fmt.Fprintf(&b, "  File \"x.py\", line %d, in f%d\n    g()\n", i, i)
	}
	b.WriteString("ValueError: boom ✗\n\n")
	return b.String()
}()

func load(t *testing.T) *parity {
	t.Helper()
	b, err := os.ReadFile("testdata/parity.json")
	if err != nil {
		t.Fatal(err)
	}
	var p parity
	if err := json.Unmarshal(b, &p); err != nil {
		t.Fatal(err)
	}
	return &p
}

func parseNow(t *testing.T, s string) time.Time {
	t.Helper()
	for _, f := range []string{"2006-01-02T15:04:05.999999", "2006-01-02T15:04:05"} {
		if tm, err := time.ParseInLocation(f, s, time.UTC); err == nil {
			return tm
		}
	}
	t.Fatalf("bad time %q", s)
	return time.Time{}
}

// fakeRun answers from a gen_parity.py table and records the argv.
func fakeRun(table map[string]pyResp, events *[][]string) func([]string, time.Duration) (Result, error) {
	return func(argv []string, _ time.Duration) (Result, error) {
		if events != nil {
			*events = append(*events, append([]string(nil), argv...))
		}
		r, ok := table[pyfmt.Dumps(argv)]
		if !ok {
			return Result{}, &fs.PathError{Op: "exec", Path: argv[0], Err: syscall.ENOENT}
		}
		if r.Exc == "timeout" {
			return Result{}, ErrTimeout
		}
		return Result{Code: r.RC, Stdout: r.Stdout, Stderr: r.Stderr}, nil
	}
}

func buildTree(t *testing.T, root string, tr pyTree) {
	t.Helper()
	must := func(err error) {
		if err != nil {
			t.Fatal(err)
		}
	}
	must(os.MkdirAll(root, 0o755))
	for _, d := range tr.Dirs {
		must(os.MkdirAll(root+d, 0o755))
	}
	for p, f := range tr.Files {
		must(os.MkdirAll(filepath.Dir(root+p), 0o755))
		var data []byte
		if f.Text != nil {
			data = []byte(*f.Text)
		} else {
			var err error
			data, err = base64.StdEncoding.DecodeString(f.B64)
			must(err)
		}
		must(os.WriteFile(root+p, data, 0o644))
		must(os.Chmod(root+p, fs.FileMode(f.Mode)))
	}
	for p, target := range tr.Symlinks {
		must(os.MkdirAll(filepath.Dir(root+p), 0o755))
		must(os.Symlink(target, root+p))
	}
}

func normIDs(s string) string {
	return strings.ReplaceAll(s, fmt.Sprintf("uid %d gid %d", os.Getuid(), os.Getgid()), "uid UID gid GID")
}

func eq(t *testing.T, what, got, want string) {
	t.Helper()
	if got == want {
		return
	}
	gl, wl := strings.Split(got, "\n"), strings.Split(want, "\n")
	for i := 0; i < len(gl) || i < len(wl); i++ {
		var g, w string
		if i < len(gl) {
			g = gl[i]
		}
		if i < len(wl) {
			w = wl[i]
		}
		if g != w {
			t.Errorf("%s: first difference at line %d:\n got: %q\nwant: %q", what, i+1, g, w)
			return
		}
	}
	t.Errorf("%s differs", what)
}

func scenarioSys(t *testing.T, sc pyScenario, now time.Time) *Sys {
	root := filepath.Join(t.TempDir(), "root")
	buildTree(t, root, sc.Tree)
	which := map[string]bool{}
	for _, w := range sc.Which {
		which[w] = true
	}
	return &Sys{
		Run: fakeRun(sc.Run, nil),
		Which: func(n string) (string, bool) {
			if which[n] {
				return "/usr/bin/" + n, true
			}
			return "", false
		},
		LookupEnv: func(k string) (string, bool) {
			v, ok := sc.Env[k]
			return v, ok
		},
		Now:            func() time.Time { return now },
		Loc:            time.UTC,
		Root:           root,
		Home:           "/home/u",
		Uid:            sc.UID,
		Euid:           sc.UID,
		LookupUserHome: func(int) (string, bool) { return "", false },
		Kernel:         func() string { return sc.Kernel },
		RuntimeVersion: sc.Python,
		LibVersions: func() []KV {
			var out []KV
			for _, l := range sc.Libs {
				out = append(out, KV{l[0], l[1]})
			}
			return out
		},
		Version:           sc.Version,
		ModulePath:        sc.ModulePath,
		UsbMonitorBackend: "polling",
		General:           func() map[string]any { return sc.General },
		ScreenCastPortal:  func() bool { return sc.Portal },
		ExpectedPIDs:      func() []int { return sc.ExpectedPIDs },
	}
}

func TestScenarios(t *testing.T) {
	p := load(t)
	now := parseNow(t, p.Now)
	for _, sc := range p.Scenarios {
		t.Run(sc.Name, func(t *testing.T) {
			s := scenarioSys(t, sc, now)
			snap := s.CollectLiveSnapshot()
			want := sc.Out.Snapshot
			eq(t, "snapshot.taken_at", snap.TakenAt, want.TakenAt)
			eq(t, "snapshot.playing", snap.Playing, want.Playing)
			eq(t, "snapshot.routing_log", snap.RoutingLog, want.RoutingLog)
			eq(t, "report", normIDs(s.FormatBugReport("", nil)), sc.Out.Report)
			eq(t, "report_tb_live", normIDs(s.FormatBugReport(pyTraceback, snap)), sc.Out.ReportTbLive)
			eq(t, "short", normIDs(s.FormatBugReportShort("", "", nil)), sc.Out.Short)
			attach := "/home/u/.cache/arctis-sound-manager/reports/bug-report-20261207-140309.md"
			eq(t, "short_full", normIDs(s.FormatBugReportShort(pyTraceback, attach, snap)), sc.Out.ShortFull)
			eq(t, "usb_access_direct", normIDs(s.UsbAccess(
				[]string{"/etc/udev/rules.d/91-steelseries-arctis.rules", "/nope.rules"}, SysUSB, DevUSB)), sc.Out.UsbAccessDirect)
			eq(t, "usb_access_info", normIDs(s.UsbAccessInfo(SysUSB)), sc.Out.UsbAccessInfo)
			path, err := s.WriteFullReportToFile("", snap)
			if err != nil {
				t.Fatal(err)
			}
			eq(t, "written_path", path, sc.Out.WrittenPath)
			b, err := os.ReadFile(s.Root + path)
			if err != nil {
				t.Fatal(err)
			}
			eq(t, "written", normIDs(string(b)), sc.Out.Written)
		})
	}
}

func TestGraphs(t *testing.T) {
	for i, g := range load(t).Graphs {
		var objs []any
		if g.PwDump != nil {
			objs = ParsePwDump(*g.PwDump)
			if objs == nil {
				t.Fatalf("case %d: unparsed", i)
			}
		}
		eq(t, fmt.Sprintf("graph %d", i), AudioGraph(objs), g.Graph)
		eq(t, fmt.Sprintf("clients %d", i), PwClients(objs), g.Clients)
		if g.Arctis != nil {
			eq(t, fmt.Sprintf("arctis %d", i), ArctisNodes(objs), *g.Arctis)
		}
	}
}

func TestURLsAndRouting(t *testing.T) {
	p := load(t)
	for _, c := range p.URLs {
		body := ""
		if c.Body != nil {
			body = *c.Body
		}
		eq(t, "url "+c.Title, GithubIssueURL(c.Title, body), c.URL)
	}
	for i, c := range p.Routing {
		eq(t, fmt.Sprintf("routing %d", i), FilterRoutingLog(c.Text, 50), c.Out)
	}
}

func TestGhCli(t *testing.T) {
	p := load(t)
	path := "/home/u/.cache/arctis-sound-manager/reports/bug-report-20261207-140309.md"
	for _, c := range p.Gh {
		var events [][]string
		s := &Sys{Run: fakeRun(c.Run, &events)}
		got := s.SubmitViaGhCli("Bug report", "## What happened\nbad\n\n## Environment", path, "")
		want := ""
		if c.Result != nil {
			want = *c.Result
		}
		if got != want {
			t.Errorf("%s: result %q, want %q", c.Name, got, want)
		}
		if !reflect.DeepEqual(events, c.Events) {
			t.Errorf("%s: argv\n got %q\nwant %q", c.Name, events, c.Events)
		}
	}
	for i, c := range p.GhReady {
		s := &Sys{Run: fakeRun(c.Run, nil)}
		if got := s.IsGhCliReady(); got != c.Result {
			t.Errorf("gh ready %d: %v, want %v", i, got, c.Result)
		}
	}
}

func TestCrashFile(t *testing.T) {
	p := load(t)
	for _, c := range p.CrashWrites {
		s := &Sys{Now: func() time.Time { return parseNow(t, c.Now) }, Loc: time.UTC, Version: c.Version,
			Root: t.TempDir(), Home: "/home/u"}
		eq(t, "crash json", s.CrashReportJSON(c.Traceback, c.Source), c.File)
		s.WriteCrashReport(c.Traceback, c.Source)
		b, err := os.ReadFile(s.Root + s.CrashReportFile())
		if err != nil {
			t.Fatal(err)
		}
		eq(t, "crash file", string(b), c.File)
	}
	for i, c := range p.CrashReads {
		s := &Sys{Version: c.Running, Root: t.TempDir(), Home: "/home/u"}
		f := s.Root + s.CrashReportFile()
		if c.Content != nil {
			if err := os.MkdirAll(filepath.Dir(f), 0o755); err != nil {
				t.Fatal(err)
			}
			if err := os.WriteFile(f, []byte(*c.Content), 0o644); err != nil {
				t.Fatal(err)
			}
		}
		var got any
		if r := s.ReadCrashReport(); r != nil {
			b, _ := json.Marshal(ToGo(r))
			_ = json.Unmarshal(b, &got)
		}
		if !reflect.DeepEqual(got, c.Result) {
			t.Errorf("crash read %d (%q, running %q): %v, want %v", i, ptr(c.Content), c.Running, got, c.Result)
		}
		_, err := os.Stat(f)
		if (err == nil) != c.ExistsAfter {
			t.Errorf("crash read %d: file exists=%v, want %v", i, err == nil, c.ExistsAfter)
		}
	}
}

func ptr(s *string) string {
	if s == nil {
		return "<none>"
	}
	return *s
}

func TestHelpers(t *testing.T) {
	for _, c := range []struct {
		mode uint32
		want string
	}{
		{syscall.S_IFCHR | 0o664, "crw-rw-r--"},
		{syscall.S_IFDIR | 0o755 | syscall.S_ISVTX, "drwxr-xr-t"},
		{syscall.S_IFREG | 0o4755, "-rwsr-xr-x"},
		{syscall.S_IFREG | 0o2644, "-rw-r-Sr--"},
	} {
		if got := filemode(c.mode); got != c.want {
			t.Errorf("filemode(%o) = %q, want %q", c.mode, got, c.want)
		}
	}
	if got := UsagePageOfDescriptor([]byte{0x06, 0x00, 0xff}); got != 0xff00 {
		t.Errorf("usage page %x", got)
	}
}
