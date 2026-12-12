package sysdeps

import (
	"strings"
	"time"

	"github.com/loteran/arctis-sound-manager/go/internal/pyfmt"
)

// container.py: where ASM runs and how to reach the host from a container.

const hostCallTimeout = 5 * time.Second

// ContainerEnv is bug_reporter._detect_container_env.
func (s *System) ContainerEnv() string { return s.plugins().ContainerEnv() }

// RunningInContainer is container.running_in_container().
func (s *System) RunningInContainer() bool { return s.ContainerEnv() != "native" }

// HostExec is container.host_exec(): ([], true) outside a container,
// ([distrobox-host-exec path], true) when the host is reachable, (nil,
// false) for None — in a container with no way out.
func (s *System) HostExec() ([]string, bool) {
	if !s.RunningInContainer() {
		return []string{}, true
	}
	if f := s.Which("distrobox-host-exec"); f != "" {
		return []string{f}, true
	}
	return nil, false
}

// HostDistro is container.host_distro() ("" = None).
func (s *System) HostDistro() string { return s.hostOSRelease()["ID"] }

// HostIsImmutable is container.host_is_immutable().
func (s *System) HostIsImmutable() bool {
	prefix, _ := s.HostExec()
	if len(prefix) == 0 {
		return false
	}
	argv := append(append([]string{}, prefix...), "sh", "-c", "test -e /run/ostree-booted || test ! -w /usr")
	r, err := s.Run(argv, hostCallTimeout)
	if err != nil {
		s.Log.Warn("container: cannot probe host mutability", "err", err)
		return false
	}
	return r.Code == 0
}

// hostOSRelease is container._host_os_release (values lower-cased).
func (s *System) hostOSRelease() map[string]string {
	prefix, _ := s.HostExec()
	if len(prefix) == 0 {
		return map[string]string{}
	}
	argv := append(append([]string{}, prefix...), "cat", "/etc/os-release")
	r, err := s.Run(argv, hostCallTimeout)
	if err != nil {
		s.Log.Warn("container: cannot read host os-release", "err", err)
		return map[string]string{}
	}
	if r.Code != 0 {
		return map[string]string{}
	}
	fields := map[string]string{}
	for _, line := range pyfmt.Splitlines(r.Stdout) {
		i := strings.IndexByte(line, '=')
		if i < 0 {
			continue
		}
		fields[pyfmt.Strip(line[:i])] = strings.ToLower(strings.Trim(pyfmt.Strip(line[i+1:]), "\"'"))
	}
	return fields
}
