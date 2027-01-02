package cli

import (
	"fmt"
	"os"
	"path/filepath"

	"github.com/loteran/arctis-sound-manager/go/internal/pyfmt"
)

var (
	typeInt = &argType{name: "int", fn: func(s string) (any, error) {
		n, ok := pyfmt.Int(s)
		if !ok {
			return nil, fmt.Errorf("invalid literal")
		}
		return n, nil
	}}
	typeInt0 = &argType{name: "<lambda>", fn: func(s string) (any, error) {
		n, ok := pyIntBase0(s)
		if !ok {
			return nil, fmt.Errorf("invalid literal")
		}
		return n, nil
	}}
	typePath = &argType{name: "Path", fn: func(s string) (any, error) { return pyPath(s), nil }}
)

// buildParser is main()'s ArgumentParser.
func buildParser(e *Env) *argParser {
	p := newArgParser(e.Prog, strp("Arctis Sound Manager CLI v "+e.Version))
	cmds := p.addSubparsers("command", true)

	udev := cmds.addParser("udev", strp("UDEV rules"), nil)
	udevSub := udev.addSubparsers("action", true)
	w := udevSub.addParser("write-rules", strp("Write the udev rules"), nil)
	w.addOption([]string{"--rules-path"}, typePath, nil, nil)
	w.addFlag([]string{"--create-directories"}, nil)
	w.addFlag([]string{"--force"}, nil)
	w.addFlag([]string{"--reload"}, nil)
	d := udevSub.addParser("dump-rules", strp("Print udev rules to stdout (for packaging)"), nil)
	d.addOption([]string{"--devices-dir"}, typePath, nil, strp("Path to device YAML directory (defaults to bundled devices)"))
	d.addFlag([]string{"--uaccess"}, strp("Print the "+udevUaccessRulesName+" companion file instead"))
	udevSub.addParser("reload-rules", strp("Reload the udev rules"), nil)

	desk := cmds.addParser("desktop", strp("Desktop entries management"), nil)
	deskSub := desk.addSubparsers("action", true)
	deskSub.addParser("write", strp("Write the desktop entries"), nil)
	deskSub.addParser("remove", strp("Remove the desktop entries"), nil)

	tools := cmds.addParser("tools", strp("Reverse engineering tools"), nil)
	toolsSub := tools.addSubparsers("action", true)
	ad := toolsSub.addParser("arctis-devices", strp("List important Arctis device(s) information, like HID interfaces, alternate configs, etc."), nil)
	ad.addOption([]string{"--vendor-id"}, typeInt, 0x1038, nil)
	rq := toolsSub.addParser("read-hardware-eq", strp("Read the parametric EQ curve currently stored in the headset "+
		"(issue #146: Custom EQ sliders move but nothing audible changes)"), nil)
	rq.addFlag([]string{"--json"}, strp("Print the raw JSON reply instead of a table"))
	pr := toolsSub.addParser("probe", strp("Ask the headset for its state with read-only queries and save "+
		"the raw replies (to attach to a GitHub issue)"), nil)
	pr.addOption([]string{"--output"}, nil, filepath.Join(e.Home, "asm-probe.json"),
		strp("Where to save the replies (default: ~/asm-probe.json)"))

	vol := cmds.addParser("volume", strp("Adjust a channel volume — bind this to a key in your desktop "+
		"settings (e.g. asm-cli volume game +5)"), nil)
	vol.addPositional("args", nargsZeroMore, strp("CHANNEL ACTION"),
		strp("pairs of channel and action: game|chat|media followed by "+
			"+N, -N, a number, mute, unmute or toggle. Several pairs may be "+
			"given, e.g. 'game +5 chat -5'."))
	vol.addFlag([]string{"--list"}, strp("Show each channel with its current level instead of changing it"))

	st := cmds.addParser("status", strp("Show the headset state (battery, power, mic, channel levels)"), nil)
	st.addFlag([]string{"--json"}, strp("Print machine-readable JSON (for scripts and status bars)"))

	usb := cmds.addParser("usb", strp("USB reset / re-enumeration tools"), nil)
	usbSub := usb.addSubparsers("action", true)
	ur := usbSub.addParser("reset", strp("Force a USB reset (USBDEVFS_RESET) on the connected device"), nil)
	ur.addOption([]string{"--vendor-id"}, typeInt0, 0x1038, nil)
	ue := usbSub.addParser("reenumerate", strp("Force a full unbind/rebind via sysfs authorized (root required)"), nil)
	ue.addOption([]string{"--vendor-id"}, typeInt0, 0x1038, nil)

	dg := cmds.addParser("diagnose", strp("Dump diagnostic info for bug reports (local-only, nothing is sent)."), nil)
	dg.addOption([]string{"--output", "-o"}, typePath, nil, strp("Write the dump to this path instead of stdout."))
	return p
}

// crash is an uncaught Python exception: the traceback's last line, exit 1.
func (r *runCtx) crash(err error) {
	fmt.Fprintln(r.env.Stderr, "Traceback (most recent call last):")
	fmt.Fprintln(r.env.Stderr, osErrLine(err))
	panic(exitPanic{1})
}

