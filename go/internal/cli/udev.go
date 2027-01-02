package cli

import (
	"errors"
	"fmt"
	"io/fs"
	"os"
	"os/user"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
	"time"

	"golang.org/x/sys/unix"
	"gopkg.in/yaml.v3"

	"github.com/loteran/arctis-sound-manager/go/internal/assets"
	"github.com/loteran/arctis-sound-manager/go/internal/pyfmt"
	"github.com/loteran/arctis-sound-manager/go/internal/sonarrt"
	"github.com/loteran/arctis-sound-manager/go/internal/sysdeps"
)

// ── constants.py ────────────────────────────────────────────────────────────

const udevUaccessRulesName = "70-steelseries-arctis-uaccess.rules"

func xdgConfig(home string, lookup func(string) (string, bool)) string {
	if v, _ := lookup("XDG_CONFIG_HOME"); v != "" {
		return v
	}
	return filepath.Join(home, ".config")
}

// invokingUserConfigHome is _invoking_user_config_home().
func invokingUserConfigHome(home string, euid int, lookup func(string) (string, bool)) string {
	if euid != 0 {
		return ""
	}
	uid, _ := lookup("PKEXEC_UID")
	if uid == "" {
		var ok bool
		if uid, ok = lookup("SUDO_UID"); !ok {
			return ""
		}
	}
	n, ok := pyfmt.Int(uid)
	if !ok {
		return ""
	}
	u, err := user.LookupId(strconv.Itoa(n))
	if err != nil || filepath.Clean(u.HomeDir) == filepath.Clean(home) {
		return ""
	}
	return filepath.Join(u.HomeDir, ".config")
}

// defaultDevicesDirs is DEVICES_CONFIG_FOLDER.
func defaultDevicesDirs(home string, euid int, lookup func(string) (string, bool)) []string {
	dirs := []string{filepath.Join(xdgConfig(home, lookup), "arctis_manager", "devices"), assets.Devices()}
	if inv := invokingUserConfigHome(home, euid, lookup); inv != "" {
		dirs = append([]string{filepath.Join(inv, "arctis_manager", "devices")}, dirs...)
	}
	return dirs
}

// ── udev_rules.py ───────────────────────────────────────────────────────────

const (
	ruleTemplate          = `SUBSYSTEM=="usb", ATTRS{idVendor}=="%s", ATTRS{idProduct}=="%s", MODE="0666", TAG+="uaccess", ATTR{power/control}="on", ATTR{power/persist}="0"`
	uaccessRuleTemplate   = `SUBSYSTEM=="usb", ATTRS{idVendor}=="%s", ATTRS{idProduct}=="%s", TAG+="uaccess"`
	hidrawRuleTemplate    = `KERNEL=="hidraw*", SUBSYSTEM=="hidraw", ATTRS{idVendor}=="%s", ATTRS{idProduct}=="%s", MODE="0666"`
	hidrawUaccessTemplate = `KERNEL=="hidraw*", SUBSYSTEM=="hidraw", ATTRS{idVendor}=="%s", ATTRS{idProduct}=="%s", TAG+="uaccess"`
)

type udevDevice struct {
	vid  int
	pids []int
	name string
}

// pyHex4 is f'{n:04x}' (a minus sign for negatives, like Python).
func pyHex4(n int) string {
	if n < 0 {
		return "-" + fmt.Sprintf("%04x", -n)
	}
	return fmt.Sprintf("%04x", n)
}

// yamlInt is int(v) for a YAML scalar (ints, floats truncated, numeric
// strings, booleans).
func yamlInt(n *yaml.Node) (int, error) {
	if n == nil {
		return 0, errors.New("KeyError")
	}
	switch n.ShortTag() {
	case "!!int":
		var i int
		if err := n.Decode(&i); err != nil {
			return 0, err
		}
		return i, nil
	case "!!float":
		var f float64
		if err := n.Decode(&f); err != nil {
			return 0, err
		}
		return int(f), nil
	case "!!bool":
		var b bool
		_ = n.Decode(&b)
		if b {
			return 1, nil
		}
		return 0, nil
	case "!!str":
		if i, ok := pyfmt.Int(n.Value); ok {
			return i, nil
		}
	}
	return 0, fmt.Errorf("invalid literal for int(): %q", n.Value)
}

