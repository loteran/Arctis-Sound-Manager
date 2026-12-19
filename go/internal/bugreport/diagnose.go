package bugreport

import (
	"fmt"
	"path/filepath"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"time"

	"gopkg.in/yaml.v3"

	"github.com/loteran/arctis-sound-manager/go/internal/pwconf"
)

// ── diagnose.py: _section_settings / _section_yamls ────────────────────────

var redactKeyPatterns = []*regexp.Regexp{
	regexp.MustCompile(`(?i)location`),
	regexp.MustCompile(`(?i)city`),
	regexp.MustCompile(`(?i)token`),
	regexp.MustCompile(`(?i)password`),
	regexp.MustCompile(`(?i)email`),
	regexp.MustCompile(`(?i)^weather_lat$`),
	regexp.MustCompile(`(?i)^weather_lon$`),
}

// redactSettings is diagnose._redact_settings.
func redactSettings(o *pwconf.Object) *pwconf.Object {
	out := pwconf.NewObject()
	for _, k := range o.Keys {
		v := o.M[k]
		redact := false
		for _, p := range redactKeyPatterns {
			if p.MatchString(k) {
				redact = true
				break
			}
		}
		switch {
		case redact:
			out.Set(k, "<redacted>")
		case obj(v) != nil:
			out.Set(k, redactSettings(obj(v)))
		default:
			out.Set(k, v)
		}
	}
	return out
}

// xdgConfig is constants._XDG_CONFIG.
func (s *Sys) xdgConfig() string {
	if v, _ := s.env("XDG_CONFIG_HOME"); v != "" {
		return v
	}
	return filepath.Join(s.Home, ".config")
}

// sectionSettings is diagnose._section_settings: general_settings.yaml,
// redacted, as indented JSON.
func (s *Sys) sectionSettings() string {
	path := filepath.Join(s.xdgConfig(), "arctis_manager", "settings", "general_settings.yaml")
	if !s.exists(path) {
		return "(no settings file at " + path + ")"
	}
	b, err := s.readFile(path)
	if err != nil {
		return "(failed to parse " + path + ": " + errRepr(err) + ")"
	}
	data, err := yamlToPy(b)
	if err != nil {
		return "(failed to parse " + path + ": YAMLError(" + pyRepr(err.Error()) + "))"
	}
	if !pwconf.Truthy(data) {
		data = pwconf.NewObject()
	}
	if o := obj(data); o != nil {
		data = redactSettings(o)
	}
	return pwconf.JSONDumpsIndent2(data)
}

// yamlToPy is YAML(typ='safe').load: ordered dicts, Python ints and floats.
func yamlToPy(b []byte) (any, error) {
	var doc yaml.Node
	if err := yaml.Unmarshal(b, &doc); err != nil {
		return nil, err
	}
	if doc.Kind == 0 || len(doc.Content) == 0 {
		return nil, nil
	}
	return nodeToPy(doc.Content[0])
}

func nodeToPy(n *yaml.Node) (any, error) {
	switch n.Kind {
	case yaml.AliasNode:
		return nodeToPy(n.Alias)
	case yaml.MappingNode:
		o := pwconf.NewObject()
		for i := 0; i+1 < len(n.Content); i += 2 {
			k, err := nodeToPy(n.Content[i])
			if err != nil {
				return nil, err
			}
			v, err := nodeToPy(n.Content[i+1])
			if err != nil {
				return nil, err
			}
			o.Set(jsonKey(k), v)
		}
		return o, nil
	case yaml.SequenceNode:
		out := []any{}
		for _, c := range n.Content {
			v, err := nodeToPy(c)
			if err != nil {
				return nil, err
			}
			out = append(out, v)
		}
		return out, nil
	case yaml.ScalarNode:
		switch n.ShortTag() {
		case "!!null":
			return nil, nil
		case "!!bool":
			var b bool
			if err := n.Decode(&b); err != nil {
				return nil, err
			}
			return b, nil
		case "!!int":
			var i int64
			if err := n.Decode(&i); err != nil {
				return n.Value, nil
			}
			return pwconf.Int(strconv.FormatInt(i, 10)), nil
		case "!!float":
			var f float64
			if err := n.Decode(&f); err != nil {
				return nil, err
			}
			return f, nil
		}
		return n.Value, nil
	}
	return nil, nil
}

// jsonKey is how json.dumps writes a non-string dict key.
func jsonKey(k any) string {
	switch x := k.(type) {
	case string:
		return x
	case nil:
		return "null"
	case bool:
		if x {
			return "true"
		}
		return "false"
	}
	return pyStr(k)
}

// invokingUserConfig is constants.INVOKING_USER_CONFIG_FOLDER's base.
func (s *Sys) invokingUserConfig() string {
	if s.Euid != 0 {
		return ""
	}
	uid, _ := s.env("PKEXEC_UID")
	if uid == "" {
		var ok bool
		if uid, ok = s.env("SUDO_UID"); !ok {
			return ""
		}
	}
	n, ok := pyInt(uid)
	if !ok {
		return ""
	}
	home, ok := s.userHome(n)
	if !ok || filepath.Clean(home) == filepath.Clean(s.Home) {
		return ""
	}
	return filepath.Join(home, ".config")
}

