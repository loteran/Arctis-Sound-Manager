package bugreport

import (
	"errors"
	"fmt"
	"path/filepath"
	"regexp"
	"sort"
	"strings"
	"time"

	"github.com/loteran/arctis-sound-manager/go/internal/pwconf"
	"github.com/loteran/arctis-sound-manager/go/internal/sonarrt"
)

// D-Bus names of the daemon's Status object (constants.py).
const (
	dbusBusName         = "name.giacomofurlan.ArctisManager.Next"
	dbusStatusInterface = dbusBusName + ".Status"
	dbusStatusPath      = "/name/giacomofurlan/ArctisManager/Next/Status"
)

// runOut is _run_out: stdout stripped, "" when the binary is missing, the
// command times out or fails to run (a non-zero exit still returns stdout).
func (s *Sys) runOut(argv []string, timeout time.Duration) string {
	if len(argv) == 0 {
		return ""
	}
	if _, ok := s.which(argv[0]); !ok {
		return ""
	}
	r, err := s.run(argv, timeout)
	if err != nil {
		return ""
	}
	return strip(r.Stdout)
}

var kernelUsbAudioRE = regexp.MustCompile(`(?i)usb|xhci|snd|hid|steelseries|arctis`)

// kernelUsbAudioLog is _kernel_usb_audio_log(boot).
func (s *Sys) kernelUsbAudioLog(boot string) string {
	raw := s.runOut([]string{"journalctl", "-k", "-b", boot, "--no-pager", "-o", "short"}, 10*time.Second)
	if raw == "" && boot == "0" {
		raw = s.runOut([]string{"dmesg", "-T"}, 5*time.Second)
	}
	var kept []string
	for _, l := range splitlines(raw) {
		if kernelUsbAudioRE.MatchString(l) {
			kept = append(kept, l)
		}
	}
	return strings.Join(lastN(kept, 60), "\n")
}

// containerEnv is _detect_container_env (the sonarrt port).
func (s *Sys) containerEnv() string {
	p := &sonarrt.Plugins{LookupEnv: s.env, DockerEnv: s.p("/.dockerenv")}
	return p.ContainerEnv()
}

// owningPackage is _owning_package.
func (s *Sys) owningPackage() string {
	mp := s.ModulePath
	queries := []struct {
		mgr  string
		argv []string
	}{
		{"rpm", []string{"rpm", "-qf", "--qf", "%{NAME} %{VERSION}-%{RELEASE} vendor=%{VENDOR}", mp}},
		{"pacman", []string{"pacman", "-Qoq", mp}},
		{"dpkg", []string{"dpkg", "-S", mp}},
	}
	for _, q := range queries {
		r, err := s.run(q.argv, 3*time.Second)
		if err != nil || r.Code != 0 || strip(r.Stdout) == "" {
			continue
		}
		out := splitlines(strip(r.Stdout))[0]
		if q.mgr == "dpkg" {
			out, _, _ = strings.Cut(out, ":")
		}
		return "owned-by[" + q.mgr + "]=" + out
	}
	return ""
}

