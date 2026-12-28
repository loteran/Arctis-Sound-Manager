package server

// The Clips page's backend (gui/clips_page.py, clips_install_page.py,
// clips_setup.py, clip_editor.py, clip_share_dialog.py): the recorder that
// owns the capture and the shortcut, the library, the editor's ffmpeg work,
// and the install/remove conversation. The capture runs in this process,
// as it ran in the Qt GUI's.

import (
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"

	"golang.org/x/sys/unix"

	"github.com/loteran/arctis-sound-manager/go/internal/clips"
)

var clipsCtl struct {
	mu       sync.Mutex
	rec      *clips.Recorder
	srv      *Server
	editors  map[string]*clipEditor
	nextEdit int
}

type clipEditor struct {
	path     string
	workdir  string
	duration float64
	tracks   []string
	files    []string
}

// clipsSync builds the recorder when Clips is on and usable, and drops it
// when it is not (main_app._sync_clips_page).
func clipsSync(s *Server) bool {
	active := clips.ClipsActive()
	clipsCtl.mu.Lock()
	defer clipsCtl.mu.Unlock()
	clipsCtl.srv = s
	// ASM_NO_CLIP_RECORDER: a second GUI (a --serve-only preview) must not
	// start another screen capture next to the running one.
	if active && clipsCtl.rec == nil && os.Getenv("ASM_NO_CLIP_RECORDER") == "" {
		rec := clips.NewRecorder(true, func(st clips.State) { s.Publish("clips", st) })
		clipsCtl.rec = rec
		rec.Run()
	} else if !active && clipsCtl.rec != nil {
		rec := clipsCtl.rec
		clipsCtl.rec = nil
		go rec.Shutdown()
	}
	return active
}

func clipsRecorder() (*clips.Recorder, error) {
	clipsCtl.mu.Lock()
	defer clipsCtl.mu.Unlock()
	if clipsCtl.rec == nil {
		return nil, errors.New("clips is off")
	}
	return clipsCtl.rec, nil
}

// ── file serving ────────────────────────────────────────────────────────────

func clipsWithin(path, root string) bool {
	if root == "" {
		return false
	}
	rel, err := filepath.Rel(root, path)
	return err == nil && rel != ".." && !strings.HasPrefix(rel, "../")
}

func clipsServable(p string) bool {
	if !filepath.IsAbs(p) {
		return false
	}
	p = filepath.Clean(p)
	if clipsWithin(p, clips.ClipDir()) || clipsWithin(p, clips.ThumbCacheDir()) {
		return true
	}
	clipsCtl.mu.Lock()
	defer clipsCtl.mu.Unlock()
	for _, e := range clipsCtl.editors {
		if clipsWithin(p, e.workdir) || p == e.path || clipsWithin(p, filepath.Join(filepath.Dir(e.path))) {
			return true
		}
	}
	return false
}

var clipsMime = map[string]string{
	".mkv": "video/x-matroska", ".mka": "audio/x-matroska", ".mp4": "video/mp4",
	".jpg": "image/jpeg", ".webm": "video/webm",
}

func clipsServeFile(w http.ResponseWriter, r *http.Request, p string) {
	f, err := os.Open(p)
	if err != nil {
		http.NotFound(w, r)
		return
	}
	defer f.Close()
	st, err := f.Stat()
	if err != nil || st.IsDir() {
		http.NotFound(w, r)
		return
	}
	if m := clipsMime[strings.ToLower(filepath.Ext(p))]; m != "" {
		w.Header().Set("Content-Type", m)
	}
	w.Header().Set("Cache-Control", "no-cache")
	http.ServeContent(w, r, filepath.Base(p), st.ModTime(), f)
}

// Two poster frames at a time, like the page's thread pool.
var clipsThumbSem = make(chan struct{}, 2)

func clipsThumbFor(p string, width int) string {
	clipsThumbSem <- struct{}{}
	defer func() { <-clipsThumbSem }()
	return clips.Thumbnail(p, width, 0)
}

