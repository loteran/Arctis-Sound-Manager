package clips

// gui/clips_setup.py and the Clips half of system_deps_checker.py: what the
// machine has, the package commands, and running them.

import (
	"fmt"
	"log/slog"
	"os"
	"sort"
	"strings"

	"github.com/loteran/arctis-sound-manager/go/internal/general"
	"github.com/loteran/arctis-sound-manager/go/internal/pyfmt"
)

// Severity is how bad a missing dependency is.
type Severity string

const (
	Blocking Severity = "blocking"
	Degraded Severity = "degraded"
	Optional Severity = "optional"
)

// DepCheck is one Clips dependency.
type DepCheck struct {
	Name     string
	Severity Severity
	Feature  string
	Detect   func() bool
	Install  map[string][]string
	Remove   map[string][]string
}

var (
	dnfDistros    = []string{"fedora", "nobara", "rhel", "centos", "rocky", "almalinux"}
	aptDistros    = []string{"debian", "ubuntu", "linuxmint", "pop", "elementary", "neon"}
	pacmanDistros = []string{"arch", "cachyos", "endeavouros", "manjaro", "garuda", "artix"}
)

func in(l []string, s string) bool {
	for _, x := range l {
		if x == s {
			return true
		}
	}
	return false
}

// OSReleasePath is /etc/os-release (a variable for tests).
var OSReleasePath = "/etc/os-release"

func readOSRelease() map[string]string {
	out := map[string]string{}
	raw, err := os.ReadFile(OSReleasePath)
	if err != nil {
		return out
	}
	for _, line := range pyfmt.Splitlines(string(raw)) {
		line = pyfmt.Strip(line)
		if line == "" || strings.HasPrefix(line, "#") || !strings.Contains(line, "=") {
			continue
		}
		k, v, _ := strings.Cut(line, "=")
		out[pyfmt.Strip(k)] = strings.Trim(strings.Trim(pyfmt.Strip(v), `"`), "'")
	}
	return out
}

// DetectDistro is the canonical distro id, or "unknown".
func DetectDistro() string {
	info := readOSRelease()
	known := append(append(append([]string(nil), dnfDistros...), aptDistros...), pacmanDistros...)
	primary := strings.ToLower(info["ID"])
	if in(known, primary) {
		return primary
	}
	for _, like := range strings.Fields(strings.ToLower(info["ID_LIKE"])) {
		if in(known, like) {
			return like
		}
	}
	return "unknown"
}

// PackageManagerFor is dnf / apt / pacman, "" for unknown.
func PackageManagerFor(distro string) string {
	switch {
	case in(dnfDistros, distro):
		return "dnf"
	case in(aptDistros, distro):
		return "apt"
	case in(pacmanDistros, distro):
		return "pacman"
	}
	return ""
}

var distroKeyOrder = []string{"fedora", "debian", "arch"}

func commandFor(cmds map[string][]string, internal bool) []string {
	if len(cmds) == 0 {
		return nil
	}
	distro := DetectDistro()
	if c, ok := cmds[distro]; ok {
		return append([]string(nil), c...)
	}
	if pm := PackageManagerFor(distro); pm != "" {
		for _, known := range distroKeyOrder {
			if c, ok := cmds[known]; ok && PackageManagerFor(known) == pm {
				return append([]string(nil), c...)
			}
		}
	}
	if internal {
		if c, ok := cmds["_internal"]; ok {
			return append([]string(nil), c...)
		}
	}
	return nil
}

// InstallCommandFor is install_command_for.
func InstallCommandFor(c DepCheck) []string { return commandFor(c.Install, true) }

// RemoveCommandFor is remove_command_for.
func RemoveCommandFor(c DepCheck) []string { return commandFor(c.Remove, false) }

func which(name string) bool { return Which(name) != "" }

