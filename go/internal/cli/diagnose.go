package cli

import (
	"errors"
	"fmt"
	"io"
	"os"
	"strings"
	"time"

	"github.com/loteran/arctis-sound-manager/go/internal/bugreport"
	"github.com/loteran/arctis-sound-manager/go/internal/pwconf"
	"github.com/loteran/arctis-sound-manager/go/internal/pyfmt"
)

// ── diagnose.py ─────────────────────────────────────────────────────────────

var arctisPatterns = []string{"arctis", "1038", "steelseries"}

func diagSection(title, body string) string {
	bar := strings.Repeat("=", 72)
	return "\n" + bar + "\n== " + title + "\n" + bar + "\n" + strings.TrimRightFunc(body, pyfmt.IsSpace) + "\n"
}

// pyTimeout is f'{timeout}s' for a float or int timeout.
func pyTimeout(t time.Duration, isFloat bool) string {
	s := t.Seconds()
	if isFloat {
		return pyfmt.Float(s)
	}
	return fmt.Sprintf("%d", int(s))
}

// diagRun is diagnose._run.
func (r *runCtx) diagRun(cmd []string, timeout time.Duration, floatTimeout bool) string {
	if len(cmd) == 0 || r.env.Which(cmd[0]) == "" {
		return "(skipped: " + cmd[0] + " not in PATH)"
	}
	res, err := r.env.RunCapture(cmd, timeout)
	if errors.Is(err, ErrTimeout) {
		return "(timed out after " + pyTimeout(timeout, floatTimeout) + "s: " + strings.Join(cmd, " ") + ")"
	}
	if err != nil {
		return "(error: " + osErrRepr(err) + ")"
	}
	out := res.Stdout
	if res.Stderr != "" {
		out += "\n(stderr) " + res.Stderr
	}
	return out
}

func (r *runCtx) run5(cmd ...string) string { return r.diagRun(cmd, 5*time.Second, true) }

func (r *runCtx) envOr(k, def string) string {
	if v, ok := r.getenv(k); ok {
		return v
	}
	return def
}

// owningPackage is bug_reporter._owning_package.
func (r *runCtx) owningPackage() string {
	mp := r.env.ModulePath
	for _, q := range []struct {
		mgr  string
		argv []string
	}{
		{"rpm", []string{"rpm", "-qf", "--qf", "%{NAME} %{VERSION}-%{RELEASE} vendor=%{VENDOR}", mp}},
		{"pacman", []string{"pacman", "-Qoq", mp}},
		{"dpkg", []string{"dpkg", "-S", mp}},
	} {
		res, err := r.env.RunCapture(q.argv, 3*time.Second)
		if err != nil || res.Code != 0 || pyfmt.Strip(res.Stdout) == "" {
			continue
		}
		out := pyfmt.Splitlines(pyfmt.Strip(res.Stdout))[0]
		if q.mgr == "dpkg" {
			out, _, _ = strings.Cut(out, ":")
		}
		return "owned-by[" + q.mgr + "]=" + out
	}
	return ""
}

func (r *runCtx) sectionVersions() string {
	pkg := r.owningPackage()
	if pkg == "" {
		pkg = "(not from a distro package)"
	}
	distro := r.run5("cat", "/etc/os-release")
	if distro == "" {
		distro = "(no /etc/os-release)"
	}
	sess := pwconf.NewObject()
	sess.Set("XDG_CURRENT_DESKTOP", r.envOr("XDG_CURRENT_DESKTOP", "<unset>"))
	sess.Set("XDG_SESSION_TYPE", r.envOr("XDG_SESSION_TYPE", "<unset>"))
	sess.Set("WAYLAND_DISPLAY", r.envOr("WAYLAND_DISPLAY", "<unset>"))
	sess.Set("DISPLAY", r.envOr("DISPLAY", "<unset>"))
	sess.Set("DBUS_SESSION", r.envOr("DBUS_SESSION_BUS_ADDRESS", "<unset>"))
	o := pwconf.NewObject()
	o.Set("asm_version", r.env.Version)
	o.Set("package", pkg)
	o.Set("python", r.env.RuntimeVer)
	o.Set("platform", r.env.PlatformDesc())
	o.Set("distro", distro)
	o.Set("kernel", r.env.Kernel())
	o.Set("hostname", r.env.Hostname())
	o.Set("session", sess)
	return jsonIndent2(o)
}

func (r *runCtx) sectionLsusb() string {
	raw := r.run5("lsusb", "-d", "1038:")
	if strings.Contains(raw, "skipped") || pyfmt.Strip(raw) == "" {
		var entries []string
		for _, d := range r.findUSB(0x1038) {
			entries = append(entries, fmt.Sprintf("  vid=0x%04x pid=0x%04x bus=%d address=%d", d.vendor, d.prod, d.bus, d.address))
		}
		if len(entries) > 0 {
			raw = strings.Join(entries, "\n")
		} else {
			raw = "(no SteelSeries vendor 0x1038 device on the bus)"
		}
	}
	return raw
}

