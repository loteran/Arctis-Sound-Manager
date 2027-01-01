package clips

import (
	"bytes"
	"context"
	"errors"
	"os"
	"os/exec"
	"syscall"
	"time"
)

// Result is a finished command (subprocess.run with capture_output).
type Result struct {
	Code   int
	Stdout []byte
	Stderr []byte
}

// Which is shutil.which: the resolved path, or "". A variable for tests.
var Which = func(name string) string {
	p, err := exec.LookPath(name)
	if err != nil {
		return ""
	}
	return p
}

// Run runs argv with a timeout in seconds (0: none). The error is what
// subprocess.run would raise: not started, or timed out.
var Run = func(timeoutS float64, argv ...string) (Result, error) {
	ctx := context.Background()
	if timeoutS > 0 {
		var cancel context.CancelFunc
		ctx, cancel = context.WithTimeout(ctx, time.Duration(timeoutS*float64(time.Second)))
		defer cancel()
	}
	cmd := exec.CommandContext(ctx, argv[0], argv[1:]...)
	var out, errb bytes.Buffer
	cmd.Stdout, cmd.Stderr = &out, &errb
	err := cmd.Run()
	if ctx.Err() != nil {
		return Result{}, ctx.Err()
	}
	var ee *exec.ExitError
	if errors.As(err, &ee) {
		return Result{Code: ee.ExitCode(), Stdout: out.Bytes(), Stderr: errb.Bytes()}, nil
	}
	if err != nil {
		return Result{}, err
	}
	return Result{Stdout: out.Bytes(), Stderr: errb.Bytes()}, nil
}

// Spawn is subprocess.Popen(argv, stdout/stderr=DEVNULL), optionally in a
// new session; fire and forget (the child is reaped in the background).
var Spawn = func(newSession bool, argv ...string) error {
	cmd := exec.Command(argv[0], argv[1:]...)
	cmd.Stdin, cmd.Stdout, cmd.Stderr = nil, nil, nil
	if newSession {
		cmd.SysProcAttr = &syscall.SysProcAttr{Setsid: true}
	}
	if err := cmd.Start(); err != nil {
		return err
	}
	go cmd.Wait()
	return nil
}

func fileSize(p string) int64 {
	st, err := os.Stat(p)
	if err != nil {
		return -1
	}
	return st.Size()
}

func closeFD(fd int) error { return syscall.Close(fd) }