// detectInstallMethods is _detect_install_methods.
func (s *Sys) detectInstallMethods() []string {
	methods := []string{}
	cmds := []struct {
		name string
		argv []string
	}{
		{"rpm", []string{"rpm", "-q", "--qf", "%{VERSION}", "arctis-sound-manager"}},
		{"pacman", []string{"pacman", "-Q", "arctis-sound-manager"}},
		{"apt", []string{"dpkg-query", "-W", "-f=${Version}", "arctis-sound-manager"}},
		{"pipx", []string{"pipx", "list", "--short"}},
	}
	for _, c := range cmds {
		r, err := s.run(c.argv, 3*time.Second)
		if err != nil || r.Code != 0 {
			continue
		}
		out := strip(r.Stdout)
		var ver string
		switch c.name {
		case "pipx":
			if !strings.Contains(out, "arctis-sound-manager") {
				continue
			}
			ver = "?"
			bad := false
			for _, line := range splitlines(out) {
				if strings.HasPrefix(line, "arctis-sound-manager") {
					f := strings.Fields(line)
					if len(f) < 2 {
						bad = true // IndexError: the whole entry is dropped
					} else {
						ver = f[1]
					}
					break
				}
			}
			if bad {
				continue
			}
		case "pacman":
			ver = "?"
			if out != "" {
				f := strings.Fields(out)
				if len(f) < 2 {
					continue
				}
				ver = f[1]
			}
		default:
			ver = out
			if ver == "" {
				ver = "?"
			}
		}
		methods = append(methods, c.name+"="+ver)
	}
	if owner := s.owningPackage(); owner != "" {
		methods = append(methods, owner)
	}
	if r, err := s.run([]string{"bash", "-c", "command -v -a asm-daemon"}, 2*time.Second); err == nil {
		set := map[string]bool{}
		for _, b := range splitlines(strip(r.Stdout)) {
			if b != "" {
				set[s.realpath(b)] = true
			}
		}
		if len(set) > 1 {
			distinct := make([]string, 0, len(set))
			for b := range set {
				distinct = append(distinct, b)
			}
			sort.Strings(distinct)
			methods = append(methods, "asm-daemon binaries in PATH: "+reprList(distinct))
		}
	}
	return methods
}

// deviceStatusDump is _device_status_dump.
func (s *Sys) deviceStatusDump() string {
	out := s.runOut([]string{"busctl", "--user", "--json=short", "call",
		dbusBusName, dbusStatusPath, dbusStatusInterface, "GetStatus"}, 5*time.Second)
	if out == "" {
		return "(no reply — is the arctis-manager daemon running?)"
	}
	v, err := pwconf.JSONLoads(out)
	if err != nil {
		return out
	}
	data, ok := obj(v).Get("data", nil).([]any)
	if !ok || len(data) == 0 {
		return out
	}
	payload, ok := data[0].(string)
	if !ok {
		return out
	}
	inner, err := pwconf.JSONLoads(payload)
	if err != nil {
		return out
	}
	return pwconf.JSONDumpsIndent2(sortKeys(inner))
}

// sortKeys is json.dumps(sort_keys=True)'s ordering.
func sortKeys(v any) any {
	switch x := v.(type) {
	case *pwconf.Object:
		keys := append([]string(nil), x.Keys...)
		sort.Strings(keys)
		o := pwconf.NewObject()
		for _, k := range keys {
			o.Set(k, sortKeys(x.M[k]))
		}
		return o
	case []any:
		out := make([]any, len(x))
		for i, e := range x {
			out[i] = sortKeys(e)
		}
		return out
	}
	return v
}

// Info is collect_system_info()'s dict.
type Info struct {
	Version                  string
	Python                   string
	Kernel                   string
	PythonLibs               []KV
	InstallMethods           []string
	Distro                   string
	Pipewire                 string
	Logs                     string
	UsbHID                   string
	UsbResumeReset           string
	UsbTransport             string
	DeviceStatus             string
	PwCards                  string
	PwSinks                  string
	Wpctl                    string
	WpRestoreStreamArctis    string
	FilterChainSafeMode      string
	FilterChainConfActive    string
	FilterChainConfDisabled  string
	StreamerMode             string
	PipewireConfD            string
	PipewireRuntimeDir       string
	PulseServer              string
	ContainerEnv             string
	PwSources                string
	FilterChainStatus        string
	DefaultSink              string
	AsmSettings              string
	DeviceYamlOverrides      string
	PwServiceStatus          string
	PwArctisNodes            string
	PwAudioGraph             string
	PwClients                string
	AlsaPcmState             string
	PwTop                    string
	JournalctlPipewire       string
	JournalctlFilterChain    string
	KernelUsbAudio           string
	KernelUsbAudioPrev       string
	CoredumpFilterChain      string
	FilterChainConfs         string
	UdevPaths                []string
	UdevValid                *bool
	UdevContent              string
	UsbAccess                string
	UsbMonitorBackend        string
	DbusSession              string
	SessionType              string
	ClipsCapture             string
	Desktop                  string
	GamescopeSession         string
	LoopbackWatchdogActivity map[string]int
}

func truthy(v any) bool { return v != nil && pwconf.Truthy(goToPy(v)) }

