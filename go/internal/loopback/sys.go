package loopback

import (
	"errors"
	"io/fs"
	"os"
	"os/exec"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"time"

	"golang.org/x/sys/unix"
)

// Everything this package does to the outside world goes through the
// interfaces below, so tests (and the parity harness) never spawn, signal or
// read a real process. DefaultDeps wires the real implementations.

// Env is the process environment and the host filesystem as
// loopback_manager.py sees it (os.environ, os.getuid, os.getpid,
// os.path.exists, os.path.realpath).
type Env interface {
	LookupEnv(key string) (string, bool)
	Environ() []string // "K=V" entries, os.environ order
	Getuid() int
	Getpid() int
	Exists(path string) bool              // os.path.exists (follows symlinks, never errors)
	Realpath(path string) (string, error) // os.path.realpath(path) (non-strict)
}

// ProcFS is the /proc tree. pid is the decimal pid as Python's str(int(entry)).
type ProcFS interface {
	List() ([]string, error)            // os.listdir(_PROC_ROOT)
	Cmdline(pid string) ([]byte, error) // raw /proc/<pid>/cmdline
	ExeLink(pid string) (string, error) // os.readlink(/proc/<pid>/exe)
	OwnerUID(pid string) (int, error)   // os.stat(/proc/<pid>).st_uid
}

// Clock is time.monotonic + time.sleep. Now is CLOCK_MONOTONIC (like Python's
// time.monotonic), so a debounce against a zero "last" behaves identically
// shortly after boot.
type Clock interface {
	Now() time.Duration
	Sleep(d time.Duration)
}

// Process is the subset of subprocess.Popen the manager uses.
type Process interface {
	Pid() int
	// Poll reports whether the process has exited (Popen.poll() is not None).
	Poll() bool
	ReturnCode() (int, bool)
	Terminate() error // SIGTERM; nil if already reaped
	Kill() error      // SIGKILL; nil if already reaped
	// Wait waits up to timeout; false = subprocess.TimeoutExpired.
	Wait(timeout time.Duration) bool
}

// Spawner starts pw-loopback. env == nil means "inherit the parent
// environment" (Popen(env=None)).
type Spawner func(argv []string, env []string) (Process, error)

// Signaler is os.kill.
type Signaler func(pid int, sig syscall.Signal) error

// Deps bundles the injectable side effects.
type Deps struct {
	Env    Env
	Proc   ProcFS
	Clock  Clock
	Spawn  Spawner
	Signal Signaler
	// Exe returns the pw-loopback executable (_pw_loopback_exe, cached).
	Exe func() string
}

// DefaultDeps returns the real OS implementations, with /proc at "/proc".
func DefaultDeps() Deps {
	env := OSEnv{}
	var once sync.Once
	var exe string
	return Deps{
		Env:    env,
		Proc:   DirProcFS{Root: "/proc"},
		Clock:  MonotonicClock{},
		Spawn:  ExecSpawn,
		Signal: func(pid int, sig syscall.Signal) error { return syscall.Kill(pid, sig) },
		Exe: func() string {
			once.Do(func() { exe = ResolveExe(env) })
			return exe
		},
	}
}

// ResolveExe is `shutil.which("pw-loopback") or "pw-loopback"`.
func ResolveExe(env Env) string {
	var path *string
	if p, ok := env.LookupEnv("PATH"); ok {
		path = &p
	}
	if w, ok := Which("pw-loopback", path); ok {
		return w
	}
	return "pw-loopback"
}

// ── real implementations ─────────────────────────────────────────────────────

// OSEnv is the real process environment / filesystem.
type OSEnv struct{}

func (OSEnv) LookupEnv(k string) (string, bool) { return os.LookupEnv(k) }
func (OSEnv) Environ() []string                 { return os.Environ() }
func (OSEnv) Getuid() int                       { return os.Getuid() }
func (OSEnv) Getpid() int                       { return os.Getpid() }
func (OSEnv) Exists(p string) bool              { _, err := os.Stat(p); return err == nil }
func (OSEnv) Realpath(p string) (string, error) { return Realpath(p) }

// DirProcFS reads a /proc-shaped directory tree.
type DirProcFS struct{ Root string }

