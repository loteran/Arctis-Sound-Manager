package server

import (
	"encoding/json"
	"fmt"
	"os"
	"strconv"
	"sync"
	"time"

	"github.com/loteran/arctis-sound-manager/go/internal/sysdeps"
	"github.com/loteran/arctis-sound-manager/go/internal/udevcheck"
	"github.com/loteran/arctis-sound-manager/go/internal/version"
)

// The SystemDepsDialog backend (gui/system_deps_dialog.py): the checks,
// the rows, the install actions and the skip marker. Installs run as a
// session driven here (sysdeps.Driver: pkexec / sudo -n / distrobox-host-exec
// batches, pacman mirror retry, un-elevated user commands); every process
// is a StartJob job whose output the page streams with settings.job.poll.

var sysdepsSt struct {
	mu        sync.Mutex
	sys       *sysdeps.System
	hostID    string
	hostIDSet bool
	results   []sysdeps.CheckResult
	sessions  map[string]*sysdepsSession
	seq       int
}

// sysdepsSession is one install action as the page sees it.
type sysdepsSession struct {
	mu        sync.Mutex
	ID        string        `json:"id"`
	Status    []sysdeps.Msg `json:"status"`
	StatusSeq int           `json:"status_seq"`
	Busy      bool          `json:"busy"`
	Jobs      []string      `json:"jobs"`
	Done      bool          `json:"done"`
	Refresh   bool          `json:"refresh"`
}

// newSysdeps is sysdeps.New with the udev check answered in Go.
func newSysdeps(s *Server) *sysdeps.System {
	sy := sysdeps.New(s.Log)
	sy.UdevRulesValid = udevcheck.Valid
	return sy
}

func sysdepsSystem(s *Server) *sysdeps.System {
	if sysdepsSt.sys == nil {
		sysdepsSt.sys = sysdeps.New(s.Log)
		sysdepsSt.sys.UdevRulesValid = udevcheck.Valid
	}
	return sysdepsSt.sys
}

func sysdepsSkipMarker() string {
	home, _ := os.UserHomeDir()
	return sysdeps.SkipMarkerPath(home)
}

// sysdepsUserCmdTimeout is _UserCmdsWorker's subprocess.run timeout.
const sysdepsUserCmdTimeout = 120 * time.Second

func (ss *sysdepsSession) snapshot() map[string]any {
	ss.mu.Lock()
	defer ss.mu.Unlock()
	return map[string]any{
		"id": ss.ID, "status": ss.Status, "status_seq": ss.StatusSeq, "busy": ss.Busy,
		"jobs": append([]string{}, ss.Jobs...), "done": ss.Done, "refresh": ss.Refresh,
	}
}

func (ss *sysdepsSession) addJob(j *Job) {
	ss.mu.Lock()
	ss.Jobs = append(ss.Jobs, j.ID)
	ss.mu.Unlock()
}

func sysdepsDriver(s *Server, ss *sysdepsSession, hostID string) *sysdeps.Driver {
	return &sysdeps.Driver{
		// A System of its own: the shared one may be re-checking meanwhile.
		S:            newSysdeps(s),
		HostDistroID: hostID,
		Status: func(m []sysdeps.Msg) {
			ss.mu.Lock()
			ss.Status, ss.StatusSeq = m, ss.StatusSeq+1
			ss.mu.Unlock()
		},
		Busy: func(b bool) {
			ss.mu.Lock()
			ss.Busy = b
			ss.mu.Unlock()
		},
		Elevate: func(argv []string) (string, int) {
			j := StartJob(argv, nil)
			ss.addJob(j)
			return j.Wait()
		},
		User: func(cmds [][]string) {
			for _, argv := range cmds {
				j := StartJob(argv, nil)
				ss.addJob(j)
				done := make(chan struct{})
				go func() { j.Wait(); close(done) }()
				select {
				case <-done:
				case <-time.After(sysdepsUserCmdTimeout):
					s.Log.Warn("user command timed out", "argv", argv)
					j.Kill()
					<-done
				}
			}
		},
		Refresh: func() {
			ss.mu.Lock()
			ss.Refresh = true
			ss.mu.Unlock()
		},
	}
}

