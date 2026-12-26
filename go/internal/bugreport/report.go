package bugreport

import (
	"encoding/json"
	"fmt"
	"path/filepath"
	"regexp"
	"sort"
	"strings"
	"time"

	"github.com/loteran/arctis-sound-manager/go/internal/pwconf"
)

// GithubIssuesURL is GITHUB_ISSUES_URL.
const GithubIssuesURL = "https://github.com/loteran/Arctis-Sound-Manager/issues/new"

// DefaultRepo is submit_via_gh_cli's repo.
const DefaultRepo = "loteran/Arctis-Sound-Manager"

// ── live snapshot ──────────────────────────────────────────────────────────

var routingLogRE = regexp.MustCompile(`(?i)redirect|move|default|link`)

// LiveSnapshot is the state captured at one instant.
type LiveSnapshot struct {
	TakenAt    string `json:"taken_at"`
	Playing    string `json:"playing"`
	RoutingLog string `json:"routing_log"`
}

func (l *LiveSnapshot) Header() string {
	return "**Taken while the problem was happening: " + l.TakenAt + "**"
}

// Short is the compact variant for the GitHub URL body.
func (l *LiveSnapshot) Short() string {
	return strings.Join([]string{l.Header(), "", "## Playing right now", l.Playing, ""}, "\n")
}

// Full is the report variant.
func (l *LiveSnapshot) Full() string {
	lines := []string{l.Header(), "", "## Playing right now", l.Playing, ""}
	if l.RoutingLog != "" {
		lines = append(lines, "## Routing log (last lines mentioning Redirect/move/default/link)",
			"```", l.RoutingLog, "```", "")
	}
	return strings.Join(lines, "\n")
}

// FilterRoutingLog is filter_routing_log(text, 50).
func FilterRoutingLog(text string, limit int) string {
	var hits []string
	for _, ln := range splitlines(text) {
		if routingLogRE.MatchString(ln) {
			hits = append(hits, ln)
		}
	}
	return strings.Join(lastN(hits, limit), "\n")
}

// PlaybackStream is one pulsectl sink-input as _describe_playing reads it.
type PlaybackStream struct {
	Sink   int64
	Corked bool
	Props  map[string]string
}

// DescribePlaying is _describe_playing: sinks (index → name), the default
// sink name ("" = None) and the playback streams.
func DescribePlaying(sinks map[int64]string, def string, inputs []PlaybackStream) string {
	if def == "" {
		def = "unknown"
	}
	out := []string{"- **Default sink**: `" + def + "`"}
	if len(inputs) == 0 {
		out = append(out, "- (no playback stream at all)")
	}
	for _, si := range inputs {
		app := orStr(orStr(si.Props["application.name"], si.Props["media.name"]), "?")
		sink, ok := sinks[si.Sink]
		if !ok {
			sink = fmt.Sprintf("#%d", si.Sink)
		}
		state := "running"
		if si.Corked {
			state = "corked"
		}
		out = append(out, "- `"+app+"` -> `"+sink+"` ("+state+")")
	}
	return strings.Join(out, "\n")
}