// GstElementAvailable asks gst-inspect-1.0 (no GStreamer import).
func GstElementAvailable(element string) bool {
	insp := Which("gst-inspect-1.0")
	if insp == "" {
		return false
	}
	r, err := Run(10, insp, element)
	return err == nil && r.Code == 0
}

func gstElements(elements ...string) bool {
	if Which("gst-inspect-1.0") == "" {
		return false
	}
	for _, e := range elements {
		if !GstElementAvailable(e) {
			return false
		}
	}
	return true
}

var gstCandidates = []string{"x264enc", "openh264enc", "nvh264enc", "vah264enc", "vah264lpenc", "vaapih264enc", "rkmpph264enc"}

func anyH264Encoder() bool {
	for _, e := range gstCandidates {
		if GstElementAvailable(e) {
			return true
		}
	}
	return false
}

// ClipDepChecks is clip_dep_checks(), without the PyGObject row: the Go
// capture links GStreamer directly and has no use for the Python bindings.
func ClipDepChecks() []DepCheck {
	return []DepCheck{
		{
			Name: "GStreamer: screen capture (pipewiresrc)", Severity: Blocking, Feature: "clip capture",
			Detect: func() bool { return gstElements("pipewiresrc") },
			Install: map[string][]string{
				"fedora": {"dnf", "install", "-y", "pipewire-gstreamer"},
				"debian": {"apt-get", "install", "-y", "gstreamer1.0-pipewire"},
				"arch":   {"pacman", "-S", "--noconfirm", "gst-plugin-pipewire"},
			},
			Remove: map[string][]string{
				"fedora": {"dnf", "remove", "-y", "pipewire-gstreamer"},
				"debian": {"apt-get", "remove", "-y", "gstreamer1.0-pipewire"},
				"arch":   {"pacman", "-Rs", "--noconfirm", "gst-plugin-pipewire"},
			},
		},
		{
			Name: "GStreamer: encoding and muxing", Severity: Blocking, Feature: "clip capture",
			Detect: func() bool {
				return gstElements("appsrc", "opusenc", "pulsesrc", "matroskamux", "h264parse") && anyH264Encoder()
			},
			Install: map[string][]string{
				"fedora": {"dnf", "install", "-y", "gstreamer1-plugins-base", "gstreamer1-plugins-good",
					"gstreamer1-plugins-bad-free", "gstreamer1-plugins-ugly-free", "gstreamer1-plugin-openh264"},
				"debian": {"apt-get", "install", "-y", "gstreamer1.0-plugins-base",
					"gstreamer1.0-plugins-good", "gstreamer1.0-plugins-bad", "gstreamer1.0-plugins-ugly"},
				"arch": {"pacman", "-S", "--noconfirm", "gst-plugins-base",
					"gst-plugins-good", "gst-plugins-bad-libs", "gst-plugins-ugly"},
			},
			Remove: map[string][]string{
				"fedora": {"dnf", "remove", "-y", "gstreamer1-plugins-ugly-free", "gstreamer1-plugin-openh264"},
				"debian": {"apt-get", "remove", "-y", "gstreamer1.0-plugins-ugly"},
				"arch":   {"pacman", "-Rs", "--noconfirm", "gst-plugins-ugly"},
			},
		},
		{
			Name: "xrandr", Severity: Optional, Feature: "clip capture on X11 (picks the monitor to record)",
			Detect: func() bool { return which("xrandr") },
			Install: map[string][]string{
				"fedora": {"dnf", "install", "-y", "xrandr"},
				"debian": {"apt-get", "install", "-y", "x11-xserver-utils"},
				"arch":   {"pacman", "-S", "--noconfirm", "xorg-xrandr"},
			},
		},
		{
			Name: "xdotool", Severity: Optional, Feature: "clip capture on X11 (records the monitor you are looking at)",
			Detect: func() bool { return which("xdotool") },
			Install: map[string][]string{
				"fedora": {"dnf", "install", "-y", "xdotool"},
				"debian": {"apt-get", "install", "-y", "xdotool"},
				"arch":   {"pacman", "-S", "--noconfirm", "xdotool"},
			},
		},
		{
			Name: "gst-inspect-1.0", Severity: Optional, Feature: "bug reports (lists the GStreamer elements present)",
			Detect: func() bool { return which("gst-inspect-1.0") },
			Install: map[string][]string{
				"fedora": {"dnf", "install", "-y", "gstreamer1"},
				"debian": {"apt-get", "install", "-y", "gstreamer1.0-tools"},
				"arch":   {"pacman", "-S", "--noconfirm", "gstreamer"},
			},
		},
		{
			Name: "ffmpeg / ffprobe", Severity: Degraded, Feature: "clip thumbnails, track levels and export",
			Detect: func() bool { return which("ffmpeg") && which("ffprobe") },
			Install: map[string][]string{
				"fedora": {"dnf", "install", "-y", "ffmpeg-free"},
				"debian": {"apt-get", "install", "-y", "ffmpeg"},
				"arch":   {"pacman", "-S", "--noconfirm", "ffmpeg"},
			},
			Remove: map[string][]string{
				"fedora": {"dnf", "remove", "-y", "ffmpeg-free"},
				"debian": {"apt-get", "remove", "-y", "ffmpeg"},
				"arch":   {"pacman", "-Rs", "--noconfirm", "ffmpeg"},
			},
		},
		{
			Name: "gio (glib2)", Severity: Optional, Feature: "deleting clips to the trash rather than permanently",
			Detect: func() bool { return which("gio") },
			Install: map[string][]string{
				"fedora": {"dnf", "install", "-y", "glib2"},
				"debian": {"apt-get", "install", "-y", "libglib2.0-bin"},
				"arch":   {"pacman", "-S", "--noconfirm", "glib2"},
			},
		},
		{
			Name: "xdg-open (xdg-utils)", Severity: Optional, Feature: "opening a clip or its folder in another app",
			Detect: func() bool { return which("xdg-open") },
			Install: map[string][]string{
				"fedora": {"dnf", "install", "-y", "xdg-utils"},
				"debian": {"apt-get", "install", "-y", "xdg-utils"},
				"arch":   {"pacman", "-S", "--noconfirm", "xdg-utils"},
			},
		},
		{
			Name: "canberra-gtk-play", Severity: Optional, Feature: "the themed shutter sound when a clip is saved",
			Detect: func() bool { return which("canberra-gtk-play") },
			Install: map[string][]string{
				"fedora": {"dnf", "install", "-y", "libcanberra-gtk3"},
				"debian": {"apt-get", "install", "-y", "libcanberra-gtk3-module"},
				"arch":   {"pacman", "-S", "--noconfirm", "libcanberra"},
			},
		},
	}
}

