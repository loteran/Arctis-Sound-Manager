package server

import (
	"encoding/json"
	"fmt"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"

	"github.com/loteran/arctis-sound-manager/go/internal/bugreport"
)

// The bug-report dialog (gui/report_dialog.py ReportBugDialog) backend.
// The page (pages/settings/report_dialog.js) builds the preview with
// report.build, then files the issue with report.open_github (browser) or
// report.submit_gh (gh CLI).

// reportSys is the real system; a var so it can be swapped in tests.
var reportSys = bugreport.Default()

// Live snapshots taken by report.build {live: true}, kept so every report
// variant of one dialog shows the same moment (the Qt dialog's
// self._live_snapshot).
var (
	snapMu  sync.Mutex
	snaps   = map[string]*bugreport.LiveSnapshot{}
	snapSeq atomic.Int64
)

func snapshot(id string) *bugreport.LiveSnapshot {
	if id == "" {
		return nil
	}
	snapMu.Lock()
	defer snapMu.Unlock()
	return snaps[id]
}

// translate is I18n.translate(section, key): the current language, then
// English, then the key itself.
func translate(section, key string) string {
	_, strs := loadLang(CurrentLang())
	section, key = strings.ToLower(section), strings.ToLower(key)
	if v, ok := strs[section][key]; ok {
		return v
	}
	bundled, _ := langDirs()
	if en, ok := readINI(filepath.Join(bundled, "en.ini")); ok {
		if v, ok := en[section][key]; ok {
			return v
		}
	}
	return key
}

// reportArgs are the dialog's state, sent with each action.
type reportArgs struct {
	Description string `json:"description"`
	Traceback   string `json:"traceback"`
	IsCrash     bool   `json:"is_crash"`
	SnapshotID  string `json:"snapshot_id"`
}

// descriptionBlock is _user_description_block.
func (a reportArgs) descriptionBlock() string {
	text := strings.TrimSpace(a.Description)
	if text == "" {
		return ""
	}
	return "## What happened\n" + text + "\n\n"
}

func (a reportArgs) title() string {
	if a.IsCrash {
		return translate("ui", "crash_report_title")
	}
	return translate("ui", "bug_report_title")
}

// writeFull is _write_full_report_with_description: the full diagnostic,
// the description on top, in the reports folder.
func (a reportArgs) writeFull() (string, *bugreport.Info, error) {
	info := reportSys.CollectSystemInfo()
	live := snapshot(a.SnapshotID)
	path, err := reportSys.WriteReportFile(a.descriptionBlock() + reportSys.FormatInfo(info, a.Traceback, live))
	return path, info, err
}

func writeError(err error) map[string]any {
	return map[string]any{"write_error": fmt.Sprintf("Could not write diagnostic file: %v", err)}
}

func init() {
	// report.build {traceback?, live?} → {text, gh_ready, snapshot_id}:
	// the preview (format_bug_report), whether gh can file it, and the id of
	// the live snapshot taken now (live=true; "" otherwise).
	Handle("report.build", func(s *Server, raw json.RawMessage) (any, error) {
		var a struct {
			Traceback  string `json:"traceback"`
			Live       bool   `json:"live"`
			SnapshotID string `json:"snapshot_id"`
		}
		if len(raw) > 0 {
			if err := json.Unmarshal(raw, &a); err != nil {
				return nil, err
			}
		}
		id := a.SnapshotID
		if a.Live && snapshot(id) == nil {
			snap := reportSys.CollectLiveSnapshot()
			id = strconv.FormatInt(snapSeq.Add(1), 10)
			snapMu.Lock()
			snaps[id] = snap
			snapMu.Unlock()
		}
		ghReady := make(chan bool, 1)
		go func() { ghReady <- reportSys.IsGhCliReady() }()
		text := reportSys.FormatBugReport(a.Traceback, snapshot(id))
		return map[string]any{"text": text, "gh_ready": <-ghReady, "snapshot_id": id}, nil
	})

	// report.open_github {description, traceback, is_crash, snapshot_id} →
	// {url, path, too_long, short} or {write_error}: _open_github without the
	// browser. too_long: the URL went over 7500 characters, so url carries no
	// body and the page puts short on the clipboard.
	Handle("report.open_github", func(s *Server, raw json.RawMessage) (any, error) {
		var a reportArgs
		if err := json.Unmarshal(raw, &a); err != nil {
			return nil, err
		}
		path, info, err := a.writeFull()
		if err != nil {
			return writeError(err), nil
		}
		short := a.descriptionBlock() + reportSys.FormatInfoShort(info, a.Traceback, path, snapshot(a.SnapshotID))
		title := a.title()
		url := bugreport.GithubIssueURL(title, short)
		tooLong := len(url) > 7500
		if tooLong {
			url = bugreport.GithubIssueURL(title, "")
		}
		return map[string]any{"url": url, "path": path, "too_long": tooLong, "short": short}, nil
	})

	// report.submit_gh {description, traceback, is_crash, snapshot_id} →
	// {issue_url ("" = failed), path} or {write_error}: _submit_auto's gh part
	// (secret gist + issue).
	Handle("report.submit_gh", func(s *Server, raw json.RawMessage) (any, error) {
		var a reportArgs
		if err := json.Unmarshal(raw, &a); err != nil {
			return nil, err
		}
		path, info, err := a.writeFull()
		if err != nil {
			return writeError(err), nil
		}
		short := a.descriptionBlock() + reportSys.FormatInfoShort(info, a.Traceback, "", snapshot(a.SnapshotID))
		url := reportSys.SubmitViaGhCli(a.title(), short, path, "")
		return map[string]any{"issue_url": url, "path": path}, nil
	})

	// report.open_folder {path}: show the written report in the file manager
	// (FileManager1.ShowItems), else open its folder.
	Handle("report.open_folder", func(s *Server, raw json.RawMessage) (any, error) {
		var a struct {
			Path string `json:"path"`
		}
		if err := json.Unmarshal(raw, &a); err != nil {
			return nil, err
		}
		path := filepath.Clean(a.Path)
		if a.Path == "" || filepath.Dir(path) != filepath.Clean(reportSys.ReportsDir()) {
			return nil, fmt.Errorf("not a report: %q", a.Path)
		}
		cmd := exec.Command("dbus-send", "--session", "--print-reply",
			"--dest=org.freedesktop.FileManager1",
			"/org/freedesktop/FileManager1",
			"org.freedesktop.FileManager1.ShowItems",
			"array:string:file://"+path,
			"string:")
		if err := cmd.Start(); err != nil {
			cmd = exec.Command("xdg-open", filepath.Dir(path))
			if err := cmd.Start(); err != nil {
				return nil, err
			}
		}
		go cmd.Wait()
		return true, nil
	})

	// report.crash → the crash report left by a previous session
	// (read_crash_report: {timestamp, source, traceback, version}) or null.
	Handle("report.crash", func(s *Server, _ json.RawMessage) (any, error) {
		rep := reportSys.ReadCrashReport()
		if rep == nil {
			return nil, nil
		}
		return bugreport.ToGo(rep), nil
	})

	// report.clear_crash: clear_crash_report().
	Handle("report.clear_crash", func(s *Server, _ json.RawMessage) (any, error) {
		reportSys.ClearCrashReport()
		return true, nil
	})
}
