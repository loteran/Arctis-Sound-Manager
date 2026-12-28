package loopback

import (
	"errors"
	"log/slog"
	"strings"
	"syscall"
	"time"
	"unicode/utf8"
)

// TerminateTimeout is _TERMINATE_TIMEOUT: SIGTERM → wait this long → SIGKILL.
const TerminateTimeout = 2 * time.Second

// orphanPollInterval is the time.sleep(0.05) of _terminate_orphan_pid.
const orphanPollInterval = 50 * time.Millisecond

// Orphan is one (pid, node_name) pair from the /proc sweep.
type Orphan struct {
	Pid  int    `json:"pid"`
	Name string `json:"name"`
}

// decodeReplace is bytes.decode("utf-8", errors="replace"): every maximal
// invalid subpart becomes one U+FFFD (CPython's rule, which differs from
// strings.ToValidUTF8 and from per-byte replacement).
func decodeReplace(b []byte) string {
	var sb strings.Builder
	for i := 0; i < len(b); {
		c := b[i]
		if c < 0x80 {
			sb.WriteByte(c)
			i++
			continue
		}
		need, lo, hi := 0, byte(0x80), byte(0xBF)
		switch {
		case c >= 0xC2 && c <= 0xDF:
			need = 1
		case c == 0xE0:
			need, lo = 2, 0xA0
		case c >= 0xE1 && c <= 0xEC, c == 0xEE, c == 0xEF:
			need = 2
		case c == 0xED:
			need, hi = 2, 0x9F
		case c == 0xF0:
			need, lo = 3, 0x90
		case c >= 0xF1 && c <= 0xF3:
			need = 3
		case c == 0xF4:
			need, hi = 3, 0x8F
		default:
			sb.WriteRune(utf8.RuneError)
			i++
			continue
		}
		k := 0
		for k < need && i+1+k < len(b) {
			x := b[i+1+k]
			l, h := byte(0x80), byte(0xBF)
			if k == 0 {
				l, h = lo, hi
			}
			if x < l || x > h {
				break
			}
			k++
		}
		if k == need {
			sb.Write(b[i : i+1+need])
		} else {
			sb.WriteRune(utf8.RuneError)
		}
		i += 1 + k
	}
	return sb.String()
}

// readProcCmdline is _read_proc_cmdline: nil when unreadable or empty.
func readProcCmdline(p ProcFS, pid string) []string {
	raw, err := p.Cmdline(pid)
	if err != nil || len(raw) == 0 {
		return nil
	}
	parts := strings.Split(string(raw), "\x00")
	if len(parts) > 0 && parts[len(parts)-1] == "" {
		parts = parts[:len(parts)-1]
	}
	if len(parts) == 0 {
		return nil
	}
	out := make([]string, len(parts))
	for i, s := range parts {
		out[i] = decodeReplace([]byte(s))
	}
	return out
}

// CaptureNodeName is _capture_node_name: the exact node.name= token of the
// first --capture-props= element that has one ("" , false if none).
func CaptureNodeName(argv []string) (string, bool) {
	const prefix = "--capture-props="
	for _, arg := range argv {
		if !strings.HasPrefix(arg, prefix) {
			continue
		}
		for _, tok := range strings.Split(arg[len(prefix):], " ") {
			if strings.HasPrefix(tok, "node.name=") {
				return tok[len("node.name="):], true
			}
		}
	}
	return "", false
}

// realExeMatches is _real_exe_matches: /proc/<pid>/exe, realpath'd, equals
// realpath(expected).
func realExeMatches(d Deps, pid, expected string) bool {
	real, err := d.Proc.ExeLink(pid)
	if err != nil {
		return false
	}
	a, err := d.Env.Realpath(real)
	if err != nil {
		return false
	}
	b, err := d.Env.Realpath(expected)
	if err != nil {
		return false
	}
	return a == b
}

