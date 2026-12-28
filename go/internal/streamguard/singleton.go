package streamguard

import (
	"bytes"
	"os"
	"path/filepath"
	"strconv"

	"github.com/loteran/arctis-sound-manager/go/internal/pyfmt"
)

// Port of singleton.py, shared by both services (the Python module exists
// precisely so the two cannot drift apart).

// ProcRoot is singleton._PROC_ROOT.
const ProcRoot = "/proc"

// IsRunning is singleton.is_running: pid's /proc cmdline names one of
// exeNames. An unreadable entry is "not ours".
func IsRunning(procRoot string, pid int, exeNames []string) (string, bool) {
	b, err := os.ReadFile(filepath.Join(procRoot, strconv.Itoa(pid), "cmdline"))
	if err != nil {
		return "", false
	}
	for _, n := range exeNames {
		if bytes.Contains(b, []byte(n)) {
			return n, true
		}
	}
	return "", false
}

// AcquireSingleton is singleton.acquire: claim pidFile for pid. false means
// another instance (its cmdline naming one of exeNames) holds it. An error
// is the Python's uncaught exception (pid file not writable).
//
// The Python matches one name; the Go binaries may be installed under their
// own name as well, so the caller passes every name an instance can run as.
func AcquireSingleton(pidFile string, exeNames []string, procRoot string, pid int, log *Logger) (bool, error) {
	if _, err := os.Stat(pidFile); err == nil {
		if b, err := os.ReadFile(pidFile); err == nil {
			if old, ok := pyfmt.Int(string(b)); ok && old != pid {
				if name, running := IsRunning(procRoot, old, exeNames); running {
					log.Warningf("Another %s instance (PID %d) is already running — exiting.", name, old)
					return false, nil
				}
			}
		}
	}
	if err := os.MkdirAll(filepath.Dir(pidFile), 0o777); err != nil {
		return false, err
	}
	return true, os.WriteFile(pidFile, []byte(strconv.Itoa(pid)), 0o666)
}

// ReleaseSingleton is singleton.release. Never fails.
func ReleaseSingleton(pidFile string) { _ = os.Remove(pidFile) }