func init() {
	HandleHTTP("/clips/file", http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		p := r.URL.Query().Get("p")
		if !clipsServable(p) {
			http.Error(w, "forbidden", http.StatusForbidden)
			return
		}
		clipsServeFile(w, r, filepath.Clean(p))
	}))
	HandleHTTP("/clips/thumb", http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		p := r.URL.Query().Get("p")
		if !clipsServable(p) {
			http.Error(w, "forbidden", http.StatusForbidden)
			return
		}
		width, _ := strconv.Atoi(r.URL.Query().Get("w"))
		t := clipsThumbFor(filepath.Clean(p), width)
		if t == "" {
			http.NotFound(w, r)
			return
		}
		clipsServeFile(w, r, t)
	}))
	OnStart(func(s *Server) { clipsSync(s) })
}

func clipsFileURL(p string) string { return "/clips/file?p=" + url.QueryEscape(p) }

func clipsThumbURL(p string, width int, mtime int64) string {
	return fmt.Sprintf("/clips/thumb?p=%s&w=%d&m=%d", url.QueryEscape(p), width, mtime)
}

// ── helpers ─────────────────────────────────────────────────────────────────

func clipsDecode[T any](raw json.RawMessage) (T, error) {
	var v T
	if len(raw) == 0 || string(raw) == "null" {
		return v, nil
	}
	err := json.Unmarshal(raw, &v)
	return v, err
}

func clipsWithRecorder(fn func(*clips.Recorder)) Handler {
	return func(s *Server, _ json.RawMessage) (any, error) {
		rec, err := clipsRecorder()
		if err != nil {
			return nil, err
		}
		fn(rec)
		return rec.State(), nil
	}
}

func clipsOpenExternally(p string) bool {
	return clips.Spawn(false, "xdg-open", p) == nil
}

func clipsFolderInfo() map[string]any {
	return map[string]any{"current": clips.ClipDir(), "configured": clips.ConfiguredClipDir() != ""}
}

func clipsWritable(p string) bool { return unix.Access(p, unix.W_OK) == nil }