// Probed is one check and whether it is present.
type Probed struct {
	Check DepCheck
	OK    bool
}

// Probe is every Clips dependency check with its answer.
func Probe() []Probed {
	var out []Probed
	for _, c := range ClipDepChecks() {
		ok := func() (ok bool) {
			defer func() {
				if recover() != nil {
					ok = false
				}
			}()
			return c.Detect()
		}()
		out = append(out, Probed{c, ok})
	}
	return out
}

// MissingChecks is every dependency this machine does not have.
func MissingChecks() []DepCheck {
	var out []DepCheck
	for _, p := range Probe() {
		if !p.OK {
			out = append(out, p.Check)
		}
	}
	return out
}

// PresentNames is the names of the groups this machine has.
func PresentNames() map[string]bool {
	out := map[string]bool{}
	for _, p := range Probe() {
		if p.OK {
			out[p.Check.Name] = true
		}
	}
	return out
}

// RuntimeReady is true when every blocking package is present.
func RuntimeReady() bool {
	for _, c := range MissingChecks() {
		if c.Severity == Blocking {
			return false
		}
	}
	return true
}

// ClipsEnabled reads general_settings.clips_enabled.
var ClipsEnabled = func() bool {
	return pyfmt.Truthy(general.Load(slog.Default(), nil).Get("clips_enabled"))
}

