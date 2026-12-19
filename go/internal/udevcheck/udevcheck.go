// Package udevcheck is udev_checker.py for the GUI: whether the installed
// udev rules cover every known Arctis PID ("ok" / "outdated" / "missing").
//
// The rules parsing and the /etc > /run > /usr/lib precedence are ported
// (with Python parity tests) in package bugreport, which needs them for its
// report; this package is the stable entry point the dialogs and the
// dependency checker use, so that logic exists once.
package udevcheck

import "github.com/loteran/arctis-sound-manager/go/internal/bugreport"

// Status is get_udev_rules_status: "ok", "outdated" or "missing".
func Status() string { return bugreport.Default().UdevRulesStatus() }

// Valid is is_udev_rules_valid.
func Valid() bool { return Status() == "ok" }

// Modes of UdevRulesDialog: the asm-cli arguments each runs (_MODES_ARGS).
var ModeArgs = map[string][]string{
	"write":  {"udev", "write-rules", "--force", "--reload"},
	"reload": {"udev", "reload-rules"},
}