func init() {
	// clips.active → {active}: recorder or install screen (clips_active()).
	Handle("clips.sync", func(s *Server, _ json.RawMessage) (any, error) {
		return map[string]any{"active": clipsSync(s), "hooks": HooksMounted()}, nil
	})
	// clips.page → everything the recorder page draws at once.
	Handle("clips.page", func(s *Server, _ json.RawMessage) (any, error) {
		rec, err := clipsRecorder()
		if err != nil {
			return nil, err
		}
		return map[string]any{
			"state":     rec.State(),
			"fps":       clips.FPSChoices,
			"window":    clips.CaptureWindowEnabled(),
			"autostart": clips.AutostartEnabled(),
			"folder":    clipsFolderInfo(),
			"hooks":     HooksMounted(),
		}, nil
	})
	Handle("clips.state", clipsWithRecorder(func(*clips.Recorder) {}))
	Handle("clips.toggle", clipsWithRecorder(func(r *clips.Recorder) { r.Toggle() }))
	Handle("clips.save", clipsWithRecorder(func(r *clips.Recorder) { r.Save() }))
	Handle("clips.change_source", clipsWithRecorder(func(r *clips.Recorder) { r.ChangeSource() }))
	Handle("clips.configure_shortcut", clipsWithRecorder(func(r *clips.Recorder) { r.ConfigureShortcut() }))
	Handle("clips.source_kind", func(s *Server, raw json.RawMessage) (any, error) {
		a, err := clipsDecode[struct{ Window bool }](raw)
		if err != nil {
			return nil, err
		}
		return clipsWithRecorder(func(r *clips.Recorder) { r.SourceKindChanged(a.Window) })(s, nil)
	})
	Handle("clips.fps", func(s *Server, raw json.RawMessage) (any, error) {
		a, err := clipsDecode[struct{ FPS int }](raw)
		if err != nil {
			return nil, err
		}
		return clipsWithRecorder(func(r *clips.Recorder) { r.FPSChanged(a.FPS) })(s, nil)
	})
	Handle("clips.autostart", func(s *Server, raw json.RawMessage) (any, error) {
		a, err := clipsDecode[struct{ On bool }](raw)
		if err != nil {
			return nil, err
		}
		return clipsWithRecorder(func(r *clips.Recorder) { r.AutostartToggled(a.On) })(s, nil)
	})
	Handle("clips.seconds", func(s *Server, raw json.RawMessage) (any, error) {
		a, err := clipsDecode[struct{ N int }](raw)
		if err != nil {
			return nil, err
		}
		return clipsWithRecorder(func(r *clips.Recorder) { r.SetSeconds(a.N) })(s, nil)
	})
	Handle("clips.status", func(s *Server, raw json.RawMessage) (any, error) {
		a, err := clipsDecode[clips.Status](raw)
		if err != nil {
			return nil, err
		}
		return clipsWithRecorder(func(r *clips.Recorder) { r.SetStatus(a) })(s, nil)
	})
	// clips.power_off: the title-row switch going off.
	Handle("clips.power_off", func(s *Server, _ json.RawMessage) (any, error) {
		if rec, err := clipsRecorder(); err == nil {
			rec.PowerOff()
		} else {
			clips.SetEnabled(false)
		}
		return map[string]any{"active": clipsSync(s)}, nil
	})

	// ── folder ──
	Handle("clips.folder", func(*Server, json.RawMessage) (any, error) { return clipsFolderInfo(), nil })
	Handle("clips.folder.open", func(*Server, json.RawMessage) (any, error) {
		return clipsOpenExternally(clips.ClipDir()), nil
	})
	// clips.folder.pick {title} → {path} | {cancelled} | {error}.
	Handle("clips.folder.pick", func(_ *Server, raw json.RawMessage) (any, error) {
		a, err := clipsDecode[struct{ Title string }](raw)
		if err != nil {
			return nil, err
		}
		p, err := clips.PickFolder(a.Title, clips.ClipDir())
		if errors.Is(err, clips.ErrCancelled) {
			return map[string]any{"cancelled": true}, nil
		}
		if err != nil {
			return map[string]any{"error": err.Error()}, nil
		}
		return map[string]any{"path": p}, nil
	})
	// clips.folder.set {path|null} → {ok} | {unwritable} | {save_failed}.
	Handle("clips.folder.set", func(s *Server, raw json.RawMessage) (any, error) {
		a, err := clipsDecode[struct{ Path *string }](raw)
		if err != nil {
			return nil, err
		}
		var value any
		if a.Path != nil {
			if !clipsWritable(*a.Path) {
				return map[string]any{"unwritable": true}, nil
			}
			value = *a.Path
		}
		if err := clips.SetGeneral("clips_directory", value); err != nil {
			slog.Warn("could not persist clips_directory", "err", err)
			return map[string]any{"save_failed": true}, nil
		}
		if rec, err := clipsRecorder(); err == nil {
			rec.NoteLibraryChanged()
		}
		return map[string]any{"ok": true, "folder": clipsFolderInfo()}, nil
	})

	// ── library ──
	Handle("clips.library", func(*Server, json.RawMessage) (any, error) {
		list := clips.ListClips(clips.ClipDir())
		items := []map[string]any{}
		for _, p := range list {
			st, err := os.Stat(p)
			if err != nil {
				continue
			}
			mtime := float64(st.ModTime().UnixNano()) / 1e9
			title, untitled := clips.ClipTitle(p)
			cached := clips.ThumbCachePath(p, clips.ThumbWidth)
			item := map[string]any{
				"path": p, "name": filepath.Base(p), "title": title, "untitled": untitled,
				"caption": clips.ClipCaption(mtime, st.Size()),
				"cached":  clipsFileExists(cached),
				"thumb":   clipsThumbURL(p, clips.ThumbWidth, st.ModTime().UnixNano()),
				"uri":     (&url.URL{Scheme: "file", Path: p}).String(),
			}
			items = append(items, item)
		}
		clips.PruneThumbs(list, 0)
		return map[string]any{"clips": items, "hooks": HooksMounted()}, nil
	})
	// clips.thumb_data {path} → data: URL (when the HTTP hooks are not mounted).
	Handle("clips.thumb_data", func(_ *Server, raw json.RawMessage) (any, error) {
		a, err := clipsDecode[struct{ Path string }](raw)
		if err != nil {
			return nil, err
		}
		if !clipsServable(a.Path) {
			return nil, errors.New("forbidden")
		}
		t := clipsThumbFor(a.Path, clips.ThumbWidth)
		if t == "" {
			return nil, nil
		}
		b, err := os.ReadFile(t)
		if err != nil {
			return nil, nil
		}
		return "data:image/jpeg;base64," + base64.StdEncoding.EncodeToString(b), nil
	})
	Handle("clips.context_actions", func(_ *Server, raw json.RawMessage) (any, error) {
		a, err := clipsDecode[struct{ N int }](raw)
		if err != nil {
			return nil, err
		}
		return clips.ContextActions(a.N), nil
	})
	// clips.delete {paths} → {gone, failed}.
	Handle("clips.delete", func(_ *Server, raw json.RawMessage) (any, error) {
		a, err := clipsDecode[struct{ Paths []string }](raw)
		if err != nil {
			return nil, err
		}
		var ok []string
		for _, p := range a.Paths {
			if clipsServable(p) {
				ok = append(ok, p)
			}
		}
		gone, failed := clips.DeleteClips(ok)
		var names []string
		for _, f := range failed {
			names = append(names, filepath.Base(f))
		}
		if len(failed) > 0 {
			slog.Warn("could not delete", "clips", names)
		}
		if rec, err := clipsRecorder(); err == nil {
			rec.NoteLibraryChanged()
		}
		return map[string]any{"gone": gone, "failed": len(failed)}, nil
	})
	// clips.rename {path, stem} → {ok} | {error: key}.
	Handle("clips.rename", func(_ *Server, raw json.RawMessage) (any, error) {
		a, err := clipsDecode[struct{ Path, Stem string }](raw)
		if err != nil {
			return nil, err
		}
		if !clipsServable(a.Path) {
			return nil, errors.New("forbidden")
		}
		return clipsRename(a.Path, a.Stem), nil
	})
	Handle("clips.open_external", func(_ *Server, raw json.RawMessage) (any, error) {
		a, err := clipsDecode[struct{ Path string }](raw)
		if err != nil {
			return nil, err
		}
		if !clipsServable(a.Path) {
			return nil, errors.New("forbidden")
		}
		return clipsOpenExternally(a.Path), nil
	})
}