// ClipsActive is enabled and runtime ready.
func ClipsActive() bool { return ClipsEnabled() && RuntimeReady() }

// SetGeneral writes one general setting (a variable for tests).
var SetGeneral = func(name string, value any) error {
	return general.Load(slog.Default(), nil).Set(name, value)
}

// SetEnabled persists clips_enabled.
func SetEnabled(v bool) {
	if err := SetGeneral("clips_enabled", v); err != nil {
		slog.Warn(fmt.Sprintf("could not persist clips_enabled=%v", pyBool(v)), "err", err)
	}
}

func pyBool(b bool) string {
	if b {
		return "True"
	}
	return "False"
}

// InstallArgvs is the package-manager argv for checks (missing by default).
func InstallArgvs(checks []DepCheck) [][]string {
	var out [][]string
	for _, c := range checks {
		if cmd := InstallCommandFor(c); len(cmd) > 0 {
			out = append(out, cmd)
		}
	}
	return out
}

// RemoveArgvs is the removal argv for the group and the package names.
func RemoveArgvs() ([][]string, []string) {
	var argvs [][]string
	set := map[string]bool{}
	for _, c := range ClipDepChecks() {
		cmd := RemoveCommandFor(c)
		if len(cmd) == 0 {
			continue
		}
		argvs = append(argvs, cmd)
		if len(cmd) > 3 {
			for _, a := range cmd[3:] {
				if !strings.HasPrefix(a, "-") {
					set[a] = true
				}
			}
		}
	}
	pkgs := make([]string, 0, len(set))
	for p := range set {
		pkgs = append(pkgs, p)
	}
	sort.Strings(pkgs)
	return argvs, pkgs
}

// RemovalPreview asks the package manager what removing each package would
// do: (removable, {package: holders}) with holders in order.
func RemovalPreview(packages []string) ([]string, pyfmt.Obj) {
	manager := PackageManagerFor(DetectDistro())
	var removable []string
	blocked := pyfmt.Obj{}
	for _, pkg := range packages {
		var argv []string
		switch manager {
		case "pacman":
			argv = []string{"pacman", "-Rsp", pkg}
		case "apt":
			argv = []string{"apt-get", "-s", "remove", pkg}
		default:
			return nil, pyfmt.Obj{}
		}
		r, err := Run(30, argv...)
		if err != nil {
			slog.Debug("could not preview removing", "package", pkg, "err", err)
			continue
		}
		if r.Code == 0 {
			removable = append(removable, pkg)
			continue
		}
		output := string(r.Stdout) + "\n" + string(r.Stderr)
		if strings.Contains(output, "target not found") || strings.Contains(strings.ToLower(output), "unable to locate") {
			continue
		}
		var holders []string
		for _, line := range pyfmt.Splitlines(output) {
			if _, tail, ok := strings.Cut(line, "required by"); ok {
				h := pyfmt.Strip(tail)
				if h != "" && !in(holders, h) {
					holders = append(holders, h)
				}
			}
		}
		blocked.Set(pkg, holders)
	}
	return removable, blocked
}

// PackagesIn drops the manager, the subcommand and the flags.
func PackagesIn(argv []string) []string {
	var out []string
	if len(argv) > 2 {
		for _, t := range argv[2:] {
			if !strings.HasPrefix(t, "-") {
				out = append(out, t)
			}
		}
	}
	return out
}

var upgradeCommands = map[string]string{
	"pacman": "sudo pacman -Syu",
	"apt":    "sudo apt update && sudo apt full-upgrade",
	"dnf":    "sudo dnf upgrade",
}

// SystemUpgradeCommand is the command that brings this machine up to date.
func SystemUpgradeCommand() string { return upgradeCommands[PackageManagerFor(DetectDistro())] }