func goToPy(v any) any {
	switch x := v.(type) {
	case int:
		return pwconf.Int(itoa(x))
	case int64:
		return pwconf.Int(fmt.Sprint(x))
	}
	return v
}

// stdoutIf is `r.stdout.strip() if r.returncode == 0 else ”` (exceptions: ”).
func (s *Sys) stdoutIf(argv []string, timeout time.Duration) string {
	r, err := s.run(argv, timeout)
	if err != nil || r.Code != 0 {
		return ""
	}
	return strip(r.Stdout)
}

// CollectSystemInfo is collect_system_info().
func (s *Sys) CollectSystemInfo() *Info {
	info := &Info{}
	info.Version = s.Version
	if info.Version == "" {
		info.Version = "unknown"
	}
	info.Python = s.RuntimeVersion
	info.Kernel = s.kernel()
	info.PythonLibs = s.libVersions()
	info.InstallMethods = s.detectInstallMethods()

	if r, err := s.run([]string{"lsb_release", "-d"}, 2*time.Second); err == nil && r.Code == 0 {
		if _, after, ok := strings.Cut(r.Stdout, ":"); ok {
			info.Distro = strip(after)
		}
	}
	if info.Distro == "" {
		if t, err := s.readText("/etc/os-release"); err != nil {
			info.Distro = "Linux"
		} else {
			for _, line := range splitlines(t) {
				if strings.HasPrefix(line, "PRETTY_NAME=") {
					_, v, _ := strings.Cut(line, "=")
					info.Distro = strings.Trim(strip(v), `"`)
					break
				}
			}
		}
	}

	if r, err := s.run([]string{"pipewire", "--version"}, 2*time.Second); err != nil {
		info.Pipewire = "unknown"
	} else if r.Code != 0 {
		info.Pipewire = "not found"
	} else if l := splitlines(strip(r.Stdout)); len(l) > 0 {
		info.Pipewire = l[0]
	} else {
		info.Pipewire = "unknown"
	}

	info.Logs = s.stdoutIf([]string{"journalctl", "--user", "-u", "arctis-manager.service",
		"-n", "100", "--no-pager", "--output=short"}, 5*time.Second)

	if r, err := s.run([]string{"asm-cli", "tools", "arctis-devices"}, 5*time.Second); err == nil {
		if r.Code == 0 {
			info.UsbHID = strip(r.Stdout)
		} else {
			info.UsbHID = strip(r.Stderr)
		}
	}

	info.UsbResumeReset = s.usbResumeResetInfo()
	info.UsbTransport = s.UsbAccessInfo(SysUSB)
	info.DeviceStatus = s.deviceStatusDump()

	info.PwCards = s.stdoutIf([]string{"pactl", "list", "cards", "short"}, 5*time.Second)
	info.PwSinks = s.stdoutIf([]string{"pactl", "list", "sinks", "short"}, 5*time.Second)
	info.Wpctl = s.stdoutIf([]string{"wpctl", "status"}, 5*time.Second)

	rs := filepath.Join(s.Home, ".local", "state", "wireplumber", "restore-stream")
	if s.isFile(rs) {
		if t, err := s.readText(rs); err == nil {
			var hits []string
			for _, ln := range splitlines(t) {
				if strings.Contains(ln, "Arctis") && (strings.Contains(ln, "target") || strings.Contains(ln, "alsa_output")) {
					hits = append(hits, ln)
				}
			}
			if len(hits) > 40 {
				hits = hits[:40]
			}
			info.WpRestoreStreamArctis = strings.Join(hits, "\n")
		}
	}

	marker := filepath.Join(s.Home, ".config", "arctis_manager", "filter_chain_safe_mode.json")
	if s.isFile(marker) {
		if t, err := s.readText(marker); err == nil {
			info.FilterChainSafeMode = "ARMED — EQ config regeneration is suppressed\n" + strip(t)
		}
	} else {
		info.FilterChainSafeMode = "not armed"
	}
	cdir := filepath.Join(s.Home, ".config", "pipewire", "filter-chain.conf.d")
	names := func(dir string) string {
		var n []string
		for _, f := range s.glob(dir, "*.conf") {
			n = append(n, filepath.Base(f))
		}
		sort.Strings(n)
		return strings.Join(n, "\n")
	}
	if s.isDir(cdir) {
		info.FilterChainConfActive = names(cdir)
	}
	if ddir := filepath.Join(filepath.Dir(cdir), "filter-chain.conf.d.disabled"); s.isDir(ddir) {
		info.FilterChainConfDisabled = names(ddir)
	}

	if g := s.general(); g != nil && truthy(g["streamer_mode"]) {
		smf := filepath.Join(s.Home, ".config", "arctis_manager", "stream_mix.json")
		sm := "(no stream_mix.json: defaults)"
		if s.isFile(smf) {
			t, _ := s.readText(smf)
			sm = strip(t)
		}
		info.StreamerMode = "ON\n" + sm
	}

	var seen []string
	for _, root := range []struct{ dir, label string }{
		{filepath.Join(s.Home, ".config", "pipewire"), "~/.config/pipewire"},
		{"/etc/pipewire", "/etc/pipewire"},
	} {
		dropin := filepath.Join(root.dir, "pipewire.conf.d")
		if !s.isDir(dropin) {
			continue
		}
		for _, f := range s.glob(dropin, "*.conf") {
			body, _ := s.readText(f)
			flag := ""
			if strings.Contains(body, "libpipewire-module-filter-chain") {
				flag = "   [!] loads a filter-chain in the pipewire daemon"
			} else if strings.Contains(body, "libpipewire-module-loopback") {
				flag = "   (loopback)"
			}
			seen = append(seen, root.label+"/pipewire.conf.d/"+filepath.Base(f)+flag)
		}
	}
	info.PipewireConfD = strings.Join(seen, "\n")

	info.PipewireRuntimeDir = s.getenv("PIPEWIRE_RUNTIME_DIR", "<unset>")
	info.PulseServer = s.getenv("PULSE_SERVER", "<unset>")
	info.ContainerEnv = s.containerEnv()
	info.PwSources = s.runOut([]string{"pactl", "list", "sources", "short"}, 5*time.Second)
	info.FilterChainStatus = orStr(s.runOut([]string{"systemctl", "--user", "is-active", "filter-chain"}, 5*time.Second), "unknown")
	info.DefaultSink = orStr(s.runOut([]string{"pactl", "get-default-sink"}, 5*time.Second), "unknown")

	info.AsmSettings = s.sectionSettings()
	info.DeviceYamlOverrides = s.sectionYamls()
	var svc []string
	for _, unit := range []string{"pipewire", "pipewire-pulse"} {
		svc = append(svc, unit+"="+orStr(s.runOut([]string{"systemctl", "--user", "is-active", unit}, 5*time.Second), "unknown"))
	}
	info.PwServiceStatus = strings.Join(svc, " ")

	objs := s.pwObjects()
	info.PwArctisNodes = s.arctisPwNodes(objs)
	info.PwAudioGraph = AudioGraph(objs)
	info.PwClients = PwClients(objs)
	info.AlsaPcmState = s.alsaPcmState()
	info.PwTop = orStr(s.runOut([]string{"pw-top", "-b", "-n", "1"}, 15*time.Second), "(pw-top unavailable — install pipewire-utils?)")

	info.JournalctlPipewire = s.runOut([]string{"journalctl", "--user", "-u", "pipewire", "-n", "20", "--no-pager"}, 5*time.Second)
	info.JournalctlFilterChain = s.runOut([]string{"journalctl", "--user", "-u", "filter-chain", "-n", "80", "--no-pager"}, 5*time.Second)
	info.KernelUsbAudio = s.kernelUsbAudioLog("0")
	info.KernelUsbAudioPrev = s.kernelUsbAudioLog("-1")

	if cd := s.runOut([]string{"coredumpctl", "info", "--no-pager", "pipewire"}, 10*time.Second); cd != "" {
		info.CoredumpFilterChain = strings.Join(lastN(splitlines(cd), 200), "\n")
	}

	var confs []string
	if s.isDir(cdir) {
		entries, _ := s.listDir(cdir)
		for _, p := range entries {
			if !s.isFile(p) {
				continue
			}
			content, err := s.readText(p)
			if err != nil {
				content = "(could not read: " + errRepr(err) + ")"
			}
			confs = append(confs, "### "+filepath.Base(p)+"\n```\n"+strip(content)+"\n```")
		}
	}
	info.FilterChainConfs = strings.Join(confs, "\n\n")

	info.UdevPaths = []string{}
	for _, p := range append(append([]string{}, UdevRulesPaths...), UdevUaccessRulesPaths...) {
		if s.exists(p) {
			info.UdevPaths = append(info.UdevPaths, p)
		}
	}
	valid := s.UdevRulesStatus() == "ok"
	info.UdevValid = &valid
	var contents []string
	for _, p := range info.UdevPaths {
		t, err := s.readText(p)
		if err != nil {
			contents = append(contents, "### "+p+"\n(could not read: "+errRepr(err)+")")
		} else {
			contents = append(contents, "### "+p+"\n"+t)
		}
	}
	info.UdevContent = strings.Join(contents, "\n")

	info.UsbAccess = s.UsbAccess(info.UdevPaths, SysUSB, DevUSB)
	info.UsbMonitorBackend = orStr(s.UsbMonitorBackend, "unknown")

	if v, _ := s.env("DBUS_SESSION_BUS_ADDRESS"); v != "" {
		info.DbusSession = v
	} else if bus := fmt.Sprintf("/run/user/%d/bus", s.Uid); s.exists(bus) {
		info.DbusSession = bus
	} else {
		info.DbusSession = "<not set>"
	}
	info.SessionType = s.getenv("XDG_SESSION_TYPE", "<unset>")

	if g := s.general(); g != nil && truthy(g["clips_enabled"]) {
		info.ClipsCapture = s.clipsCapture()
	}
	info.Desktop = s.getenv("XDG_CURRENT_DESKTOP", "<unset>")

	byProc := s.runOut([]string{"pgrep", "-x", "gamescope"}, 5*time.Second) != ""
	desk := strings.ToLower(s.getenv("XDG_CURRENT_DESKTOP", "") + " " + s.getenv("XDG_SESSION_DESKTOP", ""))
	byEnv := strings.Contains(desk, "gamescope")
	switch {
	case byProc && byEnv:
		info.GamescopeSession = "yes (process found + XDG env match)"
	case byProc:
		info.GamescopeSession = "yes (gamescope process found)"
	case byEnv:
		info.GamescopeSession = `yes (XDG_CURRENT_DESKTOP/XDG_SESSION_DESKTOP contains "gamescope")`
	default:
		info.GamescopeSession = "no"
	}

	info.LoopbackWatchdogActivity = map[string]int{}
	if info.Logs != "" {
		low := strings.ToLower(info.Logs)
		for _, kw := range []string{"_loopback_watchdog", "restarted dead", "mislinked", "orphaned", "flapping", "backing off"} {
			if n := strings.Count(low, kw); n > 0 {
				info.LoopbackWatchdogActivity[kw] = n
			}
		}
	}
	return info
}