func clipsFileExists(p string) bool { _, err := os.Stat(p); return err == nil }

func clipsRename(clip, stem string) map[string]any {
	newStem := strings.TrimSpace(stem)
	cur := strings.TrimSuffix(filepath.Base(clip), filepath.Ext(clip))
	if newStem == "" || newStem == cur {
		return map[string]any{"unchanged": true}
	}
	if strings.Contains(newStem, "/") || newStem == "." || newStem == ".." {
		return map[string]any{"error": "clips_rename_invalid"}
	}
	target := filepath.Join(filepath.Dir(clip), newStem+filepath.Ext(clip))
	if clipsFileExists(target) {
		return map[string]any{"error": "clips_rename_taken"}
	}
	old, nw := clips.Sidecars(clip), clips.Sidecars(target)
	for i := range old {
		if clipsFileExists(old[i]) {
			if err := os.Rename(old[i], nw[i]); err != nil {
				slog.Warn("could not rename", "clip", filepath.Base(clip), "err", err)
				return map[string]any{"error": "clips_rename_failed"}
			}
		}
	}
	if err := os.Rename(clip, target); err != nil {
		slog.Warn("could not rename", "clip", filepath.Base(clip), "err", err)
		return map[string]any{"error": "clips_rename_failed"}
	}
	if rec, err := clipsRecorder(); err == nil {
		rec.NoteLibraryChanged()
	}
	return map[string]any{"ok": true, "path": target}
}
