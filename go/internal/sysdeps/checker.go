package sysdeps

import (
	"fmt"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"time"

	"github.com/loteran/arctis-sound-manager/go/internal/pyfmt"
)

// Severity is how bad a missing dep is (system_deps_checker.Severity).
type Severity string

const (
	Blocking Severity = "blocking"
	Degraded Severity = "degraded"
	Optional Severity = "optional"
)

var severityOrder = map[Severity]int{Optional: 0, Degraded: 1, Blocking: 2}

// Scope is where a dep is consumed (system_deps_checker.Scope).
type Scope string

const (
	ScopeContainer Scope = "container"
	ScopeHost      Scope = "host"
)

// DistroCmd is one entry of install_commands / remove_commands. The
// order is the Python dict's insertion order (the sibling-distro fallback
// walks it).
type DistroCmd struct {
	Distro string
	Argv   []string
}

// Cmds is an ordered distro → argv map.
type Cmds []DistroCmd

func (c Cmds) get(distro string) ([]string, bool) {
	for _, e := range c {
		if e.Distro == distro {
			return e.Argv, true
		}
	}
	return nil, false
}

// DepCheck is one dependency to verify. Name is its identifier (Python
// has no other id; the names are unique).
type DepCheck struct {
	Name     string
	Severity Severity
	Feature  string
	Detect   func() bool
	// Install / Remove: argv WITHOUT a leading pkexec. "_internal" marks an
	// ASM script rather than a package install.
	Install    Cmds
	Remove     Cmds
	UserAction string
	Scope      Scope
}

// CheckResult is one evaluated check.
type CheckResult struct {
	Check  *DepCheck
	OK     bool
	Detail string
}

// Name is CheckResult.name.
func (r CheckResult) Name() string { return r.Check.Name }

var (
	knownDistros  = map[string]bool{}
	dnfDistros    = []string{"fedora", "nobara", "rhel", "centos", "rocky", "almalinux"}
	aptDistros    = []string{"debian", "ubuntu", "linuxmint", "pop", "elementary", "neon"}
	pacmanDistros = []string{"arch", "cachyos", "endeavouros", "manjaro", "garuda", "artix"}
	pkgMgrOf      = map[string]string{}
)

func init() {
	for mgr, l := range map[string][]string{"dnf": dnfDistros, "apt": aptDistros, "pacman": pacmanDistros} {
		for _, d := range l {
			knownDistros[d] = true
			pkgMgrOf[d] = mgr
		}
	}
}

// PackageManagerFor is _package_manager_for: "dnf" / "apt" / "pacman" / "".
func PackageManagerFor(distro string) string { return pkgMgrOf[distro] }

// readOSRelease is _read_os_release.
func (s *System) readOSRelease() map[string]string {
	s.fill()
	out := map[string]string{}
	if !s.exists(s.OSRelease) {
		return out
	}
	b, err := s.ReadFile(s.OSRelease)
	if err != nil {
		s.Log.Warn("Could not parse /etc/os-release", "err", err)
		return out
	}
	for _, raw := range pyfmt.Splitlines(string(b)) {
		line := pyfmt.Strip(raw)
		if line == "" || strings.HasPrefix(line, "#") || !strings.Contains(line, "=") {
			continue
		}
		i := strings.IndexByte(line, '=')
		out[pyfmt.Strip(line[:i])] = strings.Trim(strings.Trim(pyfmt.Strip(line[i+1:]), `"`), "'")
	}
	return out
}

// DetectDistro is detect_distro(): the canonical distro id or "unknown".
func (s *System) DetectDistro() string {
	info := s.readOSRelease()
	primary := strings.ToLower(info["ID"])
	if knownDistros[primary] {
		return primary
	}
	for _, like := range strings.Fields(strings.ToLower(info["ID_LIKE"])) {
		if knownDistros[like] {
			return like
		}
	}
	return "unknown"
}