func orStr(a, b string) string {
	if a != "" {
		return a
	}
	return b
}

// clipsCapture is the Clips probe of collect_system_info.
func (s *Sys) clipsCapture() string {
	lines := []string{
		"desktop:  " + s.getenv("XDG_CURRENT_DESKTOP", "<unset>"),
		"display:  DISPLAY=" + s.getenv("DISPLAY", "<unset>") + " WAYLAND_DISPLAY=" + s.getenv("WAYLAND_DISPLAY", "<unset>"),
	}
	var found []string
	for _, b := range []string{"xdg-desktop-portal", "xdg-desktop-portal-gtk", "xdg-desktop-portal-kde",
		"xdg-desktop-portal-gnome", "xdg-desktop-portal-wlr", "xdg-desktop-portal-hyprland"} {
		if _, ok := s.which(b); ok || s.exists("/usr/lib/"+b) || s.exists("/usr/libexec/"+b) {
			found = append(found, b)
		}
	}
	lines = append(lines, "portal backends: "+orStr(strings.Join(found, ", "), "none found"))
	portal := s.ScreenCastPortal != nil && s.ScreenCastPortal()
	if portal {
		lines = append(lines, "ScreenCast portal: available")
	} else {
		lines = append(lines, "ScreenCast portal: ABSENT")
		region := "whole screen"
		if r := s.x11CaptureRegion(); r != nil {
			region = fmt.Sprintf("(%d, %d, %d, %d)", r[0], r[1], r[2], r[3])
		}
		lines = append(lines, "→ X11 capture, region: "+region)
		yn := func(n string) string {
			if _, ok := s.which(n); ok {
				return "yes"
			}
			return "no"
		}
		lines = append(lines, "  xrandr="+yn("xrandr")+" xdotool="+yn("xdotool"))
	}
	if _, ok := s.which("gst-inspect-1.0"); ok {
		// subprocess.run raising (missing binary, timeout) aborts the whole
		// probe, exactly like the Python's except around it.
		var probeErr error
		has := func(el string) bool {
			if probeErr != nil {
				return false
			}
			argv := []string{"gst-inspect-1.0", el}
			r, err := s.run(argv, 10*time.Second)
			if err != nil {
				probeErr = err
				if errors.Is(err, ErrTimeout) {
					probeErr = fmt.Errorf("Command '%s' timed out after 10 seconds", reprList(argv))
				}
				return false
			}
			return r.Code == 0
		}
		var missing []string
		for _, e := range []string{"ximagesrc", "pipewiresrc", "videorate", "videoconvert", "h264parse", "matroskamux", "opusenc", "pulsesrc"} {
			if !has(e) {
				missing = append(missing, e)
			}
		}
		var enc []string
		for _, e := range []string{"nvh264enc", "vah264enc", "x264enc"} {
			if has(e) {
				enc = append(enc, e)
			}
		}
		if probeErr != nil {
			return "(could not probe: " + errStr(probeErr) + ")"
		}
		lines = append(lines, "missing GStreamer elements: "+orStr(strings.Join(missing, ", "), "none"))
		lines = append(lines, "encoders: "+orStr(strings.Join(enc, ", "), "NONE — cannot encode"))
	} else {
		lines = append(lines, "gst-inspect-1.0 missing — GStreamer tools not installed")
	}
	return strings.Join(lines, "\n")
}