func pyBool(b bool) string {
	if b {
		return "True"
	}
	return "False"
}

func (r *runCtx) sectionUdev() string {
	var b strings.Builder
	b.WriteString("Searched paths:\n")
	for _, g := range []struct {
		label string
		paths []string
	}{
		{"main access/power rules", r.env.UdevRulesPaths},
		{"early uaccess ACL rules", r.env.UdevUaccessRulesPaths},
	} {
		b.WriteString("  " + g.label + ":\n")
		for _, p := range g.paths {
			if exists(p) {
				st, err := os.Stat(p)
				if err != nil {
					b.WriteString("    [error]   " + p + " (" + osErrRepr(err) + ")\n")
				} else {
					fmt.Fprintf(&b, "    [present] %s (%d bytes)\n", p, st.Size())
				}
			} else {
				b.WriteString("    [missing] " + p + "\n")
			}
		}
	}
	b.WriteString("\nis_udev_rules_valid(): " + pyBool(r.env.UdevRulesValid()) + "\n")
	for _, p := range append(append([]string{}, r.env.UdevRulesPaths...), r.env.UdevUaccessRulesPaths...) {
		if !exists(p) {
			continue
		}
		b.WriteString("\nRules file (" + p + "):\n")
		c, err := os.ReadFile(p)
		if err != nil {
			b.WriteString("\n(could not read " + p + ": " + osErrRepr(err) + ")")
			continue
		}
		b.WriteString(strings.ToValidUTF8(string(c), "�"))
	}
	return b.String()
}

func (r *runCtx) sectionPulseaudio() string {
	var b strings.Builder
	sinks, err := r.pulseList("sinks")
	if err != nil {
		return "(could not connect: PulseError(" + pyfmt.ReprString(err.Error()) + "))"
	}
	fmt.Fprintf(&b, "PulseAudio sinks (%d):\n", len(sinks))
	for _, s := range sinks {
		b.WriteString("  - " + s.Name + "  (" + s.Description + ")\n")
	}
	sources, err := r.pulseList("sources")
	if err != nil {
		b.WriteString("(could not connect: PulseError(" + pyfmt.ReprString(err.Error()) + "))")
		return b.String()
	}
	fmt.Fprintf(&b, "\nSources (%d):\n", len(sources))
	if len(sources) > 30 {
		sources = sources[:30]
	}
	for _, s := range sources {
		b.WriteString("  - " + s.Name + "  (" + s.Description + ")\n")
	}
	return b.String()
}

func (r *runCtx) sectionJournalctl() string {
	return r.diagRun([]string{"journalctl", "--user", "-u", "arctis-manager.service", "-n", "100", "--no-pager"}, 8*time.Second, true)
}

func containsAny(s string, pats []string) bool {
	for _, p := range pats {
		if strings.Contains(s, p) {
			return true
		}
	}
	return false
}

// filterArctisBlocks is _filter_arctis_blocks.
func filterArctisBlocks(raw, header string) string {
	var blocks []string
	sep := "\n" + header + " #"
	rest := raw
	for {
		i := strings.Index(rest, sep)
		if i < 0 {
			blocks = append(blocks, rest)
			break
		}
		blocks = append(blocks, rest[:i])
		rest = rest[i+1:]
	}
	var kept []string
	for _, b := range blocks {
		if containsAny(strings.ToLower(b), arctisPatterns) {
			kept = append(kept, b)
		}
	}
	out := pyfmt.Strip(strings.Join(kept, "\n"))
	if out == "" {
		return "(no Arctis-related " + strings.ToLower(header) + " found)"
	}
	return out
}

// pyLower is str.lower() for the ASCII-escaped JSON text.
func pyLower(s string) string { return strings.ToLower(s) }