func resolveCmd(c Cmds, distro string, internal bool) []string {
	if len(c) == 0 {
		return nil
	}
	if v, ok := c.get(distro); ok {
		return append([]string{}, v...)
	}
	if pm := PackageManagerFor(distro); pm != "" {
		for _, e := range c {
			if PackageManagerFor(e.Distro) == pm {
				return append([]string{}, e.Argv...)
			}
		}
	}
	if internal {
		if v, ok := c.get("_internal"); ok {
			return append([]string{}, v...)
		}
	}
	return nil
}

// InstallCommandFor is install_command_for: the argv (no pkexec) that
// installs the dep on this distro, nil when there is none.
func (s *System) InstallCommandFor(c *DepCheck) []string {
	if len(c.Install) == 0 {
		return nil
	}
	return resolveCmd(c.Install, s.DetectDistro(), true)
}

// RemoveCommandFor is remove_command_for (only the Clips deps have one).
func (s *System) RemoveCommandFor(c *DepCheck) []string {
	if len(c.Remove) == 0 {
		return nil
	}
	return resolveCmd(c.Remove, s.DetectDistro(), false)
}

// ── detection helpers ───────────────────────────────────────────────────

// ResetHostLadspaCache is _reset_host_ladspa_cache.
func (s *System) ResetHostLadspaCache() { s.plugins().ResetHostCache() }

// LadspaSearchDirs is _ladspa_search_dirs.
func (s *System) LadspaSearchDirs() []string { return s.plugins().SearchDirs() }

// FindLadspaPlugin is _find_ladspa_plugin ("" = None).
func (s *System) FindLadspaPlugin(pattern string) string {
	return s.plugins().FindLadspaPlugin(pattern)
}

// FindBestDeepFilter is _find_best_deepfilter_ladspa ("" = None).
func (s *System) FindBestDeepFilter() string { return s.plugins().FindBestDeepFilter() }

// hostWhich is _host_which.
func (s *System) hostWhich(binary string) bool {
	if !s.RunningInContainer() {
		return s.which(binary)
	}
	prefix, ok := s.HostExec()
	if !ok || len(prefix) == 0 {
		return false
	}
	argv := append(append([]string{}, prefix...), "sh", "-c", `command -v "$1" >/dev/null`, "sh", binary)
	r, err := s.Run(argv, 5*time.Second)
	return err == nil && r.Code == 0
}

func pipUser(pkg string) []string {
	return []string{"python3", "-m", "pip", "install", "--user", pkg}
}

var candidateRE = regexp.MustCompile(`Candidate:\s*(\S+)`)

// aptCanInstall is _apt_can_install.
func (s *System) aptCanInstall(pkg string) bool {
	if !s.which("apt-cache") {
		return false
	}
	r, err := s.Run([]string{"apt-cache", "policy", pkg}, 10*time.Second)
	if err != nil {
		return false
	}
	m := candidateRE.FindStringSubmatch(r.Stdout)
	return m != nil && m[1] != "(none)"
}

// pyside6DebianInstall is _pyside6_debian_install.
func (s *System) pyside6DebianInstall() []string {
	if s.aptCanInstall("python3-pyside6.qtwidgets") {
		return []string{"apt-get", "install", "-y",
			"python3-pyside6.qtcore", "python3-pyside6.qtgui", "python3-pyside6.qtwidgets",
			"python3-pyside6.qtsvg", "python3-pyside6.qtnetwork", "python3-pyside6.qtdbus"}
	}
	return append(pipUser("pyside6"), "--break-system-packages")
}

// gstElementAvailable is _gst_element_available.
func (s *System) gstElementAvailable(element string) bool {
	inspect := s.Which("gst-inspect-1.0")
	if inspect == "" {
		return false
	}
	r, err := s.Run([]string{inspect, element}, 10*time.Second)
	return err == nil && r.Code == 0
}

// GstCandidates is _GST_CANDIDATES (preference order).
var GstCandidates = []string{"x264enc", "openh264enc", "nvh264enc", "vah264enc",
	"vah264lpenc", "vaapih264enc", "rkmpph264enc"}