func (d DirProcFS) List() ([]string, error) {
	f, err := os.Open(d.Root)
	if err != nil {
		return nil, err
	}
	defer f.Close()
	return f.Readdirnames(-1)
}
func (d DirProcFS) Cmdline(pid string) ([]byte, error) {
	return os.ReadFile(pyJoin(pyJoin(d.Root, pid), "cmdline"))
}
func (d DirProcFS) ExeLink(pid string) (string, error) {
	return os.Readlink(pyJoin(pyJoin(d.Root, pid), "exe"))
}
func (d DirProcFS) OwnerUID(pid string) (int, error) {
	var st unix.Stat_t
	if err := unix.Stat(pyJoin(d.Root, pid), &st); err != nil {
		return 0, err
	}
	return int(st.Uid), nil
}

// MonotonicClock is CLOCK_MONOTONIC.
type MonotonicClock struct{}

func (MonotonicClock) Now() time.Duration {
	var ts unix.Timespec
	_ = unix.ClockGettime(unix.CLOCK_MONOTONIC, &ts)
	return time.Duration(ts.Nano())
}
func (MonotonicClock) Sleep(d time.Duration) { time.Sleep(d) }

// ExecSpawn starts argv like subprocess.Popen(argv, env=env, close_fds=False):
// stdio inherited from the daemon (Popen redirects nothing), every other fd
// closed (Go's default; the daemon's fds are all O_CLOEXEC, so this is what
// close_fds=False amounted to anyway).
func ExecSpawn(argv []string, env []string) (Process, error) {
	if len(argv) == 0 {
		return nil, errors.New("empty argv")
	}
	path := argv[0]
	if !strings.Contains(path, "/") {
		// Popen searches PATH of the child env when one is given.
		lp, err := lookPathIn(path, env)
		if err != nil {
			return nil, err
		}
		path = lp
	}
	cmd := &exec.Cmd{Path: path, Args: argv, Env: env,
		Stdin: os.Stdin, Stdout: os.Stdout, Stderr: os.Stderr}
	if err := cmd.Start(); err != nil {
		return nil, err
	}
	p := &execProc{cmd: cmd, done: make(chan struct{})}
	go func() {
		_ = cmd.Wait()
		p.rc = cmd.ProcessState.ExitCode()
		if ws, ok := cmd.ProcessState.Sys().(syscall.WaitStatus); ok && ws.Signaled() {
			p.rc = -int(ws.Signal()) // Popen.returncode convention
		}
		close(p.done)
	}()
	return p, nil
}

func lookPathIn(name string, env []string) (string, error) {
	var path *string
	if env != nil {
		for _, kv := range env {
			if strings.HasPrefix(kv, "PATH=") {
				v := kv[5:]
				path = &v
			}
		}
	} else if v, ok := os.LookupEnv("PATH"); ok {
		path = &v
	}
	if w, ok := Which(name, path); ok {
		return w, nil
	}
	return "", &fs.PathError{Op: "exec", Path: name, Err: syscall.ENOENT}
}

type execProc struct {
	cmd  *exec.Cmd
	done chan struct{}
	rc   int
}

func (p *execProc) Pid() int { return p.cmd.Process.Pid }
func (p *execProc) Poll() bool {
	select {
	case <-p.done:
		return true
	default:
		return false
	}
}
func (p *execProc) ReturnCode() (int, bool) {
	if p.Poll() {
		return p.rc, true
	}
	return 0, false
}
func (p *execProc) signal(s syscall.Signal) error {
	if p.Poll() {
		return nil
	}
	err := p.cmd.Process.Signal(s)
	if errors.Is(err, os.ErrProcessDone) {
		return nil
	}
	return err
}
func (p *execProc) Terminate() error { return p.signal(syscall.SIGTERM) }
func (p *execProc) Kill() error      { return p.signal(syscall.SIGKILL) }
func (p *execProc) Wait(timeout time.Duration) bool {
	t := time.NewTimer(timeout)
	defer t.Stop()
	select {
	case <-p.done:
		return true
	case <-t.C:
		return false
	}
}

// ── Python path semantics ────────────────────────────────────────────────────

// pyJoin is posixpath.join(a, b).
func pyJoin(a, b string) string {
	if strings.HasPrefix(b, "/") {
		return b
	}
	if a == "" || strings.HasSuffix(a, "/") {
		return a + b
	}
	return a + "/" + b
}

// pyDirname is posixpath.dirname.
func pyDirname(p string) string {
	i := strings.LastIndex(p, "/") + 1
	head := p[:i]
	if head != "" && head != strings.Repeat("/", len(head)) {
		head = strings.TrimRight(head, "/")
	}
	return head
}

