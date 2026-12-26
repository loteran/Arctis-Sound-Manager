// Package devoverride is device_override_reconcile.py: stale copies of
// packaged device profiles in ~/.config/arctis_manager/devices are removed
// (identical) or moved to devices-disabled/ (edited); user-only profiles stay.
package devoverride

import (
	"bytes"
	"fmt"
	"log/slog"
	"os"
	"path/filepath"
	"sort"
	"strings"
)

// DisabledDirname is DISABLED_DIRNAME.
const DisabledDirname = "devices-disabled"

// Report is ReconcileReport.
type Report struct{ Removed, Disabled, Kept []string }

func remove(l []string, s string) []string {
	for i, x := range l {
		if x == s {
			return append(l[:i], l[i+1:]...)
		}
	}
	return l
}

func isDir(p string) bool  { st, err := os.Stat(p); return err == nil && st.IsDir() }
func isFile(p string) bool { st, err := os.Stat(p); return err == nil && st.Mode().IsRegular() }

// Reconcile is reconcile_home_device_overrides.
func Reconcile(log *slog.Logger, homeDir, packagedDir string, dryRun bool) Report {
	var r Report
	if !isDir(homeDir) || !isDir(packagedDir) {
		return r
	}
	files, _ := filepath.Glob(filepath.Join(homeDir, "*.yaml"))
	sort.Strings(files)
	for _, override := range files {
		name := filepath.Base(override)
		packaged := filepath.Join(packagedDir, name)
		if !isFile(packaged) {
			r.Kept = append(r.Kept, name)
			continue
		}
		a, err1 := os.ReadFile(override)
		b, err2 := os.ReadFile(packaged)
		if err1 != nil || err2 != nil {
			err := err1
			if err == nil {
				err = err2
			}
			log.Warn(fmt.Sprintf("could not compare %s with the packaged profile: %v", name, err))
			r.Kept = append(r.Kept, name)
			continue
		}
		if bytes.Equal(a, b) {
			r.Removed = append(r.Removed, name)
			if !dryRun {
				if err := os.Remove(override); err != nil {
					log.Warn(fmt.Sprintf("could not remove the redundant copy %s: %v", name, err))
					r.Removed = remove(r.Removed, name)
					r.Kept = append(r.Kept, name)
				}
			}
			continue
		}
		r.Disabled = append(r.Disabled, name)
		if !dryRun {
			dis := filepath.Join(filepath.Dir(homeDir), DisabledDirname)
			err := os.MkdirAll(dis, 0o755)
			if err == nil {
				err = os.Rename(override, filepath.Join(dis, name))
			}
			if err != nil {
				log.Warn(fmt.Sprintf("could not move %s aside: %v", name, err))
				r.Disabled = remove(r.Disabled, name)
				r.Kept = append(r.Kept, name)
			}
		}
	}
	return r
}

// LogReport is log_report.
func LogReport(log *slog.Logger, r Report, homeDir string) {
	if n := len(r.Removed); n > 0 {
		s := "ies"
		if n == 1 {
			s = "y"
		}
		log.Info(fmt.Sprintf("Removed %d redundant device profile cop%s from %s (identical to the "+
			"packaged profiles, and shadowing them would have pinned those "+
			"headsets to an old protocol on the next upgrade): %s", n, s, homeDir, strings.Join(r.Removed, ", ")))
	}
	for _, name := range r.Disabled {
		log.Warn(fmt.Sprintf("%s differed from the packaged profile and was NOT being updated by "+
			"upgrades, so it has been moved to %s and is no longer loaded. "+
			"ASM now uses its own profile for that headset. If you had added a "+
			"product id or changed a setting there, re-apply it to the moved "+
			"copy and open an issue so the change ships for everyone.",
			name, filepath.Join(filepath.Dir(homeDir), DisabledDirname, name)))
	}
	if len(r.Kept) > 0 {
		log.Info("Device profiles kept as user-authored (no packaged counterpart): " + strings.Join(r.Kept, ", "))
	}
}
