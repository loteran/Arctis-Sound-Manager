package server

// The install screen (gui/clips_install_page.py) and the removal
// conversation (clips_setup.confirm_and_remove): the answers; the page
// writes the words.

import (
	"encoding/json"
	"log/slog"
	"sort"
	"strings"

	"github.com/loteran/arctis-sound-manager/go/internal/clips"
)

func init() {
	// clips.install.probe → the component list and the manual command.
	Handle("clips.install.probe", func(*Server, json.RawMessage) (any, error) {
		results := clips.Probe()
		var missing []clips.DepCheck
		rows := []map[string]any{}
		anyPresent := false
		for _, p := range results {
			argv := clips.InstallCommandFor(p.Check)
			pkgs := ""
			if len(argv) > 0 {
				pkgs = strings.Join(clips.PackagesIn(argv), ", ")
			}
			rows = append(rows, map[string]any{"name": p.Check.Name, "present": p.OK, "packages": pkgs, "has_argv": len(argv) > 0})
			if !p.OK {
				missing = append(missing, p.Check)
			} else {
				anyPresent = true
			}
		}
		return map[string]any{
			"rows": rows, "manual": clips.ManualCommand(clips.InstallArgvs(missing)),
			"remove_visible": anyPresent, "missing": len(missing),
			// The Go capture needs no Python bindings, so an isolated
			// virtualenv can no longer make the screen a loop.
			"bindings_unreachable": false,
		}, nil
	})
	// clips.install.run → runs the install batch.
	Handle("clips.install.run", func(s *Server, _ json.RawMessage) (any, error) {
		argvs := clips.InstallArgvs(clips.MissingChecks())
		if len(argvs) > 0 {
			ok, detail, err := clips.RunBatch(argvs, false)
			if err != nil {
				return map[string]any{"status": "no_pkexec"}, nil
			}
			if !ok {
				if clips.LooksLikeDependencyConflict(detail) {
					return map[string]any{"status": "partial_upgrade", "upgrade": clips.SystemUpgradeCommand(), "last": clips.LastLine(detail)}, nil
				}
				return map[string]any{"status": "failed", "last": clips.LastLine(detail)}, nil
			}
		}
		return clipsFinish(s), nil
	})
	// clips.install.finish → re-probe; on success switch Clips on.
	Handle("clips.install.finish", func(s *Server, _ json.RawMessage) (any, error) {
		return clipsFinish(s), nil
	})
	// clips.remove.preview → what the removal question shows.
	Handle("clips.remove.preview", func(*Server, json.RawMessage) (any, error) {
		argvs, packages := clips.RemoveArgvs()
		out := map[string]any{"has_argvs": len(argvs) > 0, "packages": packages}
		if len(argvs) == 0 {
			return out, nil
		}
		removable, blocked := clips.RemovalPreview(packages)
		var present []string
		for _, p := range packages {
			if _, held := blocked.Get(p); held || clipsContains(removable, p) {
				present = append(present, p)
			}
		}
		cmd := clips.ManualCommand(argvs)
		if len(present) > 0 {
			base := append([]string(nil), argvs[0][:2]...)
			cmd = clips.ManualCommand([][]string{append(base, present...)})
		}
		held := []map[string]any{}
		for _, kv := range blocked {
			hs, _ := kv.Value.([]string)
			if hs == nil {
				hs = []string{}
			}
			held = append(held, map[string]any{"package": kv.Key, "holders": hs})
		}
		if removable == nil {
			removable = []string{}
		}
		out["removable"] = removable
		out["blocked"] = held
		out["command"] = cmd
		return out, nil
	})
	// clips.remove.run {answer: yes|no} → switch off, and remove on yes.
	Handle("clips.remove.run", func(s *Server, raw json.RawMessage) (any, error) {
		a, err := clipsDecode[struct{ Answer string }](raw)
		if err != nil {
			return nil, err
		}
		clips.SetEnabled(false)
		out := map[string]any{"gone": []string{}, "kept": []string{}}
		if a.Answer == "yes" {
			argvs, _ := clips.RemoveArgvs()
			before := clips.PresentNames()
			ok, detail, err := clips.RunBatch(argvs, true)
			if err != nil {
				ok, detail = false, "pkexec not found"
			}
			if !ok {
				slog.Info("clip package removal did not run", "detail", detail)
			} else {
				after := clips.PresentNames()
				gone, kept := []string{}, []string{}
				for n := range before {
					if after[n] {
						kept = append(kept, n)
					} else {
						gone = append(gone, n)
					}
				}
				sort.Strings(gone)
				sort.Strings(kept)
				out["gone"], out["kept"] = gone, kept
			}
		}
		out["active"] = clipsSync(s)
		return out, nil
	})
}

func clipsContains(l []string, s string) bool {
	for _, x := range l {
		if x == s {
			return true
		}
	}
	return false
}

func clipsFinish(s *Server) map[string]any {
	if !clips.RuntimeReady() {
		return map[string]any{"ready": false}
	}
	clips.SetEnabled(true)
	return map[string]any{"ready": true, "active": clipsSync(s)}
}