func mapGet(n *yaml.Node, key string) *yaml.Node {
	if n == nil {
		return nil
	}
	if n.Kind == yaml.DocumentNode && len(n.Content) > 0 {
		n = n.Content[0]
	}
	if n.Kind != yaml.MappingNode {
		return nil
	}
	for i := 0; i+1 < len(n.Content); i += 2 {
		if n.Content[i].Value == key {
			v := n.Content[i+1]
			if v.Kind == yaml.AliasNode {
				v = v.Alias
			}
			return v
		}
	}
	return nil
}

func truthyNode(n *yaml.Node) bool {
	if n == nil {
		return false
	}
	switch n.ShortTag() {
	case "!!null":
		return false
	case "!!bool":
		var b bool
		_ = n.Decode(&b)
		return b
	case "!!int":
		i, _ := yamlInt(n)
		return i != 0
	case "!!float":
		var f float64
		_ = n.Decode(&f)
		return f != 0
	case "!!str":
		return n.Value != ""
	}
	return len(n.Content) > 0
}

// iterYAMLFiles is _iter_yaml_files.
func iterYAMLFiles(paths []string) []string {
	seen := map[string]bool{}
	var out []string
	for _, p := range paths {
		st, err := os.Stat(p)
		if err != nil || !st.IsDir() {
			continue
		}
		entries, err := os.ReadDir(p)
		if err != nil {
			continue
		}
		var names []string
		for _, e := range entries {
			if strings.HasSuffix(e.Name(), ".yaml") {
				names = append(names, filepath.Join(p, e.Name()))
			}
		}
		sort.Strings(names)
		for _, f := range names {
			real, err := filepath.EvalSymlinks(f)
			if err != nil {
				real, _ = filepath.Abs(f)
			}
			if seen[real] {
				continue
			}
			seen[real] = true
			out = append(out, f)
		}
	}
	return out
}

// loadUdevDevices is udev_rules.load_devices. A file that does not parse
// aborts, as in the Python (the error is returned).
func loadUdevDevices(paths []string) ([]udevDevice, error) {
	type key struct {
		vid  int
		name string
	}
	pids := map[key][]int{}
	var order []key
	for _, f := range iterYAMLFiles(paths) {
		b, err := os.ReadFile(f)
		if err != nil {
			return nil, err
		}
		var doc yaml.Node
		if err := yaml.Unmarshal(b, &doc); err != nil {
			return nil, fmt.Errorf("%s: %w", f, err)
		}
		dev := mapGet(&doc, "device")
		if dev == nil {
			return nil, fmt.Errorf("%s: KeyError: 'device'", f)
		}
		if truthyNode(mapGet(dev, "generic")) {
			continue
		}
		vid, err := yamlInt(mapGet(dev, "vendor_id"))
		if err != nil {
			return nil, fmt.Errorf("%s: vendor_id: %w", f, err)
		}
		nameNode := mapGet(dev, "name")
		if nameNode == nil {
			return nil, fmt.Errorf("%s: KeyError: 'name'", f)
		}
		k := key{vid, nameNode.Value}
		if _, ok := pids[k]; !ok {
			pids[k] = []int{}
			order = append(order, k)
		}
		var all []*yaml.Node
		pl := mapGet(dev, "product_ids")
		if pl == nil {
			return nil, fmt.Errorf("%s: KeyError: 'product_ids'", f)
		}
		all = append(all, pl.Content...)
		if cc := mapGet(dev, "charging_case"); truthyNode(cc) {
			if cp := mapGet(cc, "product_ids"); cp != nil {
				all = append(all, cp.Content...)
			}
		}
		for _, n := range all {
			pid, err := yamlInt(n)
			if err != nil {
				return nil, fmt.Errorf("%s: product_ids: %w", f, err)
			}
			dup := false
			for _, x := range pids[k] {
				if x == pid {
					dup = true
					break
				}
			}
			if !dup {
				pids[k] = append(pids[k], pid)
			}
		}
	}
	out := make([]udevDevice, 0, len(order))
	for _, k := range order {
		out = append(out, udevDevice{k.vid, pids[k], k.name})
	}
	return out, nil
}