// pulseState reads what pulsectl would, through pactl's JSON output (the Go
// port's pulsectl, see internal/pw).
func (s *Sys) pulseState() (map[int64]string, string, []PlaybackStream, error) {
	pactl := func(args ...string) ([]byte, error) {
		r, err := s.run(append([]string{"pactl", "--format=json"}, args...), 10*time.Second)
		if err != nil {
			return nil, err
		}
		if r.Code != 0 {
			return nil, fmt.Errorf("pactl %s: exit %d", strings.Join(args, " "), r.Code)
		}
		return []byte(r.Stdout), nil
	}
	b, err := pactl("list", "sinks")
	if err != nil {
		return nil, "", nil, err
	}
	var sl []struct {
		Index int64  `json:"index"`
		Name  string `json:"name"`
	}
	if err := json.Unmarshal(b, &sl); err != nil {
		return nil, "", nil, err
	}
	sinks := map[int64]string{}
	for _, x := range sl {
		sinks[x.Index] = x.Name
	}
	b, err = pactl("info")
	if err != nil {
		return nil, "", nil, err
	}
	var si struct {
		Default *string `json:"default_sink_name"`
	}
	if err := json.Unmarshal(b, &si); err != nil {
		return nil, "", nil, err
	}
	def := ""
	if si.Default != nil {
		def = *si.Default
	}
	b, err = pactl("list", "sink-inputs")
	if err != nil {
		return nil, "", nil, err
	}
	var il []struct {
		Sink       int64          `json:"sink"`
		Corked     bool           `json:"corked"`
		Properties map[string]any `json:"properties"`
	}
	if err := json.Unmarshal(b, &il); err != nil {
		return nil, "", nil, err
	}
	inputs := make([]PlaybackStream, 0, len(il))
	for _, x := range il {
		props := map[string]string{}
		for k, v := range x.Properties {
			if str, ok := v.(string); ok {
				props[k] = str
			}
		}
		inputs = append(inputs, PlaybackStream{x.Sink, x.Corked, props})
	}
	return sinks, def, inputs, nil
}

// playingNow is _playing_now; never fails.
func (s *Sys) playingNow() string {
	sinks, def, inputs, err := s.pulseState()
	if err == nil {
		return DescribePlaying(sinks, def, inputs)
	}
	fallback := s.runOut([]string{"pactl", "list", "sink-inputs", "short"}, 5*time.Second)
	d := orStr(s.runOut([]string{"pactl", "get-default-sink"}, 5*time.Second), "unknown")
	body := orStr(fallback, "(playback streams unavailable: PulseError("+pyRepr(err.Error())+"))")
	return "- **Default sink**: `" + d + "`\n```\n" + body + "\n```"
}

func (s *Sys) routingLog() string {
	raw := s.runOut([]string{"journalctl", "--user", "-u", "arctis-manager.service",
		"-n", "1000", "--no-pager", "--output=short"}, 5*time.Second)
	return FilterRoutingLog(raw, 50)
}

// CollectLiveSnapshot is collect_live_snapshot().
func (s *Sys) CollectLiveSnapshot() *LiveSnapshot {
	return &LiveSnapshot{
		TakenAt:    s.now().In(s.loc()).Format("2006-01-02 15:04:05"),
		Playing:    s.playingNow(),
		RoutingLog: s.routingLog(),
	}
}

// ── the report ─────────────────────────────────────────────────────────────

// FormatBugReport is format_bug_report(traceback, live_snapshot).
func (s *Sys) FormatBugReport(traceback string, live *LiveSnapshot) string {
	return s.FormatInfo(s.CollectSystemInfo(), traceback, live)
}

func section(lines []string, title string, body ...string) []string {
	lines = append(lines, title)
	return append(append(lines, body...), "")
}