// gstElements is _gst_elements.
func (s *System) gstElements(elements ...string) bool {
	if !s.which("gst-inspect-1.0") {
		return false
	}
	for _, e := range elements {
		if !s.gstElementAvailable(e) {
			return false
		}
	}
	return true
}

func (s *System) anyH264EncoderAvailable() bool {
	for _, e := range GstCandidates {
		if s.gstElementAvailable(e) {
			return true
		}
	}
	return false
}

// IsClipsEnabled is clips_enabled(): any failure reads as off.
func (s *System) IsClipsEnabled() (on bool) {
	s.fill()
	defer func() {
		if r := recover(); r != nil {
			s.Log.Debug("could not read clips_enabled, assuming off", "err", r)
			on = false
		}
	}()
	return s.ClipsEnabled()
}

func (s *System) hrirPresent() bool {
	st, err := s.Stat(filepath.Join(s.Home, ".local", "share", "pipewire", "hrir_hesuvi", "hrir.wav"))
	return err == nil && st.Mode().IsRegular() && st.Size() > 0
}

func (s *System) filterChainUnitAvailable() bool {
	if s.DetectInit() == "dinit" {
		return s.exists(filepath.Join(s.Home, ".config", "dinit.d", "pipewire-filter-chain"))
	}
	r, err := s.Run([]string{"systemctl", "--user", "list-unit-files", "filter-chain.service", "--no-legend"}, 3*time.Second)
	return err == nil && r.Code == 0 && strings.Contains(r.Stdout, "filter-chain.service")
}

func (s *System) pipewireRunning() bool {
	r, err := s.Run([]string{"pactl", "info"}, 2*time.Second)
	return err == nil && r.Code == 0
}

// pipewireVersionOK is _pipewire_version_ok(1, 0).
func (s *System) pipewireVersionOK() bool {
	r, err := s.Run([]string{"pw-cli", "--version"}, 2*time.Second)
	if err != nil || r.Code != 0 {
		return false
	}
	for _, line := range pyfmt.Splitlines(r.Stdout) {
		if !strings.Contains(line, "libpipewire") {
			continue
		}
		parts := strings.Fields(line)
		if len(parts) < 1 {
			continue
		}
		bits := strings.Split(parts[len(parts)-1], ".")
		if len(bits) < 2 {
			continue
		}
		major, ok1 := pyfmt.Int(bits[0])
		minor, ok2 := pyfmt.Int(bits[1])
		if !ok1 || !ok2 {
			continue
		}
		return major > 1 || (major == 1 && minor >= 0)
	}
	return false
}

func (s *System) dbusSessionAvailable() bool {
	if s.env("DBUS_SESSION_BUS_ADDRESS") != "" {
		return true
	}
	return s.exists("/run/user/" + strconv.Itoa(s.Getuid()) + "/bus")
}

// GnomeOSDToolsAvailable is _gnome_osd_tools_available (not in the
// registry; kept for callers).
func (s *System) GnomeOSDToolsAvailable() bool {
	if !strings.Contains(strings.ToLower(s.env("XDG_CURRENT_DESKTOP")), "gnome") {
		return true
	}
	return s.which("gsettings") && s.which("gnome-extensions")
}

func (s *System) ghAuthenticated() bool {
	if !s.which("gh") {
		return false
	}
	r, err := s.Run([]string{"gh", "auth", "status"}, 3*time.Second)
	return err == nil && r.Code == 0
}

func (s *System) hostBridgeAvailable() bool {
	if !s.RunningInContainer() {
		return true
	}
	return s.which("distrobox-host-exec")
}

func (s *System) udevRulesValid() (ok bool) {
	defer func() {
		if r := recover(); r != nil {
			s.Log.Warn("udev_checker call failed", "err", r)
			ok = false
		}
	}()
	return s.UdevRulesValid()
}

func (s *System) canImport(m string) bool { s.fill(); return s.CanImport(m) }