func renderRules(devs []udevDevice, templates ...string) string {
	lines := []string{"# Generated by Arctis Sound Manager", "", `ACTION=="remove", GOTO="local_end"`}
	for _, d := range devs {
		lines = append(lines, "", "# "+d.name)
		for _, t := range templates {
			for _, pid := range d.pids {
				lines = append(lines, fmt.Sprintf(t, pyHex4(d.vid), pyHex4(pid)))
			}
		}
	}
	lines = append(lines, "", `LABEL="local_end"`, "")
	return strings.Join(lines, "\n")
}

// GenerateRules is udev_rules.generate_rules.
func GenerateRules(paths []string) (string, error) {
	d, err := loadUdevDevices(paths)
	if err != nil {
		return "", err
	}
	return renderRules(d, ruleTemplate, hidrawRuleTemplate), nil
}

// GenerateUaccessRules is udev_rules.generate_uaccess_rules.
func GenerateUaccessRules(paths []string) (string, error) {
	d, err := loadUdevDevices(paths)
	if err != nil {
		return "", err
	}
	return renderRules(d, uaccessRuleTemplate, hidrawUaccessTemplate), nil
}

// ── cli.py: elevation ───────────────────────────────────────────────────────

func (r *runCtx) isGraphical() bool {
	return r.env1("DISPLAY") != "" || r.env1("WAYLAND_DISPLAY") != ""
}

func (r *runCtx) graphicalElevators() []string {
	desktop := strings.ToLower(r.env1("XDG_CURRENT_DESKTOP"))
	var tools []string
	if strings.Contains(desktop, "kde") {
		tools = append(tools, "kdesu", "kdesudo")
	} else if strings.Contains(desktop, "lxqt") {
		tools = append(tools, "lxqt-sudo")
	}
	return append(tools, "pkexec")
}

func isNotFound(err error) bool {
	return errors.Is(err, fs.ErrNotExist) || errors.Is(err, unix.ENOENT)
}

// sudoIt is sudo_it.
func (r *runCtx) sudoIt(command []string) int {
	hasTTY := r.env.StdinIsTTY()
	graphical := r.isGraphical()
	var elevators []string
	switch {
	case hasTTY:
		elevators = append([]string{"sudo"}, r.graphicalElevators()...)
	case graphical:
		elevators = r.graphicalElevators()
	default:
		elevators = []string{"sudo"}
	}
	for _, el := range elevators {
		bin := r.env.Which(el)
		if bin == "" {
			continue
		}
		code, err := r.env.RunInherit(append([]string{bin}, command...), 0)
		if err != nil {
			if isNotFound(err) {
				continue
			}
			r.crash(err)
		}
		if code == 0 {
			return 0
		}
		r.println(fmt.Sprintf("%s failed with code %d.", el, code))
	}
	r.println("No working privilege escalation tool found.")
	if !hasTTY && !graphical {
		r.println("Hint: configure sudoers NOPASSWD or run manually: sudo asm-cli udev write-rules --force --reload")
	}
	return 250
}