// FormatInfo is format_bug_report's text for an already collected info.
func (s *Sys) FormatInfo(info *Info, traceback string, live *LiveSnapshot) string {
	lines := []string{
		"## Environment",
		"- **ASM version**: " + info.Version,
		// Go port: the Go runtime version, under the same label.
		"- **Python**: " + info.Python,
		"- **OS**: " + info.Distro + " (kernel " + info.Kernel + ")",
		"- **PipeWire**: " + info.Pipewire,
		"- **Desktop / Session**: " + info.Desktop + " / " + info.SessionType,
		"- **D-Bus session**: `" + info.DbusSession + "`",
		"- **USB monitor backend**: " + info.UsbMonitorBackend,
		"- **Container environment**: " + info.ContainerEnv,
		"- **PIPEWIRE_RUNTIME_DIR**: `" + info.PipewireRuntimeDir + "`",
		"- **PULSE_SERVER**: `" + info.PulseServer + "`",
		"- **PipeWire services**: " + info.PwServiceStatus,
		"- **filter-chain.service**: " + info.FilterChainStatus,
		"- **Default output**: `" + info.DefaultSink + "`",
		"- **Gamescope session**: " + info.GamescopeSession,
		"",
	}
	if live != nil {
		lines = append(lines, live.Full())
	} else {
		lines = append(lines, "## Playing right now", s.playingNow(), "")
	}
	if info.GamescopeSession != "no" {
		lines = append(lines,
			"## Gamescope / Steam Game Mode",
			"<!-- Gamescope session detected.  WirePlumber routing policy in Game Mode",
			"     can repeatedly mis-route loopbacks, causing audio cuts (issue #90). -->",
			"- **Detection**: "+info.GamescopeSession,
			"- **XDG_CURRENT_DESKTOP**: `"+s.getenv("XDG_CURRENT_DESKTOP", "<unset>")+"`",
			"- **XDG_SESSION_DESKTOP**: `"+s.getenv("XDG_SESSION_DESKTOP", "<unset>")+"`",
			"")
	}
	if len(info.LoopbackWatchdogActivity) > 0 {
		keys := make([]string, 0, len(info.LoopbackWatchdogActivity))
		for k := range info.LoopbackWatchdogActivity {
			keys = append(keys, k)
		}
		sort.Strings(keys)
		lines = append(lines,
			"## Loopback watchdog activity (from recent daemon logs)",
			"<!-- Non-zero counts here indicate the watchdog had to intervene.",
			`     High "flapping" or "backing off" counts = issue #90 (Gamescope). -->`,
			"```")
		for _, k := range keys {
			lines = append(lines, fmt.Sprintf("%s: %d", k, info.LoopbackWatchdogActivity[k]))
		}
		lines = append(lines, "```", "")
	}
	if len(info.InstallMethods) > 0 {
		lines = append(lines,
			"## ASM installation(s) detected",
			"<!-- More than one entry below = duplicate install. Run scripts/uninstall.sh to clean up. -->",
			"```")
		for _, m := range info.InstallMethods {
			lines = append(lines, "- "+m)
		}
		lines = append(lines, "```", "")
	}
	if len(info.PythonLibs) > 0 {
		// Go port: the Go modules of this build, under the same heading.
		lines = append(lines, "## Python library versions", "```")
		for _, kv := range info.PythonLibs {
			lines = append(lines, kv.Key+": "+kv.Value)
		}
		lines = append(lines, "```", "")
	}
	if traceback != "" {
		lines = section(lines, "## Crash traceback", "```", strip(traceback), "```")
	}
	if info.DeviceStatus != "" {
		lines = section(lines, "## Device status (what the daemon decodes)", "```json", info.DeviceStatus, "```")
	}
	if info.UsbHID != "" {
		lines = section(lines, "## USB HID devices", "```", info.UsbHID, "```")
	}
	if info.UsbTransport != "" {
		lines = section(lines, "## USB access (libusb or hidraw)", "```", info.UsbTransport, "```")
	}
	if info.UsbResumeReset != "" {
		lines = section(lines, "## USB resume/reset state (issue #238)", "```", info.UsbResumeReset, "```")
	}
	if info.PwCards != "" {
		lines = section(lines, "## PipeWire audio cards", "```", info.PwCards, "```")
	}
	if info.PwSinks != "" {
		lines = section(lines, "## PipeWire sinks", "```", info.PwSinks, "```")
	}
	if info.PwSources != "" {
		lines = section(lines, "## PipeWire sources", "```", info.PwSources, "```")
	}
	lines = append(lines,
		"## PipeWire — Arctis nodes",
		"<!-- Empty while the USB section above shows the headset = PipeWire",
		"     does not see the device (common in Distrobox when the PipeWire",
		"     sockets are not forwarded into the container). -->",
		"```",
		orStr(info.PwArctisNodes, "(none — PipeWire does not see any Arctis node)"),
		"```",
		"",
		"## Audio graph — node states and links",
		"<!-- The whole audio graph, not just Arctis nodes, on purpose: a second",
		`     unrelated output in the same state as the headset distinguishes "ASM`,
		`     holds this device" from "this machine never suspends anything".`,
		"     state=running with nothing playing means something is driving the",
		"     device; the links say what. Routing props in [brackets] show whether",
		"     the on-disk config reached the running graph. -->",
		"```",
		orStr(info.PwAudioGraph, "(not collected)"),
		"```",
		"",
		"## PipeWire clients and their access level",
		"<!-- Cross-reference with client.id in the graph above. A link is",
		"     refused when the client owning either end cannot see the other",
		"     node, so this is where a refused link is explained. Any",
		"     pipewire.sec.* field means a security context is restricting",
		"     that client. -->",
		"```",
		orStr(info.PwClients, "(not collected)"),
		"```",
		"",
		"## Nodes actually processing audio (`pw-top`)",
		"<!-- Connected is not the same as running. The ERR column is the xrun",
		"     counter: sustained xruns on the surround chain are audible as",
		"     crackling (#183). -->",
		"```",
		orStr(info.PwTop, "(not collected)"),
		"```",
		"",
		"## ALSA PCM state (kernel view)",
		"<!-- The layer below PipeWire. A PCM still open here while the graph",
		"     looks idle means something holds the device at the ALSA level. -->",
		"```",
		orStr(info.AlsaPcmState, "(not collected)"),
		"```",
		"",
		"## ASM settings (redacted)",
		`<!-- Spatial Audio, HRIR choice, "make the headset the default output",`,
		"     forced quantum: each of these has had to be asked for by hand in a",
		"     recent issue. City, tokens and e-mail are stripped. -->",
		"```json",
		orStr(info.AsmSettings, "(not collected)"),
		"```",
		"",
	)
	if info.DeviceYamlOverrides != "" {
		lines = section(lines, "## User device YAML overrides",
			"<!-- A stale copy here shadows the packaged profile and can hide a",
			"     product id added by a later release (#146). Usually empty. -->",
			"```", info.DeviceYamlOverrides, "```")
	}
	if info.Wpctl != "" {
		lines = section(lines, "## WirePlumber (`wpctl status`)", "```", tail(info.Wpctl, 3000), "```")
	}
	if info.WpRestoreStreamArctis != "" {
		lines = section(lines, "## WirePlumber restore-stream — Arctis targets",
			"<!-- A stored target pointing at alsa_output...analog-stereo here is the",
			"     restore-stream poison that pins the loopback to the physical sink",
			"     and drives the endless mislink loop (#100). Fix: stop wireplumber,",
			"     remove the Arctis lines from ~/.local/state/wireplumber/restore-stream,",
			"     restart wireplumber. -->",
			"```", info.WpRestoreStreamArctis, "```")
	}
	safe, active, disabled := info.FilterChainSafeMode, info.FilterChainConfActive, info.FilterChainConfDisabled
	if safe != "" || active != "" || disabled != "" {
		present := map[string]bool{}
		for _, l := range splitlines(active) {
			present[l] = true
		}
		var missing []string
		for _, e := range []string{"sonar-chat-eq.conf", "sonar-game-eq.conf", "sonar-media-eq.conf", "sonar-output-eq.conf"} {
			if !present[e] {
				missing = append(missing, e)
			}
		}
		lines = append(lines,
			"## Filter-chain safe mode & config presence",
			"<!-- Safe mode ARMED suppresses EQ config regeneration (#88): missing",
			"     sonar-*-eq.conf below means those EQ nodes never load and every",
			"     loopback orphans on an absent target = no audio. Recovery: reset",
			"     safe mode from the app (re-enables EQ), then restart the daemon. -->",
			"- **Safe mode**: "+orStr(safe, "(unknown)"))
		if len(missing) > 0 {
			lines = append(lines, "- ⚠️ **Missing EQ configs (no audio on these channels)**: `"+strings.Join(missing, ", ")+"`")
		}
		lines = append(lines,
			"",
			"`filter-chain.conf.d/` (active — read by `filter-chain.service`):",
			"```",
			orStr(active, "(empty — no ASM filter-chain configs loaded)"),
			"```",
			"`filter-chain.conf.d.disabled/` (moved aside by ASM safe mode):",
			"```",
			orStr(disabled, "(none)"),
			"```",
			"",
			"`pipewire.conf.d/` (read by the pipewire daemon itself):",
			"<!-- A filter-chain declared here loads IN ADDITION to the ones",
			"     filter-chain.service already loads from the directory above.",
			"     Both copies answer to the same node.name, so every route ASM",
			"     sets by name becomes ambiguous and the audio stops at the",
			"     virtual sink: meters move, headset stays silent (#205).",
			"     Check this against the duplicate-name warning in the graph. -->",
			"```",
			orStr(info.PipewireConfD, "(no drop-ins)"),
			"```",
			"")
	}
	if info.ClipsCapture != "" {
		lines = section(lines, "## Clips — how it can capture this screen",
			"<!-- Clips takes one of two routes and they fail for different",
			"     reasons. With a ScreenCast portal it asks the portal, which is",
			"     what gives window and multi-monitor selection. Without one —",
			"     xdg-desktop-portal-gtk, so XFCE/MATE/Cinnamon — it captures X11",
			"     directly. Neither works on Wayland with no portal (#214). -->",
			"```", info.ClipsCapture, "```")
	}
	if len(info.UdevPaths) > 0 || info.UdevContent != "" {
		valid := "?"
		if info.UdevValid != nil {
			if *info.UdevValid {
				valid = "✅ valid"
			} else {
				valid = "❌ invalid/missing"
			}
		}
		lines = section(lines, "## udev rules",
			"- `is_udev_rules_valid()`: "+valid,
			"- Paths present: `"+reprList(info.UdevPaths)+"`",
			"```",
			orStr(head(info.UdevContent, 6000), "(no rules file present on disk)"),
			"```")
	}
	if info.UsbAccess != "" {
		lines = section(lines, "## USB device access",
			"<!-- Read straight from sysfs and the device node, so this section",
			"     still fills in when ASM cannot open the device at all, which is",
			"     the case every permission report is about (#190).",
			`     "writable ... NO" with a rules file present and no named ACL`,
			"     entry = the rules did not reach THIS device (udev ran after the",
			"     dongle enumerated); replugging it, or `udevadm trigger`, applies",
			"     them. No SteelSeries device listed at all = nothing for the",
			"     rules to match, and the problem is upstream of ASM. -->",
			"```", head(info.UsbAccess, 6000), "```")
	}
	if info.Logs != "" {
		lines = section(lines, "## Recent daemon logs", "```", tail(info.Logs, 4000), "```")
	}
	if info.JournalctlPipewire != "" {
		lines = section(lines, "## PipeWire logs (`journalctl --user -u pipewire`, last 20)", "```", tail(info.JournalctlPipewire, 3000), "```")
	}
	if info.JournalctlFilterChain != "" {
		lines = section(lines, "## filter-chain logs (`journalctl --user -u filter-chain`, last 80)", "```", tail(info.JournalctlFilterChain, 6000), "```")
	}
	for _, k := range []struct{ v, title string }{{info.KernelUsbAudio, "this boot"}, {info.KernelUsbAudioPrev, "previous boot"}} {
		lines = section(lines, "## Kernel USB/sound messages ("+k.title+")", "```",
			orStr(k.v, "(none — or kernel journal unreadable: needs the systemd-journal/wheel group and a persistent journal)"),
			"```")
	}
	if info.CoredumpFilterChain != "" {
		lines = section(lines, "## filter-chain coredump backtrace (`coredumpctl info pipewire`)",
			"<!-- Captured from the systemd coredump store. Empty on non-systemd",
			"     distros or when no coredump was recorded. -->",
			"```", tail(info.CoredumpFilterChain, 6000), "```")
	}
	if info.StreamerMode != "" {
		lines = section(lines, "## Streamer mode", "```", info.StreamerMode, "```")
	}
	if info.FilterChainConfs != "" {
		lines = section(lines, "## ASM filter-chain configs (`~/.config/pipewire/filter-chain.conf.d/`)",
			"<!-- A LADSPA plugin referenced here but absent on the host filesystem",
			"     is the most likely segfault cause (issue #88). -->",
			"", info.FilterChainConfs)
	}
	lines = append(lines, reproTail...)
	return strings.Join(lines, "\n")
}