// PipewirePulseRestartCmd is _pipewire_pulse_restart_cmd.
func (s *System) PipewirePulseRestartCmd() []string {
	s.fill()
	if s.DetectInit() == "dinit" {
		return []string{"sh", "-c", "dinitctl restart pipewire && dinitctl restart pipewire-pulse"}
	}
	return []string{"systemctl", "--user", "restart", "pipewire", "pipewire-pulse"}
}

// RnnoiseLadspaSourceBuild is _RNNOISE_LADSPA_SOURCE_BUILD.
var RnnoiseLadspaSourceBuild = []string{"bash", "-c",
	"set -e; " +
		"apt-get install -y --no-install-recommends git cmake build-essential; " +
		`tmp="$(mktemp -d)"; ` +
		`git clone --depth 1 https://github.com/werman/noise-suppression-for-voice.git "$tmp"; ` +
		`cmake -S "$tmp" -B "$tmp/build" ` +
		"-DBUILD_VST_PLUGIN=OFF -DBUILD_VST3_PLUGIN=OFF -DBUILD_LV2_PLUGIN=OFF " +
		"-DBUILD_AU_PLUGIN=OFF -DBUILD_AUV3_PLUGIN=OFF -DBUILD_TESTS=OFF " +
		"-DBUILD_LADSPA_PLUGIN=ON; " +
		`cmake --build "$tmp/build" -j"$(nproc)"; ` +
		`install -Dm644 "$tmp/build/bin/ladspa/librnnoise_ladspa.so" ` +
		"/usr/lib/ladspa/librnnoise_ladspa.so; " +
		`rm -rf "$tmp"`,
}

func a(s ...string) []string { return s }

// std builds the common fedora/debian/arch triple.
func std(fedora, debian, arch []string) Cmds {
	return Cmds{{"fedora", fedora}, {"debian", debian}, {"arch", arch}}
}

func dnf(p ...string) []string    { return append([]string{"dnf", "install", "-y"}, p...) }
func aptI(p ...string) []string   { return append([]string{"apt-get", "install", "-y"}, p...) }
func pacS(p ...string) []string   { return append([]string{"pacman", "-S", "--noconfirm"}, p...) }
func dnfR(p ...string) []string   { return append([]string{"dnf", "remove", "-y"}, p...) }
func aptR(p ...string) []string   { return append([]string{"apt-get", "remove", "-y"}, p...) }
func pacRs(p ...string) []string  { return append([]string{"pacman", "-Rs", "--noconfirm"}, p...) }
func internal(argv []string) Cmds { return Cmds{{"_internal", argv}} }