var (
	monitorRE = regexp.MustCompile(`(\*)?\S*\s+(\d+)/\d+x(\d+)/\d+\+(\d+)\+(\d+)`)
	pointerRE = regexp.MustCompile(`x:(\d+)\s+y:(\d+)`)
)

// x11CaptureRegion is clip_capture.x11_capture_region.
func (s *Sys) x11CaptureRegion() []int {
	if _, ok := s.which("xrandr"); !ok {
		return nil
	}
	r, err := s.run([]string{"xrandr", "--listactivemonitors"}, 3*time.Second)
	if err != nil {
		return nil
	}
	type mon struct {
		primary    bool
		x, y, w, h int
	}
	var mons []mon
	for _, line := range splitlines(r.Stdout) {
		m := monitorRE.FindStringSubmatch(line)
		if m == nil {
			continue
		}
		n := func(i int) int { v, _ := pyInt(m[i]); return v }
		mons = append(mons, mon{m[1] != "", n(4), n(5), n(2), n(3)})
	}
	if len(mons) == 0 {
		return nil
	}
	var chosen *mon
	if _, ok := s.which("xdotool"); ok {
		if r, err := s.run([]string{"xdotool", "getmouselocation"}, 2*time.Second); err == nil {
			if m := pointerRE.FindStringSubmatch(r.Stdout); m != nil {
				px, _ := pyInt(m[1])
				py, _ := pyInt(m[2])
				for i := range mons {
					mo := &mons[i]
					if mo.x <= px && px < mo.x+mo.w && mo.y <= py && py < mo.y+mo.h {
						chosen = mo
						break
					}
				}
			}
		}
	}
	if chosen == nil {
		chosen = &mons[0]
		for i := range mons {
			if mons[i].primary {
				chosen = &mons[i]
				break
			}
		}
	}
	return []int{chosen.x, chosen.y, chosen.x + chosen.w - 1, chosen.y + chosen.h - 1}
}