func (r *runCtx) pwDumpArctis() string {
	if r.env.Which("pw-dump") != "" {
		raw := r.diagRun([]string{"pw-dump"}, 5*time.Second, true)
		v, err := pwconf.JSONLoads(raw)
		if err != nil {
			return "(pw-dump output not parseable: " + pyJSONDecodeRepr(raw) + ")"
		}
		var objects []any
		switch x := v.(type) {
		case []any:
			objects = x
		case *pwconf.Object:
			// Iterating a dict gives its keys: a key that matches a pattern
			// then fails on str.get.
			for _, k := range x.Keys {
				if containsAny(pyLower(pyDumps(k)), arctisPatterns) {
					panic(sectionFail{`AttributeError("'str' object has no attribute 'get'")`})
				}
			}
		case string:
			// Single characters never match a pattern.
		default:
			panic(sectionFail{"TypeError(\"'" + pyTypeName(v) + "' object is not iterable\")"})
		}
		var lines []string
		for _, obj := range objects {
			if !containsAny(pyLower(pyDumps(obj)), arctisPatterns) {
				continue
			}
			info := objGetDef(obj, "info", nil)
			if !pyTruthy(info) {
				info = pwconf.NewObject()
			}
			props := objGetDef(info, "props", nil)
			if !pyTruthy(props) {
				props = pwconf.NewObject()
			}
			typ := pyStr(objGetDef(obj, "type", "?"))
			if i := strings.LastIndex(typ, ":"); i >= 0 {
				typ = typ[i+1:]
			}
			name := objGetDef(props, "node.name", nil)
			if !pyTruthy(name) {
				name = objGetDef(props, "device.name", "?")
			}
			desc := objGetDef(props, "node.description", nil)
			if !pyTruthy(desc) {
				desc = objGetDef(props, "device.description", "")
			}
			lines = append(lines, fmt.Sprintf("  id=%s type=%s name=%s class=%s desc=%s",
				pyStr(objGetDef(obj, "id", nil)), typ, pyStr(name), pyStr(objGetDef(props, "media.class", "?")), pyStr(desc)))
		}
		body := "  (none — PipeWire does not see the device!)"
		if len(lines) > 0 {
			body = strings.Join(lines, "\n")
		}
		return "pw-dump objects matching arctis/1038/steelseries:\n" + body
	}
	raw := r.run5("pactl", "list", "sinks")
	return "(pw-dump not in PATH — falling back to pactl list sinks, Arctis only)\n" + filterArctisBlocks(raw, "Sink")
}

func orS(a, b string) string {
	if a != "" {
		return a
	}
	return b
}

func (r *runCtx) sectionPipewireRuntime() string {
	var b strings.Builder
	b.WriteString("Environment:\n")
	b.WriteString("  container_env:        " + r.containerEnv() + "\n")
	for _, v := range []string{"PIPEWIRE_RUNTIME_DIR", "PULSE_SERVER", "PIPEWIRE_REMOTE", "XDG_RUNTIME_DIR"} {
		b.WriteString("  " + v + ": " + r.envOr(v, "<unset>") + "\n")
	}
	b.WriteString("\nUser services (systemctl --user is-active):\n")
	if r.env.Which("systemctl") != "" {
		for _, u := range []string{"pipewire", "pipewire-pulse", "wireplumber", "filter-chain"} {
			b.WriteString("  " + u + ": " + pyfmt.Strip(r.run5("systemctl", "--user", "is-active", u)) + "\n")
		}
	} else {
		b.WriteString("  (skipped: systemctl not in PATH)\n")
	}
	b.WriteString("\n--- pactl list sinks short ---\n")
	b.WriteString(r.run5("pactl", "list", "sinks", "short"))
	b.WriteString("\n--- pactl list sources short (Arctis only) ---\n")
	sources := r.run5("pactl", "list", "sources", "short")
	if strings.Contains(sources, "skipped") {
		b.WriteString(sources)
	} else {
		var kept []string
		for _, l := range pyfmt.Splitlines(sources) {
			if containsAny(strings.ToLower(l), arctisPatterns) {
				kept = append(kept, l)
			}
		}
		b.WriteString(orS(strings.Join(kept, "\n"), "(no Arctis source)"))
	}
	b.WriteString("\n\n--- pactl list sink-inputs short (playback streams) ---\n")
	b.WriteString(orS(r.run5("pactl", "list", "sink-inputs", "short"), "(none)"))
	b.WriteString("\n\n--- pactl list source-outputs short (capture streams) ---\n")
	b.WriteString(orS(r.run5("pactl", "list", "source-outputs", "short"), "(none)"))
	b.WriteString("\n\n--- pactl list sinks (Arctis only, full) ---\n")
	full := r.run5("pactl", "list", "sinks")
	if strings.Contains(full, "skipped") {
		b.WriteString(full)
	} else {
		b.WriteString(filterArctisBlocks(full, "Sink"))
	}
	b.WriteString("\n\n--- pw-dump (Arctis objects) ---\n")
	b.WriteString(r.pwDumpArctis())
	b.WriteString("\n\n--- wpctl status ---\n")
	b.WriteString(r.run5("wpctl", "status"))
	b.WriteString("\n\n--- journalctl --user -u pipewire (last 20) ---\n")
	b.WriteString(r.run5("journalctl", "--user", "-u", "pipewire", "-n", "20", "--no-pager"))
	b.WriteString("\n\n--- journalctl --user -u filter-chain (last 30) ---\n")
	b.WriteString(r.run5("journalctl", "--user", "-u", "filter-chain", "-n", "30", "--no-pager"))
	return b.String()
}