var reproTail = []string{
	"## Steps to reproduce",
	"<!-- Describe what you were doing when the bug occurred -->",
	"",
	"## Expected behavior",
	"",
	"## Actual behavior",
}

// FormatBugReportShort is format_bug_report_short(traceback, attachment,
// live_snapshot) ("" = no attachment).
func (s *Sys) FormatBugReportShort(traceback, attachment string, live *LiveSnapshot) string {
	return s.FormatInfoShort(s.CollectSystemInfo(), traceback, attachment, live)
}

// FormatInfoShort is format_bug_report_short for an already collected info.
func (s *Sys) FormatInfoShort(info *Info, traceback, attachment string, live *LiveSnapshot) string {
	var libs []string
	for _, kv := range info.PythonLibs {
		if !strings.HasPrefix(kv.Value, "(") {
			libs = append(libs, kv.Key+"="+kv.Value)
		}
	}
	lines := []string{
		"## Environment",
		"- **ASM version**: " + info.Version,
		"- **Python**: " + info.Python,
		"- **OS**: " + info.Distro + " (kernel " + info.Kernel + ")",
		"- **PipeWire**: " + info.Pipewire,
		"- **Desktop / Session**: " + info.Desktop + " / " + info.SessionType,
		"- **USB monitor backend**: " + info.UsbMonitorBackend,
		"- **Container environment**: " + info.ContainerEnv,
		"- **Install methods**: " + orStr(strings.Join(info.InstallMethods, ", "), "?"),
		"",
		"## Library versions",
		strings.Join(libs, ", "),
		"",
	}
	if live != nil {
		lines = append(lines, live.Short())
	}
	if traceback != "" {
		tb := strings.Join(lastN(splitlines(strip(traceback)), 30), "\n")
		lines = section(lines, "## Crash traceback (last 30 lines)", "```", tb, "```")
	}
	if attachment != "" {
		lines = section(lines, "## Full diagnostic",
			"> Drag-and-drop **`"+filepath.Base(attachment)+"`** into the issue editor below.",
			"> File location on disk: `"+attachment+"`",
			"> Contains: USB tree, udev rules, PA/PW sinks, WirePlumber state, journalctl logs.")
	}
	lines = append(lines, reproTail...)
	return strings.Join(lines, "\n")
}

