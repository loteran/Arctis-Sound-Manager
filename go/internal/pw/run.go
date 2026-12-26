// Package pw is ASM's PipeWire/PulseAudio tooling layer, ported from
// pw_utils.py, pactl.py, external_output.py, pw_quirks.py, audio_reconfig.py
// and the sink/source option builders of dbus_service.py.
//
// Pure logic (pw-dump parsing, target choice, sink classification, volume
// maths, conf rendering, option lists) takes its inputs as values. Everything
// that runs a command goes through Tools, whose Runner can be faked: the
// argv each function issues is the same, in the same order, as the Python's
// (pulsectl calls map onto the equivalent `pactl` invocations).
package pw

import (
	"bytes"
	"context"
	"errors"
	"log/slog"
	"os/exec"
	"time"
)

// Cmd is one command invocation.
type Cmd struct {
	Argv    []string
	Stdin   []byte
	Timeout time.Duration
}

// Result is a finished command. A non-zero Code is not an error.
type Result struct {
	Code   int
	Stdout []byte
	Stderr []byte
}

// Runner runs commands. Run returns an error only where Python's subprocess
// would raise: the program could not be started, or it timed out.
type Runner interface {
	Run(c Cmd) (Result, error)
	// LookPath is shutil.which(name) is not None.
	LookPath(name string) bool
}

// ExecRunner runs commands for real. argv[0] is resolved on PATH.
type ExecRunner struct{}

func (ExecRunner) LookPath(name string) bool {
	_, err := exec.LookPath(name)
	return err == nil
}

func (ExecRunner) Run(c Cmd) (Result, error) {
	ctx := context.Background()
	if c.Timeout > 0 {
		var cancel context.CancelFunc
		ctx, cancel = context.WithTimeout(ctx, c.Timeout)
		defer cancel()
	}
	cmd := exec.CommandContext(ctx, c.Argv[0], c.Argv[1:]...)
	var out, errb bytes.Buffer
	cmd.Stdout, cmd.Stderr = &out, &errb
	if c.Stdin != nil {
		cmd.Stdin = bytes.NewReader(c.Stdin)
	}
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

// Clock is time.monotonic / time.sleep / time.time, in seconds.
type Clock interface {
	Monotonic() float64
	Sleep(seconds float64)
	Wall() float64
}

type realClock struct{ start time.Time }

func (c realClock) Monotonic() float64 { return time.Since(c.start).Seconds() + 1e6 }
func (realClock) Sleep(s float64)      { time.Sleep(time.Duration(s * float64(time.Second))) }
func (realClock) Wall() float64        { return float64(time.Now().UnixNano()) / 1e9 }

// RealClock is the system clock.
func RealClock() Clock { return realClock{start: time.Now()} }

// Tools carries the command layer and the module-level state the Python
// keeps between calls (permission-repair debounce, the #181 host-link switch,
// stuck-sink backoff, card-profile attempts, the settings cache).
type Tools struct {
	Run   Runner
	Clock Clock
	Log   *slog.Logger

	// HostExec is container.host_exec() when it is a non-empty prefix
	// (e.g. ["distrobox-host-exec"]); empty outside a container or when the
	// host is unreachable.
	HostExec []string
	// PipewireConfigName is $PIPEWIRE_CONFIG_NAME (handed to host-side
	// pw-link, which does not inherit the environment).
	PipewireConfigName string
	// ConfigDir is ~/.config/arctis_manager (routing_overrides.json,
	// sonar_output_passthrough.json, settings/general_settings.yaml).
	ConfigDir string

	hostLinkWorks    bool
	hostLinkLogged   map[[2]string]bool
	permRepair       map[[2]int64]float64
	permRepairProps  map[string]float64
	positionalSeen   map[[2]string]bool
	resetState       map[string][2]float64 // name -> (last, delay)
	profileAttempts  map[[2]string]bool
	lastProfileCheck float64
	settingCache     settingCache
}

// NewTools returns Tools running real commands on the system clock.
func NewTools(configDir string) *Tools {
	return &Tools{Run: ExecRunner{}, Clock: RealClock(), ConfigDir: configDir}
}

func (t *Tools) log() *slog.Logger {
	if t.Log != nil {
		return t.Log
	}
	return slog.Default()
}

func (t *Tools) run(timeout float64, stdin []byte, argv ...string) (Result, error) {
	return t.Run.Run(Cmd{Argv: argv, Stdin: stdin, Timeout: time.Duration(timeout * float64(time.Second))})
}

func (t *Tools) init() {
	if t.hostLinkLogged == nil {
		t.hostLinkLogged = map[[2]string]bool{}
		t.permRepair = map[[2]int64]float64{}
		t.permRepairProps = map[string]float64{}
		t.positionalSeen = map[[2]string]bool{}
		t.resetState = map[string][2]float64{}
		t.profileAttempts = map[[2]string]bool{}
	}
	if t.Clock == nil {
		t.Clock = RealClock()
	}
}
