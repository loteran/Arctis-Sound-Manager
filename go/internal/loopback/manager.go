package loopback

import (
	"log/slog"
	"strconv"
	"strings"
	"sync"
)

func itoa(i int) string { return strconv.Itoa(i) }

// orderedMap keeps Python dict semantics: re-assigning a key keeps its
// position, deleting and re-adding moves it to the end.
type orderedMap[V any] struct {
	keys []string
	vals map[string]V
}

func (m *orderedMap[V]) get(k string) (V, bool) { v, ok := m.vals[k]; return v, ok }
func (m *orderedMap[V]) set(k string, v V) {
	if m.vals == nil {
		m.vals = map[string]V{}
	}
	if _, ok := m.vals[k]; !ok {
		m.keys = append(m.keys, k)
	}
	m.vals[k] = v
}
func (m *orderedMap[V]) pop(k string) (V, bool) {
	v, ok := m.vals[k]
	if ok {
		delete(m.vals, k)
		for i, x := range m.keys {
			if x == k {
				m.keys = append(m.keys[:i:i], m.keys[i+1:]...)
				break
			}
		}
	}
	return v, ok
}
func (m *orderedMap[V]) clear()          { m.keys, m.vals = nil, nil }
func (m *orderedMap[V]) order() []string { return append([]string(nil), m.keys...) }

// Manager is LoopbackManager: at most one pw-loopback per channel, a
// remembered spec per channel for RestartDead, all under one mutex.
type Manager struct {
	mu      sync.Mutex
	d       Deps
	log     *slog.Logger
	handles orderedMap[Process]
	specs   orderedMap[Spec]
}

// NewManager builds a manager on the real OS (DefaultDeps).
func NewManager(log *slog.Logger) *Manager { return NewManagerWithDeps(DefaultDeps(), log) }

// NewManagerWithDeps builds a manager on injected dependencies.
func NewManagerWithDeps(d Deps, log *slog.Logger) *Manager {
	if log == nil {
		log = slog.Default()
	}
	return &Manager{d: d, log: log}
}

// Argv is the pw-loopback argv this manager would run for s.
func (m *Manager) Argv(s Spec) []string { return BuildArgv(m.d.Exe(), s) }

// Start stops any process registered for s.Channel, kills orphans claiming
// s.CaptureName, then spawns pw-loopback with the socket-pinned environment.
// The spec is remembered only after a successful spawn; on a spawn error the
// channel's previously remembered spec (if any) is left as it was.
func (m *Manager) Start(s Spec) error {
	m.mu.Lock()
	defer m.mu.Unlock()
	m.stopUnlocked(s.Channel)
	if err := m.reapOrphansUnlocked(s); err != nil {
		return err
	}
	argv := m.Argv(s)
	m.log.Info("Starting loopback", "channel", s.Channel, "argv", strings.Join(argv, " "))
	p, err := m.d.Spawn(argv, LoopbackEnv(m.d.Env))
	if err != nil {
		return err
	}
	m.handles.set(s.Channel, p)
	m.specs.set(s.Channel, s)
	return nil
}

// Stop terminates channel's process and forgets its spec (no revival).
func (m *Manager) Stop(channel string) {
	m.mu.Lock()
	defer m.mu.Unlock()
	m.stopUnlocked(channel)
	m.specs.pop(channel)
}

// Recreate is Start (which already stops the old process).
func (m *Manager) Recreate(s Spec) error { return m.Start(s) }

// StopAll stops every process (registration order) and forgets all specs.
func (m *Manager) StopAll() {
	m.mu.Lock()
	defer m.mu.Unlock()
	for _, ch := range m.handles.order() {
		m.stopUnlocked(ch)
	}
	m.specs.clear()
}

// RecreateAll is StopAll then Start for each spec in order; the first Start
// error aborts the rest, like the Python exception would.
func (m *Manager) RecreateAll(specs []Spec) error {
	m.StopAll()
	for _, s := range specs {
		if err := m.Start(s); err != nil {
			return err
		}
	}
	return nil
}