// pwObjects is bug_reporter._pw_objects.
func (r *runCtx) pwObjects() []any {
	if r.env.Which("pw-dump") == "" {
		return nil
	}
	res, err := r.env.RunCapture([]string{"pw-dump"}, 8*time.Second)
	if err != nil {
		return nil
	}
	return bugreport.ParsePwDump(pyfmt.Strip(res.Stdout))
}

// bugInfo is the file-only part of bug_reporter.collect_system_info()
// (settings, device YAML overrides, ALSA PCM state): the shared bugreport
// port with every command and D-Bus probe switched off.
func (r *runCtx) bugInfo() *bugreport.Info {
	s := r.env.BugReport()
	s.Run = func([]string, time.Duration) (bugreport.Result, error) {
		return bugreport.Result{}, errors.New("not run")
	}
	s.Which = func(string) (string, bool) { return "", false }
	s.ExpectedPIDs = func() []int { return nil }
	s.General = func() map[string]any { return nil }
	s.ScreenCastPortal = func() bool { return false }
	s.LibVersions = func() []bugreport.KV { return nil }
	s.Kernel = func() string { return "" }
	return s.CollectSystemInfo()
}

func (r *runCtx) sectionAudioGraph(alsa string) string {
	objs := r.pwObjects()
	parts := []string{bugreport.AudioGraph(objs)}
	parts = append(parts, "\n-- PipeWire clients and their access level --\n"+bugreport.PwClients(objs))
	parts = append(parts, "\n-- default output --\n"+r.run5("pactl", "get-default-sink"))
	parts = append(parts, "\n-- pw-top (one pass) --\n"+r.diagRun([]string{"pw-top", "-b", "-n", "1"}, 15*time.Second, false))
	parts = append(parts, "\n-- ALSA PCM state (kernel view) --\n"+alsa)
	return strings.Join(parts, "\n")
}

// isoformatUTC is datetime.now(timezone.utc).isoformat().
func isoformatUTC(t time.Time) string {
	t = t.UTC()
	s := t.Format("2006-01-02T15:04:05")
	if us := t.Nanosecond() / 1000; us != 0 {
		s += fmt.Sprintf(".%06d", us)
	}
	return s + "+00:00"
}

type diagSec struct {
	title string
	fn    func() string
}

// diagSections is diagnose()'s section table.
func (r *runCtx) diagSections() []diagSec {
	var info *bugreport.Info
	bi := func() *bugreport.Info {
		if info == nil {
			info = r.bugInfo()
		}
		return info
	}
	return []diagSec{
		{"Versions / session", r.sectionVersions},
		{"SteelSeries USB devices (vendor 0x1038)", r.sectionLsusb},
		{"udev rules", r.sectionUdev},
		{"PulseAudio / PipeWire", r.sectionPulseaudio},
		{"PipeWire runtime / container diagnostics", r.sectionPipewireRuntime},
		{"Audio graph — node states and links", func() string { return r.sectionAudioGraph(bi().AlsaPcmState) }},
		{"User device YAML overrides", func() string { return bi().DeviceYamlOverrides }},
		{"Settings (redacted)", func() string { return bi().AsmSettings }},
		{"Journalctl — arctis-manager.service (last 100 lines)", r.sectionJournalctl},
	}
}

// diagnose is diagnose.diagnose.
func (r *runCtx) diagnose(w io.Writer) int { return r.diagnoseWith(w, r.diagSections()) }

func (r *runCtx) diagnoseWith(w io.Writer, sections []diagSec) int {
	io.WriteString(w, "# Arctis Sound Manager — diagnostic dump\n")
	io.WriteString(w, "# Generated: "+isoformatUTC(r.env.Now())+"\n")
	if r.env.Euid == 0 {
		io.WriteString(w, "#\n"+
			"# !! WARNING: this dump was taken as root, so it describes root's session,\n"+
			"#    not yours. PipeWire, settings and device overrides below are those of\n"+
			"#    /root and will look absent or inactive even on a perfectly healthy\n"+
			"#    install. Please re-run WITHOUT sudo:  asm-cli diagnose\n"+
			"#\n")
	}
	for _, s := range sections {
		io.WriteString(w, diagSection(s.title, runSection(s.fn)))
	}
	return 0
}

// sectionFail is an exception raised inside a diagnose section: diagnose()
// replaces the section's body with "(section failed: repr)".
type sectionFail struct{ repr string }

func runSection(fn func() string) (body string) {
	defer func() {
		if v := recover(); v != nil {
			f, ok := v.(sectionFail)
			if !ok {
				panic(v)
			}
			body = "(section failed: " + f.repr + ")"
		}
	}()
	return fn()
}