// ReportsDir is ~/.cache/arctis-sound-manager/reports.
func (s *Sys) ReportsDir() string {
	return filepath.Join(s.Home, ".cache", "arctis-sound-manager", "reports")
}

// WriteReportFile writes text to reports/bug-report-<stamp>.md (the path
// write_full_report_to_file picks) and returns the path.
func (s *Sys) WriteReportFile(text string) (string, error) {
	dir := s.ReportsDir()
	if err := s.mkdirAll(dir); err != nil {
		return "", err
	}
	path := filepath.Join(dir, "bug-report-"+s.now().In(s.loc()).Format("20060102-150405")+".md")
	return path, s.writeFile(path, []byte(text))
}

// WriteFullReportToFile is write_full_report_to_file(traceback, live).
func (s *Sys) WriteFullReportToFile(traceback string, live *LiveSnapshot) (string, error) {
	return s.WriteReportFile(s.FormatBugReport(traceback, live))
}

// IsGhCliReady is is_gh_cli_ready(): gh installed (`which gh`) and
// authenticated (`gh auth status`).
func (s *Sys) IsGhCliReady() bool {
	r, err := s.run([]string{"which", "gh"}, 2*time.Second)
	if err != nil || r.Code != 0 || strip(r.Stdout) == "" {
		return false
	}
	r, err = s.run([]string{"gh", "auth", "status"}, 4*time.Second)
	return err == nil && r.Code == 0
}