// BuildChecks is _build_checks(): every base dep, in registry order. Like
// Python, the PySide6 Debian command (apt-cache policy) and the
// pipewire-pulse restart command (init system) are resolved here.
func (s *System) BuildChecks() []*DepCheck {
	s.fill()
	rn := RnnoiseLadspaSourceBuild
	return withDefaults([]*DepCheck{
		{
			Name: "LADSPA SWH plugins (plate_1423 / sc4m_1916 / gate_1410)", Severity: Blocking,
			Feature: "Spatial Audio, Smart Volume, mic noise gate",
			Detect: func() bool {
				for _, p := range []string{"plate_1423.so", "sc4m_1916.so", "gate_1410.so"} {
					if s.FindLadspaPlugin(p) == "" {
						return false
					}
				}
				return true
			},
			Install: std(dnf("ladspa-swh-plugins"), aptI("swh-plugins"), pacS("swh-plugins")),
			Scope:   ScopeContainer,
		},
		{
			Name: "rnnoise LADSPA plugin", Severity: Degraded,
			Feature: "ClearCast mic noise suppression",
			Detect:  func() bool { return s.FindLadspaPlugin("librnnoise*.so") != "" },
			Install: Cmds{
				{"fedora", a("bash", "-c", "dnf copr enable -y lkiesow/noise-suppression-for-voice"+
					" && dnf install -y ladspa-realtime-noise-suppression-plugin")},
				{"debian", rn}, {"ubuntu", rn}, {"linuxmint", rn}, {"pop", rn}, {"elementary", rn}, {"neon", rn},
				{"arch", pacS("noise-suppression-for-voice")},
			},
			UserAction: "On Debian, Ubuntu and derivatives the plugin is not packaged, so Install " +
				"builds it from source (downloads git/cmake/build-essential, compiles " +
				"the LADSPA plugin only — takes a moment). Without it, only ClearCast " +
				"mic noise suppression is unavailable.",
			Scope: ScopeContainer,
		},
		{
			Name: "udev rules", Severity: Blocking, Feature: "non-root USB access",
			Detect:  s.udevRulesValid,
			Install: internal(a("asm-cli", "udev", "write-rules", "--force", "--reload")),
			Scope:   ScopeHost,
		},
		{
			Name: "distrobox-host-exec", Severity: Degraded,
			Feature: "reaching the host from inside a container (udev rules)",
			Detect:  s.hostBridgeAvailable,
			UserAction: "This container has no bridge to the host, so ASM cannot write " +
				"udev rules from in here. Run ASM on the host itself, or " +
				"recreate the container with distrobox, which provides " +
				"distrobox-host-exec. There is no package to install for this.",
			Scope: ScopeContainer,
		},
		{
			Name: "HRIR file (EAC_Default.wav)", Severity: Blocking,
			Feature: "Spatial Audio (HeSuVi convolution)",
			Detect:  s.hrirPresent, Install: internal(a("asm-setup")),
		},
		{
			Name: "filter-chain.service", Severity: Blocking, Feature: "Sonar EQ + HeSuVi runtime",
			Detect: s.filterChainUnitAvailable, Install: internal(a("asm-setup")),
		},
		{
			Name: "pactl CLI (pulseaudio-utils)", Severity: Blocking,
			Feature: "audio routing + default-sink save/restore",
			Detect:  func() bool { return s.which("pactl") },
			Install: std(dnf("pulseaudio-utils"), aptI("pulseaudio-utils"), pacS("libpulse")),
		},
		{
			Name: "pw-link (PipeWire CLI)", Severity: Degraded, Feature: "loopback link cleanup",
			Detect:  func() bool { return s.which("pw-link") },
			Install: std(dnf("pipewire"), aptI("pipewire-bin"), pacS("pipewire")),
		},
		{
			Name: "pw-loopback (PipeWire CLI)", Severity: Blocking, Feature: "virtual Game/Chat/Media sinks",
			Detect:  func() bool { return s.which("pw-loopback") },
			Install: std(dnf("pipewire"), aptI("pipewire-bin"), pacS("pipewire")),
		},
		{
			Name: "WirePlumber", Severity: Blocking, Feature: "PipeWire session/policy management + routing",
			Detect:  func() bool { return s.which("wireplumber") },
			Install: std(dnf("wireplumber"), aptI("wireplumber"), pacS("wireplumber")),
		},
		{
			Name: "pipewire-pulse running", Severity: Blocking, Feature: "all audio control (pulsectl)",
			Detect: s.pipewireRunning, Install: internal(s.PipewirePulseRestartCmd()),
		},
		{
			Name: "PipeWire >= 1.0", Severity: Blocking, Feature: "virtual sinks + filter-chain modules",
			Detect:  s.pipewireVersionOK,
			Install: std(dnf("pipewire"), aptI("pipewire"), pacS("pipewire")),
		},
		{
			Name: "wpctl (wireplumber)", Severity: Blocking, Feature: "volume control + sink switching",
			Detect:  func() bool { return s.which("wpctl") },
			Install: std(dnf("wireplumber"), aptI("wireplumber"), pacS("wireplumber")),
		},
		{
			Name: "pw-dump (pipewire CLI)", Severity: Degraded, Feature: "orphan stream detection in router",
			Detect:  func() bool { return s.which("pw-dump") },
			Install: std(dnf("pipewire"), aptI("pipewire"), pacS("pipewire")),
		},
		{
			Name: "pw-top (pipewire CLI)", Severity: Optional,
			Feature: "audio glitch (xrun) detection on the surround chain",
			Detect:  func() bool { return s.which("pw-top") },
			Install: std(dnf("pipewire"), aptI("pipewire"), pacS("pipewire")),
		},
		{
			Name: "bluetoothctl (BlueZ CLI)", Severity: Optional,
			Feature: "reconnecting a Bluetooth channel output that dropped",
			Detect:  func() bool { return s.which("bluetoothctl") },
			Install: std(dnf("bluez"), aptI("bluez"), pacS("bluez-utils")),
		},
		{
			Name: "libusb-1.0", Severity: Blocking, Feature: "USB device control (HID commands)",
			Detect:  func() bool { s.fill(); return s.LibusbLoadable() },
			Install: std(dnf("libusb1"), aptI("libusb-1.0-0"), pacS("libusb")),
		},
		{
			Name: "babel (python module)", Severity: Blocking, Feature: "UI translations (i18n)",
			Detect:  func() bool { return s.canImport("babel") },
			Install: std(dnf("python3-babel"), aptI("python3-babel"), pacS("python-babel")),
		},
		{
			Name: "pyudev (python module)", Severity: Degraded, Feature: "USB hotplug (event-driven)",
			Detect:  func() bool { return s.canImport("pyudev") },
			Install: std(dnf("python3-pyudev"), aptI("python3-pyudev"), pacS("python-pyudev")),
		},
		{
			Name: "pulsectl (python module)", Severity: Blocking, Feature: "audio control (sinks, streams, volumes)",
			Detect:  func() bool { return s.canImport("pulsectl") },
			Install: std(dnf("python3-pulsectl"), aptI("python3-pulsectl"), pipUser("pulsectl")),
		},
		{
			Name: "dbus-next (python module)", Severity: Blocking, Feature: "settings D-Bus service + GUI ↔ daemon comms",
			Detect: func() bool { return s.canImport("dbus_next") },
			Install: std(a("dnf", "reinstall", "-y", "arctis-sound-manager"),
				aptI("python3-dbus-next"), pipUser("dbus-next")),
		},
		{
			Name: "ruamel.yaml (python module)", Severity: Blocking, Feature: "device YAML configs",
			Detect:  func() bool { return s.canImport("ruamel.yaml") },
			Install: std(dnf("python3-ruamel-yaml"), aptI("python3-ruamel.yaml"), pipUser("ruamel.yaml")),
		},
		{
			Name: "PySide6 (python module)", Severity: Blocking, Feature: "entire GUI",
			Detect:  func() bool { return s.canImport("PySide6") },
			Install: std(dnf("python3-pyside6"), s.pyside6DebianInstall(), pacS("pyside6")),
		},
		{
			Name: "pyusb (python module)", Severity: Blocking, Feature: "USB device control (HID commands)",
			Detect:  func() bool { return s.canImport("usb") },
			Install: std(dnf("python3-pyusb"), aptI("python3-usb"), pipUser("pyusb")),
		},
		{
			Name: "pw-metadata", Severity: Degraded, Feature: "EQ profile metadata + default-sink switching",
			Detect:  func() bool { return s.which("pw-metadata") },
			Install: std(dnf("pipewire"), aptI("pipewire"), pacS("pipewire")),
		},
		{
			Name: "dbus-send", Severity: Degraded, Feature: "bug-report dialog D-Bus diagnostic dump",
			Detect:  func() bool { return s.which("dbus-send") },
			Install: std(dnf("dbus-tools"), aptI("dbus-bin"), pacS("dbus")),
		},
		{
			Name: "PIL / Pillow (python module)", Severity: Degraded, Feature: "GameDAC OLED rendering",
			Detect:  func() bool { return s.canImport("PIL") },
			Install: std(dnf("python3-pillow"), aptI("python3-pil"), pipUser("pillow")),
		},
		{
			Name: "pkexec (polkit)", Severity: Blocking, Feature: "install missing system packages from the GUI",
			Detect:  func() bool { return s.hostWhich("pkexec") },
			Install: std(dnf("polkit"), aptI("policykit-1"), pacS("polkit")),
			Scope:   ScopeHost,
		},
		{
			Name: "D-Bus session bus", Severity: Blocking, Feature: "all GUI ↔ daemon comms",
			Detect:     s.dbusSessionAvailable,
			UserAction: "Log into a graphical session (KDE / GNOME / sway / …) so /run/user/$UID/bus exists.",
		},
		{
			Name: "HRIR downloader (curl or wget)", Severity: Degraded,
			Feature: "re-downloading the HRIR file via asm-setup",
			Detect:  func() bool { return s.which("curl") || s.which("wget") },
			Install: std(dnf("curl"), aptI("curl"), pacS("curl")),
		},
		{
			Name: "pgrep (procps)", Severity: Degraded,
			Feature: "detecting running asm-daemon processes in asm-setup",
			Detect:  func() bool { return s.which("pgrep") },
			Install: std(dnf("procps-ng"), aptI("procps"), pacS("procps-ng")),
		},
		{
			Name: "gh CLI (authenticated)", Severity: Optional, Feature: "one-click bug-report auto-submit",
			Detect:     s.ghAuthenticated,
			Install:    std(dnf("gh"), aptI("gh"), pacS("github-cli")),
			UserAction: "After install, run `gh auth login` once.",
		},
	})
}