// makeElevatedScript is _make_elevated_script.
func (r *runCtx) makeElevatedScript(cmds ...[]string) string {
	f, err := os.CreateTemp(r.env.TempDir, "asm-udev-*.sh")
	if err != nil {
		r.crash(err)
	}
	var b strings.Builder
	b.WriteString("#!/bin/sh\nset -e\n")
	for _, c := range cmds {
		b.WriteString(sysdeps.ShlexJoin(c) + "\n")
	}
	if _, err := f.WriteString(b.String()); err != nil {
		f.Close()
		r.crash(err)
	}
	f.Close()
	if err := os.Chmod(f.Name(), 0o755); err != nil {
		r.crash(err)
	}
	return f.Name()
}

const powerOnScript = "for d in /sys/bus/usb/devices/*/; do " +
	"v=$(cat \"$d/idVendor\" 2>/dev/null); " +
	"[ \"$v\" = 1038 ] && echo on > \"$d/power/control\" 2>/dev/null; " +
	"true; done"

var (
	reloadCmd  = []string{"udevadm", "control", "--reload-rules"}
	triggerCmd = []string{"udevadm", "trigger", "--action=add", "--subsystem-match=usb"}
	powerCmd   = []string{"sh", "-c", powerOnScript}
)

const (
	hostProbeTimeout  = 5 * time.Second
	hostScriptTimeout = 60 * time.Second
)

func (r *runCtx) hostStageDir() string {
	return filepath.Join(r.env.Home, ".cache", "arctis-sound-manager")
}

// containerEnv is bug_reporter._detect_container_env.
func (r *runCtx) containerEnv() string {
	p := &sonarrt.Plugins{LookupEnv: r.env.LookupEnv}
	return p.ContainerEnv()
}

// hostExec is container.host_exec(): nil = no way out, [] = native.
func (r *runCtx) hostExec() []string {
	if r.containerEnv() == "native" {
		return []string{}
	}
	if f := r.env.Which("distrobox-host-exec"); f != "" {
		return []string{f}
	}
	return nil
}

func uaccessRulesPath(rulesPath string) string {
	return filepath.Join(filepath.Dir(rulesPath), udevUaccessRulesName)
}

func (r *runCtx) printManualUdevFix(rulesPath string) {
	name := r.env1("CONTAINER_ID")
	if name == "" {
		name = "<container-name>"
	}
	bar := strings.Repeat("=", 70)
	for _, l := range []string{
		"", bar,
		"Could not install the udev rules automatically.",
		"ASM is running inside a container, and udev rules only take effect",
		"once installed on the HOST. Run this in a terminal on the HOST",
		"(not inside the container):",
		"",
		"  distrobox enter " + name + " -- asm-cli udev dump-rules \\",
		"      | sudo tee " + rulesPath + " >/dev/null",
		"  distrobox enter " + name + " -- asm-cli udev dump-rules --uaccess \\",
		"      | sudo tee " + uaccessRulesPath(rulesPath) + " >/dev/null",
		"  sudo udevadm control --reload-rules",
		"  sudo udevadm trigger --action=add --subsystem-match=usb",
		"",
		"Then unplug and replug the headset.",
		bar,
	} {
		r.println(l)
	}
}

// runScriptOnHost is _run_script_on_host: the exit code, ok=false when
// neither elevator completed it.
func (r *runCtx) runScriptOnHost(prefix []string, sh string) bool {
	for _, el := range []string{"sudo", "pkexec"} {
		code, err := r.env.RunInherit(append(append([]string{}, prefix...), el, sh), hostScriptTimeout)
		if err != nil {
			continue
		}
		if code == 0 {
			return true
		}
	}
	return false
}

func (r *runCtx) stageElevatedScriptForHost(cmds ...[]string) string {
	if err := os.MkdirAll(r.hostStageDir(), 0o777); err != nil {
		r.crash(err)
	}
	local := r.makeElevatedScript(cmds...)
	staged := filepath.Join(r.hostStageDir(), filepath.Base(local))
	if err := moveFile(local, staged); err != nil {
		r.crash(err)
	}
	if err := os.Chmod(staged, 0o755); err != nil {
		r.crash(err)
	}
	return staged
}