// SubmitViaGhCli is submit_via_gh_cli: secret gist with the full report,
// then the issue linking to it. Returns the issue URL, "" on any failure.
func (s *Sys) SubmitViaGhCli(title, shortBody, fullReportPath, repo string) string {
	if repo == "" {
		repo = DefaultRepo
	}
	gist, err := s.run([]string{"gh", "gist", "create", "--filename", filepath.Base(fullReportPath),
		"--desc", "Arctis Sound Manager — " + title, fullReportPath}, 15*time.Second)
	if err != nil || gist.Code != 0 {
		return ""
	}
	gl := splitlines(strip(gist.Stdout))
	if len(gl) == 0 {
		return ""
	}
	gistURL := strip(gl[len(gl)-1])
	if !strings.HasPrefix(gistURL, "https://") {
		return ""
	}
	body := shortBody + "\n\n## Full diagnostic (gist)\n" + gistURL + "\n"
	issue, err := s.run([]string{"gh", "issue", "create", "--repo", repo,
		"--label", "bug", "--title", title, "--body", body}, 15*time.Second)
	if err != nil || issue.Code != 0 {
		return ""
	}
	for _, line := range splitlines(strip(issue.Stdout)) {
		line = strip(line)
		if strings.HasPrefix(line, "https://") && strings.Contains(line, "/issues/") {
			return line
		}
	}
	return ""
}

