package server

import (
	"bytes"
	"encoding/json"
	"fmt"
	"io"
	"os"
	"os/exec"
	"strconv"
	"sync"
	"sync/atomic"
	"syscall"
)

// Jobs: a long-running subprocess (asm-setup, pkexec installs, ...) whose
// merged stdout/stderr the page reads as it arrives (QProcess with
// MergedChannels). Handlers start one with StartJob and return its id; the
// page polls "settings.job.poll" {id, offset}.

// Job is one running (or finished) subprocess.
type Job struct {
	ID   string
	mu   sync.Mutex
	out  bytes.Buffer
	done bool
	code int
	// Err is set when the process could not be started (QProcess
	// errorOccurred / FailedToStart).
	err    string
	cmd    *exec.Cmd
	doneCh chan struct{}
}

var (
	jobsMu sync.Mutex
	jobs   = map[string]*Job{}
	jobSeq atomic.Int64
)

type jobWriter struct{ j *Job }

func (w jobWriter) Write(p []byte) (int, error) {
	w.j.mu.Lock()
	defer w.j.mu.Unlock()
	return w.j.out.Write(p)
}

// StartJob runs argv with env appended to the current environment (nil =
// inherit). The returned job is already registered; a failure to start is
// reported through the job (done, Err set), exactly like QProcess.
func StartJob(argv []string, env []string) *Job {
	j := &Job{ID: strconv.FormatInt(jobSeq.Add(1), 10), doneCh: make(chan struct{})}
	jobsMu.Lock()
	jobs[j.ID] = j
	jobsMu.Unlock()
	if len(argv) == 0 {
		j.finish(-1, "empty command")
		return j
	}
	cmd := exec.Command(argv[0], argv[1:]...)
	if env != nil {
		cmd.Env = append(os.Environ(), env...)
	}
	cmd.Stdout = jobWriter{j}
	cmd.Stderr = jobWriter{j}
	cmd.Stdin = nil
	cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
	j.cmd = cmd
	if err := cmd.Start(); err != nil {
		j.finish(-1, err.Error())
		return j
	}
	go func() {
		err := cmd.Wait()
		code := 0
		if err != nil {
			if ee, ok := err.(*exec.ExitError); ok {
				code = ee.ExitCode()
			} else {
				code = -1
			}
		}
		j.finish(code, "")
	}()
	return j
}

// FinishedJob registers a job that is already over (output, exit code): for
// a step that has nothing to run but must answer like one.
func FinishedJob(output string, code int) *Job {
	j := &Job{ID: strconv.FormatInt(jobSeq.Add(1), 10), doneCh: make(chan struct{})}
	j.out.WriteString(output)
	j.done, j.code = true, code
	close(j.doneCh)
	jobsMu.Lock()
	jobs[j.ID] = j
	jobsMu.Unlock()
	return j
}

func (j *Job) finish(code int, err string) {
	j.mu.Lock()
	defer j.mu.Unlock()
	if !j.done {
		j.done, j.code, j.err = true, code, err
		close(j.doneCh)
	}
}

// Wait blocks until the job is over and returns its output and exit code.
func (j *Job) Wait() (string, int) {
	<-j.doneCh
	j.mu.Lock()
	defer j.mu.Unlock()
	return j.out.String(), j.code
}

// Kill stops a running job (its whole process group).
func (j *Job) Kill() {
	if j.cmd != nil && j.cmd.Process != nil {
		_ = syscall.Kill(-j.cmd.Process.Pid, syscall.SIGTERM)
	}
}

// JobState is what a poll returns: output from offset on, and whether the
// process has ended (with its exit code, or the error that kept it from
// starting).
type JobState struct {
	ID     string `json:"id"`
	Output string `json:"output"`
	Offset int    `json:"offset"`
	Done   bool   `json:"done"`
	Code   int    `json:"code"`
	Error  string `json:"error,omitempty"`
}

// State is the job seen from offset.
func (j *Job) State(offset int) JobState {
	j.mu.Lock()
	defer j.mu.Unlock()
	b := j.out.Bytes()
	if offset < 0 || offset > len(b) {
		offset = len(b)
	}
	return JobState{ID: j.ID, Output: string(b[offset:]), Offset: len(b), Done: j.done, Code: j.code, Error: j.err}
}

// GetJob looks a job up by id.
func GetJob(id string) *Job {
	jobsMu.Lock()
	defer jobsMu.Unlock()
	return jobs[id]
}

func init() {
	// settings.job.poll {id, offset} → JobState.
	Handle("settings.job.poll", func(s *Server, raw json.RawMessage) (any, error) {
		var a struct {
			ID     string `json:"id"`
			Offset int    `json:"offset"`
		}
		if err := json.Unmarshal(raw, &a); err != nil {
			return nil, err
		}
		j := GetJob(a.ID)
		if j == nil {
			return nil, fmt.Errorf("no job %q", a.ID)
		}
		return j.State(a.Offset), nil
	})
	// settings.job.kill {id}
	Handle("settings.job.kill", func(s *Server, raw json.RawMessage) (any, error) {
		var a struct {
			ID string `json:"id"`
		}
		if err := json.Unmarshal(raw, &a); err != nil {
			return nil, err
		}
		if j := GetJob(a.ID); j != nil {
			j.Kill()
		}
		return true, nil
	})
}

var _ io.Writer = jobWriter{}