// ManualCommand is one copy-pasteable command for argvs, "" when none.
func ManualCommand(argvs [][]string) string {
	if len(argvs) == 0 {
		return ""
	}
	base := argvs[0]
	if len(base) > 2 {
		base = base[:2]
	}
	var pkgs []string
	for _, a := range argvs {
		for _, p := range PackagesIn(a) {
			if !in(pkgs, p) {
				pkgs = append(pkgs, p)
			}
		}
	}
	if len(pkgs) == 0 {
		return ""
	}
	return "sudo " + strings.Join(append(append([]string(nil), base...), pkgs...), " ")
}

var conflictMarkers = []string{
	"could not satisfy dependencies", "breaks dependency", "unmet dependencies",
	"held broken packages", "nothing provides", "conflicting requests",
}

// LooksLikeDependencyConflict is whether a failed install was a partial upgrade.
func LooksLikeDependencyConflict(output string) bool {
	low := strings.ToLower(output)
	for _, m := range conflictMarkers {
		if strings.Contains(low, m) {
			return true
		}
	}
	return false
}

// LastLine is the most specific line of a package manager's complaint.
func LastLine(output string) string {
	var lines []string
	for _, l := range pyfmt.Splitlines(pyfmt.Strip(output)) {
		if pyfmt.Strip(l) != "" {
			lines = append(lines, l)
		}
	}
	if len(lines) == 0 {
		return ""
	}
	return lines[len(lines)-1]
}

// ErrNoPkexec is NoPkexec.
type ErrNoPkexec struct{}

func (ErrNoPkexec) Error() string { return "pkexec not found" }

// RunningInContainer is container.running_in_container.
var RunningInContainer = func() bool {
	if os.Getenv("FLATPAK_ID") != "" || os.Getenv("SNAP") != "" {
		return true
	}
	c := os.Getenv("container")
	if c == "distrobox" || os.Getenv("DISTROBOX_ENTER_PATH") != "" || os.Getenv("CONTAINER_ID") != "" || c != "" {
		return true
	}
	return exists("/.dockerenv")
}

// BatchArgv is the elevated `sh -c` argv run_batch runs.
func BatchArgv(elevate []string, argvs [][]string, keepGoing bool) []string {
	quote := func(args []string) string {
		var q []string
		for _, a := range args {
			if strings.Contains(a, " ") {
				q = append(q, "'"+a+"'")
			} else {
				q = append(q, a)
			}
		}
		return strings.Join(q, " ")
	}
	joiner := " && "
	if keepGoing {
		joiner = "; "
	}
	var parts []string
	for _, a := range argvs {
		parts = append(parts, quote(a))
	}
	return append(append([]string(nil), elevate...), "sh", "-c", strings.Join(parts, joiner))
}

// RunBatch runs package commands as one elevated batch: (ok, detail).
func RunBatch(argvs [][]string, keepGoing bool) (bool, string, error) {
	if len(argvs) == 0 {
		return true, "", nil
	}
	var elevate []string
	if RunningInContainer() {
		elevate = []string{"sudo", "-n"}
	} else if Which("pkexec") != "" {
		elevate = []string{"pkexec"}
	} else {
		return false, "", ErrNoPkexec{}
	}
	r, err := Run(900, BatchArgv(elevate, argvs, keepGoing)...)
	if err != nil {
		slog.Warn("clip package command failed", "err", err)
		return false, err.Error(), nil
	}
	if keepGoing {
		if r.Code == 126 {
			return false, pyfmt.Strip(string(r.Stderr)), nil
		}
		return true, "", nil
	}
	if r.Code != 0 {
		d := pyfmt.Strip(string(r.Stderr))
		if d == "" {
			d = pyfmt.Strip(string(r.Stdout))
		}
		// (proc.stderr or proc.stdout).strip(): stderr wins when non-empty
		if s := string(r.Stderr); s != "" {
			d = pyfmt.Strip(s)
		}
		return false, d, nil
	}
	return true, "", nil
}