// sectionYamls is diagnose._section_yamls.
func (s *Sys) sectionYamls() string {
	var b strings.Builder
	folders := []string{filepath.Join(s.xdgConfig(), "arctis_manager", "devices")}
	if inv := s.invokingUserConfig(); inv != "" {
		folders = append([]string{filepath.Join(inv, "arctis_manager", "devices")}, folders...)
	}
	for _, folder := range folders {
		fmt.Fprintf(&b, "Devices folder: %s\n", folder)
		if s.isDir(folder) {
			for _, f := range s.glob(folder, "*.yaml") {
				size := int64(0)
				if st, err := s.stat(f); err == nil {
					size = st.Size
				}
				fmt.Fprintf(&b, "  - %s (%d bytes)\n", filepath.Base(f), size)
			}
		} else {
			b.WriteString("  (folder absent)\n")
		}
	}
	return b.String()
}

// ── udev_checker.is_udev_rules_valid ───────────────────────────────────────

// UdevRulesPaths / UdevUaccessRulesPaths are constants.UDEV_RULES_PATHS /
// UDEV_UACCESS_RULES_PATHS.
var UdevRulesPaths = []string{
	"/etc/udev/rules.d/91-steelseries-arctis.rules",
	"/usr/lib/udev/rules.d/91-steelseries-arctis.rules",
	"/lib/udev/rules.d/91-steelseries-arctis.rules",
	"/run/udev/rules.d/91-steelseries-arctis.rules",
}

var UdevUaccessRulesPaths = func() []string {
	out := make([]string, len(UdevRulesPaths))
	for i, p := range UdevRulesPaths {
		out[i] = filepath.Join(filepath.Dir(p), "70-steelseries-arctis-uaccess.rules")
	}
	return out
}()

var (
	rulePidRE   = regexp.MustCompile(`(?i)SUBSYSTEM=="usb".*?ATTRS\{idVendor\}=="1038".*?ATTRS\{idProduct\}=="([0-9a-fA-F|]+)"`)
	hidrawPidRE = regexp.MustCompile(`(?i)SUBSYSTEM=="hidraw".*?ATTRS\{idVendor\}=="1038".*?ATTRS\{idProduct\}=="([0-9a-fA-F|]+)"`)
)

func pidsInRules(content, subsystem string) map[int]bool {
	re := rulePidRE
	if subsystem == "hidraw" {
		re = hidrawPidRE
	}
	pids := map[int]bool{}
	for _, raw := range splitlines(content) {
		line, _, _ := strings.Cut(raw, "#")
		if !strings.Contains(line, "uaccess") && !strings.Contains(line, `MODE="0666"`) {
			continue
		}
		m := re.FindStringSubmatch(line)
		if m == nil {
			continue
		}
		for _, tok := range strings.Split(m[1], "|") {
			if n, err := strconv.ParseInt(tok, 16, 64); err == nil {
				pids[int(n)] = true
			}
		}
	}
	return pids
}

type rulesFile struct{ label, content string }

func (s *Sys) localRules(paths []string) []rulesFile {
	var out []rulesFile
	for _, p := range paths {
		if !s.exists(p) {
			continue
		}
		if t, err := s.readText(p); err == nil {
			out = append(out, rulesFile{p, t})
		}
	}
	return out
}

func (s *Sys) hostRules(paths []string) []rulesFile {
	if s.containerEnv() == "native" {
		return nil
	}
	hostExec, ok := s.which("distrobox-host-exec")
	if !ok {
		return nil
	}
	var out []rulesFile
	for _, p := range paths {
		r, err := s.run([]string{hostExec, "cat", p}, 5*time.Second)
		if err != nil {
			break
		}
		if r.Code == 0 && strip(r.Stdout) != "" {
			out = append(out, rulesFile{p + " (host)", r.Stdout})
		}
	}
	return out
}

func effective(found []rulesFile) []rulesFile {
	rank := func(l string) int {
		switch {
		case strings.HasPrefix(l, "/etc/"):
			return 0
		case strings.HasPrefix(l, "/run/"):
			return 1
		}
		return 2
	}
	sorted := append([]rulesFile(nil), found...)
	sort.SliceStable(sorted, func(i, j int) bool { return rank(sorted[i].label) < rank(sorted[j].label) })
	if len(sorted) > 1 {
		sorted = sorted[:1]
	}
	return sorted
}

func subset(a []int, b map[int]bool) bool {
	for _, x := range a {
		if !b[x] {
			return false
		}
	}
	return true
}

// UdevRulesStatus is udev_checker.get_udev_rules_status: "ok", "outdated"
// or "missing".
func (s *Sys) UdevRulesStatus() string {
	seen := map[int]bool{}
	var expected []int
	for _, p := range s.expectedPIDs() {
		if !seen[p] {
			seen[p] = true
			expected = append(expected, p)
		}
	}
	if len(expected) == 0 {
		return "missing"
	}
	anyMain := false
	for _, source := range []func([]string) []rulesFile{s.localRules, s.hostRules} {
		mainRules := effective(source(UdevRulesPaths))
		uaccess := effective(source(UdevUaccessRulesPaths))
		if len(mainRules) > 0 {
			anyMain = true
		}
		for _, f := range mainRules {
			if !subset(expected, pidsInRules(f.content, "usb")) {
				continue
			}
			if !subset(expected, pidsInRules(f.content, "hidraw")) {
				continue
			}
			for _, u := range uaccess {
				if subset(expected, pidsInRules(u.content, "usb")) {
					return "ok"
				}
			}
		}
	}
	if anyMain {
		return "outdated"
	}
	return "missing"
}