// moveFile is shutil.move (rename, or copy+remove across filesystems).
func moveFile(src, dst string) error {
	if err := os.Rename(src, dst); err == nil {
		return nil
	}
	b, err := os.ReadFile(src)
	if err != nil {
		return err
	}
	st, err := os.Stat(src)
	if err != nil {
		return err
	}
	if err := os.WriteFile(dst, b, st.Mode().Perm()); err != nil {
		return err
	}
	return os.Remove(src)
}

func (r *runCtx) rulesContent(uaccess bool, paths []string) string {
	if paths == nil {
		paths = r.env.DevicesDirs()
	}
	var s string
	var err error
	if uaccess {
		s, err = GenerateUaccessRules(paths)
	} else {
		s, err = GenerateRules(paths)
	}
	if err != nil {
		r.crash(err)
	}
	return s
}

func exists(p string) bool { _, err := os.Stat(p); return err == nil }

func isDir(p string) bool { st, err := os.Stat(p); return err == nil && st.IsDir() }

func access(p string, mode uint32) bool { return unix.Access(p, mode) == nil }

// writeUdevRules is write_udev_rules.
func (r *runCtx) writeUdevRules(rulesPath string, createDirs, force, reload bool) int {
	if r.containerEnv() != "native" {
		return r.writeUdevRulesOnHost(rulesPath, force, reload)
	}
	r.println("Writing udev rules...")
	if isDir(rulesPath) {
		r.println("Cannot write to directory " + rulesPath)
		r.println("Please specify a file.")
		return 1
	}
	parent := filepath.Dir(rulesPath)
	if createDirs {
		if err := os.MkdirAll(parent, 0o777); err != nil {
			r.crash(err)
		}
	}
	if !exists(parent) {
		r.println("Cannot write to " + rulesPath)
		r.println("Parent directory does not exist.")
		return 2
	}
	sudo := false
	if exists(rulesPath) && !access(rulesPath, unix.W_OK) || !exists(rulesPath) && !access(parent, unix.W_OK) {
		r.println("User can't write to " + rulesPath + ". Elevating privileges (pkexec or sudo)...")
		sudo = true
	}
	if !force && exists(rulesPath) {
		r.println("File " + rulesPath + " already exists.")
		r.println("To overwrite add option --force.")
		return 3
	}
	content := r.rulesContent(false, nil)
	uaccess := r.rulesContent(true, nil)
	uaccessPath := uaccessRulesPath(rulesPath)
	if sudo {
		tmp := r.writeTemp(content + "\n")
		defer os.Remove(tmp)
		utmp := r.writeTemp(uaccess + "\n")
		defer os.Remove(utmp)
		install := [][]string{
			{"install", "-m", "644", tmp, rulesPath},
			{"install", "-m", "644", utmp, uaccessPath},
		}
		if reload {
			r.println("Bundling write + reload in a single elevated call...")
			install = append(install, reloadCmd, triggerCmd, powerCmd)
		}
		sh := r.makeElevatedScript(install...)
		defer os.Remove(sh)
		return r.sudoIt([]string{sh})
	}
	if err := os.WriteFile(rulesPath, []byte(content+"\n"), 0o666); err != nil {
		r.crash(err)
	}
	if err := os.WriteFile(uaccessPath, []byte(uaccess+"\n"), 0o666); err != nil {
		r.crash(err)
	}
	if reload {
		return r.reloadUdevRules()
	}
	return 0
}

// writeTemp is tempfile.NamedTemporaryFile(mode='w', suffix='.rules', delete=False).
func (r *runCtx) writeTemp(content string) string {
	f, err := os.CreateTemp(r.env.TempDir, "tmp*.rules")
	if err != nil {
		r.crash(err)
	}
	defer f.Close()
	if _, err := f.WriteString(content); err != nil {
		r.crash(err)
	}
	return f.Name()
}