// procUIDMatchesOurs is _proc_uid_matches_ours.
func procUIDMatchesOurs(d Deps, pid string) bool {
	uid, err := d.Proc.OwnerUID(pid)
	if err != nil {
		return false
	}
	return uid == d.Env.Getuid()
}

// FindOrphans is _find_orphan_pw_loopback_pids: every process that is
// (1) not excluded, (2) has a readable non-empty cmdline whose argv[0] is
// pw-loopback or ends in /pw-loopback, (3) whose /proc/<pid>/exe resolves to
// the real pw-loopback, (4) owned by our uid, and (5) whose capture node.name
// equals captureName. Order follows the /proc listing. Never fails.
func FindOrphans(d Deps, log *slog.Logger, captureName string, exclude map[int]bool) []Orphan {
	entries, err := d.Proc.List()
	if err != nil {
		log.Warn("could not list /proc to scan for orphan loopbacks", "err", err)
		return nil
	}
	var found []Orphan
	for _, entry := range entries {
		if !pyIsDigit(entry) {
			continue
		}
		pid, spid, ok := pidString(entry)
		if !ok || exclude[pid] {
			continue
		}
		argv := readProcCmdline(d.Proc, spid)
		if len(argv) == 0 {
			continue
		}
		exe := argv[0]
		if !(exe == "pw-loopback" || strings.HasSuffix(exe, "/pw-loopback")) {
			continue
		}
		if !realExeMatches(d, spid, d.Exe()) {
			log.Warn("process declares argv[0] pw-loopback but /proc/<pid>/exe does not resolve "+
				"to the real pw-loopback binary — refusing to treat it as ours", "pid", pid, "argv0", exe)
			continue
		}
		if !procUIDMatchesOurs(d, spid) {
			log.Warn("real pw-loopback not owned by our uid — refusing to treat it as ours", "pid", pid)
			continue
		}
		if name, ok := CaptureNodeName(argv); ok && name == captureName {
			found = append(found, Orphan{pid, name})
		}
	}
	return found
}

func isNoProcess(err error) bool { return errors.Is(err, syscall.ESRCH) }
func isPermission(err error) bool {
	return errors.Is(err, syscall.EPERM) || errors.Is(err, syscall.EACCES)
}

// terminateOrphan is _terminate_orphan_pid: SIGTERM, poll kill(pid, 0) every
// 50 ms until TerminateTimeout, re-identify (cmdline node.name + real exe),
// then SIGKILL. Swallows everything except a kill(pid, 0) failure that is
// neither ESRCH nor EPERM/EACCES, which Python lets propagate (returned here).
func terminateOrphan(d Deps, log *slog.Logger, pid int, nodeName string) error {
	if err := d.Signal(pid, syscall.SIGTERM); err != nil {
		if !isNoProcess(err) {
			log.Warn("could not signal orphan loopback", "pid", pid, "node.name", nodeName, "err", err)
		}
		return nil
	}
	deadline := d.Clock.Now() + TerminateTimeout
	for {
		if err := d.Signal(pid, 0); err != nil {
			if isNoProcess(err) || isPermission(err) {
				return nil
			}
			return err
		}
		if d.Clock.Now() >= deadline {
			break
		}
		d.Clock.Sleep(orphanPollInterval)
	}
	spid := itoa(pid)
	argv := readProcCmdline(d.Proc, spid)
	if len(argv) == 0 {
		log.Debug("orphan loopback no longer identifiable — not escalating to SIGKILL", "pid", pid)
		return nil
	}
	if name, ok := CaptureNodeName(argv); !ok || name != nodeName || !realExeMatches(d, spid, d.Exe()) {
		log.Debug("orphan loopback no longer identifiable — not escalating to SIGKILL", "pid", pid)
		return nil
	}
	log.Warn("orphan loopback did not exit after SIGTERM — sending SIGKILL", "pid", pid, "node.name", nodeName)
	_ = d.Signal(pid, syscall.SIGKILL)
	return nil
}