// ClipDepChecks is clip_dep_checks(): the packages only Clips needs.
func (s *System) ClipDepChecks() []*DepCheck {
	s.fill()
	return withDefaults([]*DepCheck{
		{
			Name: "PyGObject (gi)", Severity: Blocking, Feature: "clip capture",
			Detect:  func() bool { return s.canImport("gi") },
			Install: std(dnf("python3-gobject"), aptI("python3-gi"), pacS("python-gobject")),
			Remove:  std(dnfR("python3-gobject"), aptR("python3-gi"), pacRs("python-gobject")),
		},
		{
			Name: "GStreamer: screen capture (pipewiresrc)", Severity: Blocking, Feature: "clip capture",
			Detect:  func() bool { return s.gstElements("pipewiresrc") },
			Install: std(dnf("pipewire-gstreamer"), aptI("gstreamer1.0-pipewire"), pacS("gst-plugin-pipewire")),
			Remove:  std(dnfR("pipewire-gstreamer"), aptR("gstreamer1.0-pipewire"), pacRs("gst-plugin-pipewire")),
		},
		{
			Name: "GStreamer: encoding and muxing", Severity: Blocking, Feature: "clip capture",
			Detect: func() bool {
				return s.gstElements("appsrc", "opusenc", "pulsesrc", "matroskamux", "h264parse") &&
					s.anyH264EncoderAvailable()
			},
			Install: std(
				dnf("gstreamer1-plugins-base", "gstreamer1-plugins-good", "gstreamer1-plugins-bad-free",
					"gstreamer1-plugins-ugly-free", "gstreamer1-plugin-openh264"),
				aptI("gstreamer1.0-plugins-base", "gstreamer1.0-plugins-good", "gstreamer1.0-plugins-bad",
					"gstreamer1.0-plugins-ugly"),
				pacS("gst-plugins-base", "gst-plugins-good", "gst-plugins-bad-libs", "gst-plugins-ugly")),
			Remove: std(dnfR("gstreamer1-plugins-ugly-free", "gstreamer1-plugin-openh264"),
				aptR("gstreamer1.0-plugins-ugly"), pacRs("gst-plugins-ugly")),
		},
		{
			Name: "xrandr", Severity: Optional, Feature: "clip capture on X11 (picks the monitor to record)",
			Detect:  func() bool { return s.which("xrandr") },
			Install: std(dnf("xrandr"), aptI("x11-xserver-utils"), pacS("xorg-xrandr")),
		},
		{
			Name: "xdotool", Severity: Optional, Feature: "clip capture on X11 (records the monitor you are looking at)",
			Detect:  func() bool { return s.which("xdotool") },
			Install: std(dnf("xdotool"), aptI("xdotool"), pacS("xdotool")),
		},
		{
			Name: "gst-inspect-1.0", Severity: Optional, Feature: "bug reports (lists the GStreamer elements present)",
			Detect:  func() bool { return s.which("gst-inspect-1.0") },
			Install: std(dnf("gstreamer1"), aptI("gstreamer1.0-tools"), pacS("gstreamer")),
		},
		{
			Name: "ffmpeg / ffprobe", Severity: Degraded, Feature: "clip thumbnails, track levels and export",
			Detect:  func() bool { return s.which("ffmpeg") && s.which("ffprobe") },
			Install: std(dnf("ffmpeg-free"), aptI("ffmpeg"), pacS("ffmpeg")),
			Remove:  std(dnfR("ffmpeg-free"), aptR("ffmpeg"), pacRs("ffmpeg")),
		},
		{
			Name: "gio (glib2)", Severity: Optional, Feature: "deleting clips to the trash rather than permanently",
			Detect:  func() bool { return s.which("gio") },
			Install: std(dnf("glib2"), aptI("libglib2.0-bin"), pacS("glib2")),
		},
		{
			Name: "xdg-open (xdg-utils)", Severity: Optional, Feature: "opening a clip or its folder in another app",
			Detect:  func() bool { return s.which("xdg-open") },
			Install: std(dnf("xdg-utils"), aptI("xdg-utils"), pacS("xdg-utils")),
		},
		{
			Name: "canberra-gtk-play", Severity: Optional, Feature: "the themed shutter sound when a clip is saved",
			Detect:  func() bool { return s.which("canberra-gtk-play") },
			Install: std(dnf("libcanberra-gtk3"), aptI("libcanberra-gtk3-module"), pacS("libcanberra")),
		},
	})
}