// writeUdevRulesOnHost is _write_udev_rules_on_host.
func (r *runCtx) writeUdevRulesOnHost(rulesPath string, force, reload bool) int {
	prefix := r.hostExec()
	if prefix == nil {
		r.printManualUdevFix(rulesPath)
		return 1
	}
	if !force {
		code, err := r.env.RunInherit(append(append([]string{}, prefix...), "test", "-f", rulesPath), hostProbeTimeout)
		if err == nil && code == 0 {
			r.println("File " + rulesPath + " already exists on the host.")
			r.println("To overwrite add option --force.")
			return 3
		}
	}
	stage := r.hostStageDir()
	if err := os.MkdirAll(stage, 0o777); err != nil {
		r.println("Cannot create staging directory " + stage + ": " + osErrRepr(err))
		r.printManualUdevFix(rulesPath)
		return 1
	}
	rulesStage := filepath.Join(stage, "91-steelseries-arctis.rules.staged")
	if err := os.WriteFile(rulesStage, []byte(r.rulesContent(false, nil)+"\n"), 0o666); err != nil {
		r.crash(err)
	}
	uaccessStage := filepath.Join(stage, udevUaccessRulesName+".staged")
	if err := os.WriteFile(uaccessStage, []byte(r.rulesContent(true, nil)+"\n"), 0o666); err != nil {
		r.crash(err)
	}
	defer os.Remove(rulesStage)
	defer os.Remove(uaccessStage)
	cmds := [][]string{
		{"install", "-m", "644", rulesStage, rulesPath},
		{"install", "-m", "644", uaccessStage, uaccessRulesPath(rulesPath)},
	}
	if reload {
		cmds = append(cmds, reloadCmd, triggerCmd, powerCmd)
	}
	r.println("Installing udev rules on the host...")
	sh := r.stageElevatedScriptForHost(cmds...)
	defer os.Remove(sh)
	if !r.runScriptOnHost(prefix, sh) {
		r.println("Host-side install failed (exit code 1).")
		r.printManualUdevFix(rulesPath)
		return 1
	}
	r.println("Rules installed on the host at " + rulesPath + ".")
	return 0
}

// reloadUdevRules is reload_udev_rules.
func (r *runCtx) reloadUdevRules() int {
	r.println("Reloading udev rules...")
	if r.containerEnv() != "native" {
		return r.reloadUdevRulesOnHost()
	}
	if r.env.Euid == 0 {
		for _, c := range [][]string{reloadCmd, triggerCmd, powerCmd} {
			code, err := r.env.RunInherit(c, 30*time.Second)
			if errors.Is(err, ErrTimeout) {
				r.println("- Command timed out: " + strings.Join(c, " "))
				continue
			}
			if err != nil {
				r.crash(err)
			}
			if code != 0 {
				r.println(fmt.Sprintf("- Command failed with code %d!", code))
				return code
			}
		}
		return 0
	}
	r.println("Bundling reload + trigger in a single elevated call...")
	sh := r.makeElevatedScript(reloadCmd, triggerCmd, powerCmd)
	defer os.Remove(sh)
	return r.sudoIt([]string{sh})
}

// reloadUdevRulesOnHost is _reload_udev_rules_on_host.
func (r *runCtx) reloadUdevRulesOnHost() int {
	prefix := r.hostExec()
	fallback := r.env.UdevRulesPaths[0]
	if prefix == nil {
		r.printManualUdevFix(fallback)
		return 1
	}
	stage := r.hostStageDir()
	if err := os.MkdirAll(stage, 0o777); err != nil {
		r.println("Cannot create staging directory " + stage + ": " + osErrRepr(err))
		r.printManualUdevFix(fallback)
		return 1
	}
	sh := r.stageElevatedScriptForHost(reloadCmd, triggerCmd, powerCmd)
	defer os.Remove(sh)
	if !r.runScriptOnHost(prefix, sh) {
		r.println("Host-side reload failed (exit code 1).")
		r.printManualUdevFix(fallback)
		return 1
	}
	return 0
}