func init() {
	// sysdeps.should_show → bool (should_show_dialog: skip marker for this
	// version, else any BLOCKING/DEGRADED check failing).
	Handle("sysdeps.should_show", func(s *Server, _ json.RawMessage) (any, error) {
		sysdepsSt.mu.Lock()
		defer sysdepsSt.mu.Unlock()
		sys := sysdepsSystem(s)
		sys.ResetHostLadspaCache()
		return sys.ShouldShowDialog(sysdepsSkipMarker(), version.Version), nil
	})
	// sysdeps.check {open} → sysdeps.View (SystemDepsDialog._refresh). open:
	// the dialog is being opened, so the host distribution is looked up
	// again (it is cached for the life of one dialog).
	Handle("sysdeps.check", func(s *Server, raw json.RawMessage) (any, error) {
		var a struct {
			Open bool `json:"open"`
		}
		if len(raw) > 0 {
			_ = json.Unmarshal(raw, &a)
		}
		sysdepsSt.mu.Lock()
		defer sysdepsSt.mu.Unlock()
		sys := sysdepsSystem(s)
		if a.Open || !sysdepsSt.hostIDSet {
			sysdepsSt.hostID, sysdepsSt.hostIDSet = sys.DialogHostDistro(), true
		}
		view, results := sys.Refresh(sysdepsSt.hostID)
		sysdepsSt.results = results
		return view, nil
	})
	// sysdeps.install {name} | {all: true} → {id}: _install_one (the row
	// named) or _install_all (over the last check's results), run in the
	// background; follow it with sysdeps.install.poll.
	Handle("sysdeps.install", func(s *Server, raw json.RawMessage) (any, error) {
		var a struct {
			Name string `json:"name"`
			All  bool   `json:"all"`
		}
		if err := json.Unmarshal(raw, &a); err != nil {
			return nil, err
		}
		sysdepsSt.mu.Lock()
		sys := sysdepsSystem(s)
		if sysdepsSt.results == nil {
			sysdepsSt.results = sys.RunAllChecks()
		}
		results := append([]sysdeps.CheckResult(nil), sysdepsSt.results...)
		hostID := sysdepsSt.hostID
		if !sysdepsSt.hostIDSet {
			hostID = sys.DialogHostDistro()
		}
		var target *sysdeps.CheckResult
		if !a.All {
			for i := range results {
				if results[i].Name() == a.Name {
					target = &results[i]
					break
				}
			}
			if target == nil {
				sysdepsSt.mu.Unlock()
				return nil, fmt.Errorf("sysdeps.install: no check %q", a.Name)
			}
		}
		if sysdepsSt.sessions == nil {
			sysdepsSt.sessions = map[string]*sysdepsSession{}
		}
		sysdepsSt.seq++
		ss := &sysdepsSession{ID: strconv.Itoa(sysdepsSt.seq), Jobs: []string{}}
		sysdepsSt.sessions[ss.ID] = ss
		sysdepsSt.mu.Unlock()

		d := sysdepsDriver(s, ss, hostID)
		go func() {
			defer func() {
				if r := recover(); r != nil {
					s.Log.Error("sysdeps install crashed", "err", r)
				}
				ss.mu.Lock()
				ss.Done = true
				ss.mu.Unlock()
			}()
			if a.All {
				d.InstallAll(results)
			} else {
				d.InstallOne(*target)
			}
		}()
		return map[string]any{"id": ss.ID}, nil
	})
	// sysdeps.install.poll {id} → {status, status_seq, busy, jobs, done,
	// refresh}: status is a list of {key,args,count}|{text} parts joined by
	// a space; jobs are the StartJob ids in order (settings.job.poll).
	Handle("sysdeps.install.poll", func(s *Server, raw json.RawMessage) (any, error) {
		var a struct {
			ID string `json:"id"`
		}
		if err := json.Unmarshal(raw, &a); err != nil {
			return nil, err
		}
		sysdepsSt.mu.Lock()
		ss := sysdepsSt.sessions[a.ID]
		sysdepsSt.mu.Unlock()
		if ss == nil {
			return nil, fmt.Errorf("no sysdeps install %q", a.ID)
		}
		return ss.snapshot(), nil
	})
	// sysdeps.skip → write ~/.config/arctis_manager/.skip_deps_check with
	// this version ("skip until ASM is upgraded").
	Handle("sysdeps.skip", func(s *Server, _ json.RawMessage) (any, error) {
		p := sysdepsSkipMarker()
		if err := sysdeps.WriteSkipMarker(p, version.Version); err != nil {
			s.Log.Warn("Could not write skip marker", "path", p, "err", err)
			return false, nil
		}
		return true, nil
	})
}