// crashMsg is crash with a ready-made "Class: message" line.
func (r *runCtx) crashMsg(line string) {
	fmt.Fprintln(r.env.Stderr, "Traceback (most recent call last):")
	fmt.Fprintln(r.env.Stderr, line)
	panic(exitPanic{1})
}

// Parse runs the argument parser alone: the namespace, or the exit code
// when parsing ended the program (help, usage error).
func Parse(e *Env) (ns map[string]any, code int, exited bool) {
	r := &runCtx{env: e}
	defer func() {
		if v := recover(); v != nil {
			if x, ok := v.(exitPanic); ok {
				code, exited = x.code, true
				return
			}
			panic(v)
		}
	}()
	return buildParser(e).parseArgs(r, e.Args), 0, false
}

// Run is main(): the process exit code.
func Run(e *Env) (code int) {
	r := &runCtx{env: e}
	defer func() {
		if v := recover(); v != nil {
			if x, ok := v.(exitPanic); ok {
				code = x.code
				return
			}
			panic(v)
		}
	}()
	p := buildParser(e)
	ns := p.parseArgs(r, e.Args)
	return r.dispatch(p, ns)
}

func nsStr(ns map[string]any, k string) string { s, _ := ns[k].(string); return s }
func nsBool(ns map[string]any, k string) bool  { b, _ := ns[k].(bool); return b }
func nsInt(ns map[string]any, k string) int    { n, _ := ns[k].(int); return n }

func (r *runCtx) dispatch(p *argParser, ns map[string]any) int {
	cmd := nsStr(ns, "command")
	switch cmd {
	case "volume":
		if nsBool(ns, "list") {
			lines := r.volumeShow()
			r.println(joinLines(lines))
			return 0
		}
		args, _ := ns["args"].([]string)
		lines, err := r.volumeApplyAll(args)
		if err != nil {
			fmt.Fprintf(r.env.Stderr, "asm-cli volume: %s\n", err.Error())
			return 2
		}
		for _, l := range lines {
			r.println(l)
		}
		return 0
	case "status":
		res := r.collectStatus()
		if nsBool(ns, "json") {
			r.println(pyDumps(res.toJSON()))
		} else {
			r.println(joinLines(res.format()))
		}
		if res.daemon {
			return 0
		}
		return 1
	case "usb":
		switch nsStr(ns, "action") {
		case "reset":
			return r.usbReset(nsInt(ns, "vendor_id"))
		case "reenumerate":
			return r.usbReenumerate(nsInt(ns, "vendor_id"))
		}
		return 0
	case "diagnose":
		if out, ok := ns["output"].(string); ok {
			f, err := os.Create(out)
			if err != nil {
				r.crash(err)
			}
			rc := r.diagnose(f)
			if err := f.Close(); err != nil {
				r.crash(err)
			}
			r.println("Diagnostic written to " + out)
			return rc
		}
		return r.diagnose(r.env.Stdout)
	}
	if _, ok := ns["action"]; !ok {
		p.printHelp(r, r.env.Stdout)
		return 0
	}
	action := nsStr(ns, "action")
	switch cmd {
	case "udev":
		switch action {
		case "write-rules":
			rulesPath, _ := ns["rules_path"].(string)
			if rulesPath == "" {
				for _, c := range r.env.UdevRulesPaths {
					if isDir(filepath.Dir(c)) {
						rulesPath = c
						break
					}
				}
			}
			if rulesPath == "" {
				r.println("No valid rules path found. Please specify one with --rules-path.")
				return 1
			}
			return r.writeUdevRules(rulesPath, nsBool(ns, "create_directories"), nsBool(ns, "force"), nsBool(ns, "reload"))
		case "dump-rules":
			var paths []string
			if d, ok := ns["devices_dir"].(string); ok && d != "" {
				paths = []string{d}
			}
			fmt.Fprint(r.env.Stdout, r.rulesContent(nsBool(ns, "uaccess"), paths))
			return 0
		case "reload-rules":
			return r.reloadUdevRules()
		}
	case "desktop":
		switch action {
		case "write":
			r.writeDesktopEntries()
		case "remove":
			r.removeDesktopEntries()
		}
		return 0
	case "tools":
		switch action {
		case "arctis-devices":
			r.arctisUSBInfo(nsInt(ns, "vendor_id"), 0x03)
			return 0
		case "read-hardware-eq":
			res := r.callJSONMethod("ReadHardwareEq", 5e9)
			if nsBool(ns, "json") {
				r.println(jsonIndent2(res))
				if pyTruthy(objGetDef(res, "ok", nil)) && objGetDef(res, "bands", nil) != nil {
					return 0
				}
				return 1
			}
			return r.printHardwareEqReadback(res)
		case "probe":
			return r.probe(nsStr(ns, "output"))
		}
	}
	return 0
}

func joinLines(l []string) string {
	s := ""
	for i, x := range l {
		if i > 0 {
			s += "\n"
		}
		s += x
	}
	return s
}
