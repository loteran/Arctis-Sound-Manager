package main

import (
	"fmt"
	"log/slog"
	"strings"

	"github.com/loteran/arctis-sound-manager/go/internal/assets"
	"github.com/loteran/arctis-sound-manager/go/internal/profile"
	"github.com/loteran/arctis-sound-manager/go/internal/sysdeps"
	"github.com/loteran/arctis-sound-manager/go/internal/version"
)

// verifySetup is daemon.py's verify_setup: 0 when every check passed.
func verifySetup(log *slog.Logger) int {
	issues := 0
	log.Info("Arctis Sound Manager v" + version.Version)

	ps, errs := profile.LoadAll(profile.DefaultDirs(assets.Devices()))
	if len(ps) == 0 {
		if len(errs) > 0 {
			log.Error(fmt.Sprintf("Device YAMLs:    FAIL (%v)", errs[0]))
		} else {
			log.Error("No device configurations loaded — check ~/.config/arctis_manager/devices and the bundled devices/ folder.")
		}
		issues++
	} else {
		pids := 0
		for _, p := range ps {
			pids += len(p.ProductIDs)
		}
		log.Info(fmt.Sprintf("Device YAMLs:    OK (%d families, %d PIDs)", len(ps), pids))
	}

	s := sysdeps.New(log)
	results := s.RunAllChecks()
	passed := 0
	for _, r := range results {
		if r.OK {
			passed++
		}
	}
	log.Info(fmt.Sprintf("System deps:     %d/%d OK (distro=%s)", passed, len(results), s.DetectDistro()))
	for _, r := range results {
		if r.OK {
			continue
		}
		argv := s.InstallCommandFor(r.Check)
		hint := "  (no automatic install path on this distro)"
		if len(argv) > 0 {
			if argv[0] != "asm-setup" && argv[0] != "asm-cli" {
				hint = "  Install:  sudo " + strings.Join(argv, " ")
			} else {
				hint = "  Run:      " + strings.Join(argv, " ")
			}
		}
		line := fmt.Sprintf("%s MISSING — breaks: %s", r.Check.Name, r.Check.Feature)
		switch r.Check.Severity {
		case sysdeps.Blocking:
			log.Error("  [BLOCKING] " + line)
			issues++
		case sysdeps.Degraded:
			log.Warn("  [DEGRADED] " + line)
			issues++
		default:
			log.Info("  [OPTIONAL] " + line)
		}
		log.Info(hint)
		if r.Check.UserAction != "" {
			log.Info("  Note:     " + r.Check.UserAction)
		}
	}
	if issues == 0 {
		log.Info("All preflight checks passed.")
		return 0
	}
	log.Error(fmt.Sprintf("%d preflight check(s) failed.", issues))
	return 1
}

// udevRulesValid is udev_checker.is_udev_rules_valid, through the deps
// checker's own "udev rules" probe.
func udevRulesValid(log *slog.Logger) bool {
	for _, c := range sysdeps.New(log).BuildChecks() {
		if c.Name == "udev rules" {
			return c.Detect()
		}
	}
	return true
}
