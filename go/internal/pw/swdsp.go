package pw

import (
	"io/fs"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strconv"
	"strings"
)

// Port of pw_utils.py's WirePlumber < 0.5.18 workaround (#325): the PipeWire
// tools ASM starts carry wireplumber.daemon through a client config named by
// PIPEWIRE_CONFIG_NAME.

// SoftwareDSPFixed is the first WirePlumber that no longer hides ASM's nodes.
var SoftwareDSPFixed = [3]int{0, 5, 18}

// AsmClientConfText is _ASM_CLIENT_CONF_TEXT.
const AsmClientConfText = `# Written by Arctis Sound Manager, for the PipeWire tools its daemon starts on a
# system whose WirePlumber (< 0.5.18) would hide ASM's own nodes from them (#325).
# PipeWire's default client.conf, plus wireplumber.daemon.
context.properties = {
    log.level = 0
    wireplumber.daemon = true
}
context.spa-libs = {
    audio.convert.* = audioconvert/libspa-audioconvert
    support.*       = support/libspa-support
}
context.modules = [
    { name = libpipewire-module-rt args = { } flags = [ ifexists nofail ] }
    { name = libpipewire-module-protocol-native }
    { name = libpipewire-module-client-node }
    { name = libpipewire-module-client-device }
    { name = libpipewire-module-adapter }
    { name = libpipewire-module-metadata }
    { name = libpipewire-module-session-manager }
]
`

// AsmClientConfPath is ~/.local/share/arctis-sound-manager/pipewire/client-asm.conf.
func AsmClientConfPath(home string) string {
	return filepath.Join(home, ".local", "share", "arctis-sound-manager", "pipewire", "client-asm.conf")
}

// HostRoots is _host_roots: in a distrobox the host's files are under /run/host.
func HostRoots() []string {
	if st, err := os.Stat("/run/host/usr"); err == nil && st.IsDir() {
		return []string{"/run/host", ""}
	}
	return []string{""}
}

var wpLibRe = regexp.MustCompile(`libwireplumber-0\.(\d+)\.so\.0\.(\d+)\.`)

// ParseWireplumberLib reads (0, minor, patch) from a library file name:
// libwireplumber-0.5.so.0.514.0 is 0.5.14.
func ParseWireplumberLib(name string) ([3]int, bool) {
	m := wpLibRe.FindStringSubmatch(name)
	if m == nil {
		return [3]int{}, false
	}
	a, _ := strconv.Atoi(m[1])
	b, _ := strconv.Atoi(m[2])
	return [3]int{0, a, b % 100}, true
}

func matchLibGlob(name string) bool {
	ok, _ := filepath.Match("libwireplumber-0.*.so.0.*.*", name)
	return ok
}

// WireplumberLibVersion is wireplumber_version(): the session's WirePlumber
// from its library file name, under roots (HostRoots()). Python's glob order
// is the directory's; here it is sorted.
func WireplumberLibVersion(roots []string) ([3]int, bool) {
	for _, root := range roots {
		if root == "" {
			root = "/"
		}
		for _, libdir := range []string{"usr/lib", "usr/lib64", "usr/lib/x86_64-linux-gnu", "usr/lib/aarch64-linux-gnu"} {
			ents, err := os.ReadDir(filepath.Join(root, libdir))
			if err != nil {
				continue
			}
			names := make([]string, 0, len(ents))
			for _, e := range ents {
				names = append(names, e.Name())
			}
			sort.Strings(names)
			for _, n := range names {
				if !matchLibGlob(n) {
					continue
				}
				if v, ok := ParseWireplumberLib(n); ok {
					return v, true
				}
			}
		}
	}
	return [3]int{}, false
}

// HideParentRulePresent is _hide_parent_rule_present: any WirePlumber conf
// mentioning hide-parent, system-wide or the user's.
func HideParentRulePresent(roots []string, home string) bool {
	var dirs []string
	for _, root := range roots {
		if root == "" {
			root = "/"
		}
		dirs = append(dirs, filepath.Join(root, "usr/share/wireplumber"), filepath.Join(root, "etc/wireplumber"))
	}
	dirs = append(dirs, filepath.Join(home, ".config", "wireplumber"))
	for _, d := range dirs {
		if st, err := os.Stat(d); err != nil || !st.IsDir() {
			continue
		}
		found := false
		_ = filepath.WalkDir(d, func(p string, e fs.DirEntry, err error) error {
			if err != nil || found || e.IsDir() || !strings.HasSuffix(e.Name(), ".conf") {
				return nil
			}
			if b, err := os.ReadFile(p); err == nil && strings.Contains(string(b), "hide-parent") {
				found = true
				return fs.SkipAll
			}
			return nil
		})
		if found {
			return true
		}
	}
	return false
}

func versionLess(a, b [3]int) bool {
	for i := range a {
		if a[i] != b[i] {
			return a[i] < b[i]
		}
	}
	return false
}

// ExemptFromSoftwareDSPHiding is exempt_from_software_dsp_hiding: when
// WirePlumber < 0.5.18 has a hide-parent rule, write the client conf and
// set PIPEWIRE_CONFIG_NAME (through setenv, and on t). getenv/setenv are
// os.Getenv/os.Setenv in the daemon.
func (t *Tools) ExemptFromSoftwareDSPHiding(roots []string, home string, getenv func(string) string, setenv func(string, string)) bool {
	if getenv("PIPEWIRE_CONFIG_NAME") != "" {
		return false
	}
	v, ok := WireplumberLibVersion(roots)
	if !ok || !versionLess(v, SoftwareDSPFixed) || !HideParentRulePresent(roots, home) {
		return false
	}
	path := AsmClientConfPath(home)
	if _, err := writeIfChanged(path, AsmClientConfText); err != nil {
		return false
	}
	setenv("PIPEWIRE_CONFIG_NAME", path)
	t.PipewireConfigName = path
	return true
}