// PythonRuntime keeps the checks only the Python build of ASM needs (its
// Python modules and libusb for pyusb). The Go binaries need none of them:
// the GUI is GTK/WebKit, USB goes through hidraw, audio through pactl and
// pw-*, D-Bus through godbus. The parity tests turn it on to compare with
// system_deps_checker.py.
var PythonRuntime = false

func pythonOnly(c *DepCheck) bool {
	return strings.HasSuffix(c.Name, "(python module)") || c.Name == "libusb-1.0" || c.Name == "PyGObject (gi)"
}

func withDefaults(l []*DepCheck) []*DepCheck {
	out := l[:0]
	for _, c := range l {
		if !PythonRuntime && pythonOnly(c) {
			continue
		}
		if c.Scope == "" {
			c.Scope = ScopeContainer
		}
		out = append(out, c)
	}
	return out
}

func (s *System) detect(c *DepCheck) (ok bool) {
	defer func() {
		if r := recover(); r != nil {
			s.Log.Warn(fmt.Sprintf("Check %q raised %v — treating as failed", c.Name, r))
			ok = false
		}
	}()
	return c.Detect()
}

// Evaluate runs the given checks (in order) into results.
func (s *System) Evaluate(checks []*DepCheck) []CheckResult {
	out := make([]CheckResult, 0, len(checks))
	for _, c := range checks {
		out = append(out, CheckResult{Check: c, OK: s.detect(c)})
	}
	return out
}

// RunAllChecks is run_all_checks(): the base registry, plus the Clips deps
// when Clips is switched on.
func (s *System) RunAllChecks() []CheckResult {
	checks := s.BuildChecks()
	if s.IsClipsEnabled() {
		checks = append(checks, s.ClipDepChecks()...)
	}
	return s.Evaluate(checks)
}

// Failing is failing(): the failed checks at or above min.
func Failing(results []CheckResult, min Severity) []CheckResult {
	floor := severityOrder[min]
	var out []CheckResult
	for _, r := range results {
		if !r.OK && severityOrder[r.Check.Severity] >= floor {
			out = append(out, r)
		}
	}
	return out
}