// pyBasename is posixpath.basename.
func pyBasename(p string) string { return p[strings.LastIndex(p, "/")+1:] }

// Which ports shutil.which(cmd) (Python 3.14, POSIX, mode F_OK|X_OK). path
// nil means "PATH unset" (falls back to confstr CS_PATH = /bin:/usr/bin).
func Which(cmd string, path *string) (string, bool) {
	var dirs []string
	if d := pyDirname(cmd); strings.Contains(cmd, "/") && d != "" {
		dirs = []string{d}
		cmd = pyBasename(cmd)
	} else {
		cmd = pyBasename(cmd)
		p := "/bin:/usr/bin"
		if path != nil {
			p = *path
		}
		if p == "" {
			return "", false
		}
		dirs = strings.Split(p, ":")
	}
	seen := map[string]bool{}
	for _, d := range dirs {
		if seen[d] {
			continue
		}
		seen[d] = true
		name := pyJoin(d, cmd)
		if accessCheck(name) {
			return name, true
		}
	}
	return "", false
}

func accessCheck(fn string) bool {
	st, err := os.Stat(fn)
	if err != nil {
		return false
	}
	if unix.Access(fn, unix.X_OK) != nil {
		return false
	}
	return !st.IsDir()
}

// Realpath ports posixpath.realpath(filename, strict=False) (Python 3.14):
// symlinks resolved component by component, missing components and other
// OSErrors kept verbatim, loops left unresolved.
func Realpath(filename string) (string, error) {
	rest := reverse(strings.Split(filename, "/"))
	// nil entries are the "resolved symlink" markers.
	type part struct {
		s      string
		marker bool
	}
	stack := make([]part, len(rest))
	for i, s := range rest {
		stack[i] = part{s: s}
	}
	partCount := len(stack)
	var path string
	if strings.HasPrefix(filename, "/") {
		path = "/"
	} else {
		wd, err := os.Getwd()
		if err != nil {
			return "", err
		}
		path = wd
	}
	type seenVal struct {
		v  string
		ok bool
	}
	seen := map[string]seenVal{}
	pop := func() part {
		p := stack[len(stack)-1]
		stack = stack[:len(stack)-1]
		return p
	}
	for partCount > 0 {
		name := pop()
		if name.marker {
			k := pop()
			seen[k.s] = seenVal{path, true}
			continue
		}
		partCount--
		if name.s == "" || name.s == "." {
			continue
		}
		if name.s == ".." {
			path = path[:strings.LastIndex(path, "/")]
			if path == "" {
				path = "/"
			}
			continue
		}
		var newpath string
		if path == "/" {
			newpath = path + name.s
		} else {
			newpath = path + "/" + name.s
		}
		fi, err := os.Lstat(newpath)
		if err != nil {
			path = newpath
			continue
		}
		if fi.Mode()&os.ModeSymlink == 0 {
			path = newpath
			continue
		}
		if sv, in := seen[newpath]; in {
			if sv.ok {
				path = sv.v
				continue
			}
			path = newpath // loop
			continue
		}
		target, err := os.Readlink(newpath)
		if err != nil {
			path = newpath
			continue
		}
		if strings.HasPrefix(target, "/") {
			path = "/"
		}
		seen[newpath] = seenVal{}
		stack = append(stack, part{s: newpath}, part{marker: true})
		tp := reverse(strings.Split(target, "/"))
		for _, s := range tp {
			stack = append(stack, part{s: s})
		}
		partCount += len(tp)
	}
	return path, nil
}

func reverse(s []string) []string {
	out := make([]string, len(s))
	for i, v := range s {
		out[len(s)-1-i] = v
	}
	return out
}

// pyIsDigit is str.isdigit restricted to what /proc can contain (ASCII).
// Python also accepts other Unicode digits; /proc entry names never have them.
func pyIsDigit(s string) bool {
	if s == "" {
		return false
	}
	for i := 0; i < len(s); i++ {
		if s[i] < '0' || s[i] > '9' {
			return false
		}
	}
	return true
}

// pidString is str(int(entry)).
func pidString(entry string) (int, string, bool) {
	n, err := strconv.Atoi(entry)
	if err != nil {
		return 0, "", false
	}
	return n, strconv.Itoa(n), true
}