// Specs returns the remembered specs in Python dict order.
func (m *Manager) Specs() []Spec {
	m.mu.Lock()
	defer m.mu.Unlock()
	out := make([]Spec, 0, len(m.specs.keys))
	for _, k := range m.specs.keys {
		out = append(out, m.specs.vals[k])
	}
	return out
}

// Spec returns the remembered spec for channel.
func (m *Manager) Spec(channel string) (Spec, bool) {
	m.mu.Lock()
	defer m.mu.Unlock()
	return m.specs.get(channel)
}

// IsRunning reports whether channel has a live process.
func (m *Manager) IsRunning(channel string) bool {
	m.mu.Lock()
	defer m.mu.Unlock()
	p, ok := m.handles.get(channel)
	return ok && !p.Poll()
}

// RestartDead relaunches every remembered channel (spec order) whose process
// exited or was never tracked, except those in skip. Spawn errors are logged
// and retried next call. Returns the restarted channels.
func (m *Manager) RestartDead(skip map[string]bool) []string {
	var restarted []string
	m.mu.Lock()
	defer m.mu.Unlock()
	for _, ch := range m.specs.order() {
		s := m.specs.vals[ch]
		if skip[ch] {
			continue
		}
		p, ok := m.handles.get(ch)
		if ok && !p.Poll() {
			continue
		}
		rc := "N/A"
		if ok {
			if c, done := p.ReturnCode(); done {
				rc = itoa(c)
			}
		}
		m.log.Warn("Loopback died unexpectedly — restarting", "channel", ch, "rc", rc)
		if err := m.reapOrphansUnlocked(s); err != nil {
			m.log.Error("Failed to restart loopback — will retry next cycle", "channel", ch, "err", err)
			continue
		}
		np, err := m.d.Spawn(m.Argv(s), LoopbackEnv(m.d.Env))
		if err != nil {
			m.log.Error("Failed to restart loopback — will retry next cycle", "channel", ch, "err", err)
			continue
		}
		m.handles.set(ch, np)
		restarted = append(restarted, ch)
		m.log.Info("Loopback restarted", "channel", ch, "pid", np.Pid())
	}
	return restarted
}

// reapOrphansUnlocked is _reap_orphan_loopbacks_unlocked. The scan itself
// never fails; only a terminateOrphan propagation error is returned.
func (m *Manager) reapOrphansUnlocked(s Spec) error {
	exclude := map[int]bool{m.d.Env.Getpid(): true}
	for _, k := range m.handles.keys {
		exclude[m.handles.vals[k].Pid()] = true
	}
	for _, o := range FindOrphans(m.d, m.log, s.CaptureName, exclude) {
		m.log.Warn("Killing orphan pw-loopback — survivor of a previous ASM daemon instance",
			"pid", o.Pid, "node.name", o.Name, "channel", s.Channel)
		if err := terminateOrphan(m.d, m.log, o.Pid, o.Name); err != nil {
			return err
		}
	}
	return nil
}

// stopUnlocked is _stop_unlocked: SIGTERM, wait 2 s, SIGKILL, wait 2 s.
func (m *Manager) stopUnlocked(channel string) {
	p, ok := m.handles.pop(channel)
	if !ok {
		return
	}
	if p.Poll() {
		m.log.Debug("Loopback had already exited", "channel", channel)
		return
	}
	m.log.Info("Stopping loopback", "channel", channel, "pid", p.Pid())
	if err := p.Terminate(); err != nil {
		m.log.Warn("Error stopping loopback", "channel", channel, "err", err)
		return
	}
	if p.Wait(TerminateTimeout) {
		return
	}
	m.log.Warn("Loopback did not exit after SIGTERM — sending SIGKILL", "channel", channel, "pid", p.Pid())
	if err := p.Kill(); err != nil {
		m.log.Warn("Error stopping loopback", "channel", channel, "err", err)
		return
	}
	if !p.Wait(TerminateTimeout) {
		m.log.Error("Loopback survived SIGKILL — leaking process", "channel", channel, "pid", p.Pid())
	}
}