// GithubIssueURL is github_issue_url(title, body) ("" = no body).
func GithubIssueURL(title, body string) string {
	params := "labels=bug&title=" + quote(title)
	if body != "" {
		params += "&body=" + quote(body)
	}
	return GithubIssuesURL + "?" + params
}

// ── crash file ─────────────────────────────────────────────────────────────

// CrashReportFile is CRASH_REPORT_FILE.
func (s *Sys) CrashReportFile() string {
	return filepath.Join(s.Home, ".config", "arctis_manager", "crash_report.json")
}

// isoformat is datetime.isoformat() of a naive local time.
func isoformat(t time.Time) string {
	if t.Nanosecond()/1000 == 0 {
		return t.Format("2006-01-02T15:04:05")
	}
	return t.Format("2006-01-02T15:04:05.000000")
}

// CrashReportJSON is the file write_crash_report writes.
func (s *Sys) CrashReportJSON(traceback, source string) string {
	o := pwconf.NewObject()
	o.Set("timestamp", isoformat(s.now().In(s.loc())))
	o.Set("source", source)
	o.Set("traceback", traceback)
	o.Set("version", s.Version)
	return pwconf.JSONDumpsIndent2(o)
}

// WriteCrashReport is write_crash_report (traceback already formatted;
// source "gui" by default). Errors are swallowed, like Python.
func (s *Sys) WriteCrashReport(traceback, source string) {
	if source == "" {
		source = "gui"
	}
	path := s.CrashReportFile()
	if s.mkdirAll(filepath.Dir(path)) != nil {
		return
	}
	_ = s.writeFile(path, []byte(s.CrashReportJSON(traceback, source)))
}

// ReadCrashReport is read_crash_report(): the crash left by a previous
// session (ordered dict), or nil. One recorded by another version than the
// running one is dropped (and the file cleared).
func (s *Sys) ReadCrashReport() *pwconf.Object {
	path := s.CrashReportFile()
	if !s.exists(path) {
		return nil
	}
	t, err := s.readText(path)
	if err != nil {
		return nil
	}
	v, err := pwconf.JSONLoads(t)
	if err != nil {
		return nil
	}
	rep := obj(v)
	if rep == nil {
		return nil
	}
	crashedOn := rep.Get("version", "")
	running := s.Version
	if pwconf.Truthy(crashedOn) && pyStr(crashedOn) != running && running != "" && running != "dev" {
		s.ClearCrashReport()
		return nil
	}
	return rep
}

// ClearCrashReport is clear_crash_report().
func (s *Sys) ClearCrashReport() { _ = s.remove(s.CrashReportFile()) }

// ToGo turns a json.loads value (ordered dicts) into plain Go values for
// encoding/json.
func ToGo(v any) any {
	switch x := v.(type) {
	case pwconf.Int:
		return json.Number(pyRepr(x))
	case []any:
		out := make([]any, len(x))
		for i, e := range x {
			out[i] = ToGo(e)
		}
		return out
	case *pwconf.Object:
		if x == nil {
			return nil
		}
		m := make(map[string]any, x.Len())
		for _, k := range x.Keys {
			m[k] = ToGo(x.M[k])
		}
		return m
	}
	return v
}
