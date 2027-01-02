package server

// The clip editor (gui/clip_editor.py) and the share step
// (gui/clip_share_dialog.py): the ffmpeg work behind the dialog.

import (
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"

	"github.com/loteran/arctis-sound-manager/go/internal/clips"
)

func clipsEditor(id string) (*clipEditor, error) {
	clipsCtl.mu.Lock()
	defer clipsCtl.mu.Unlock()
	e := clipsCtl.editors[id]
	if e == nil {
		return nil, errors.New("no such editor")
	}
	return e, nil
}

type clipsMixRow struct {
	Name     string `json:"name"`
	Position int    `json:"position"`
	Muted    bool   `json:"muted"`
}

type clipsRemember struct {
	ID    string        `json:"id"`
	Start float64       `json:"start"`
	End   float64       `json:"end"`
	Mix   []clipsMixRow `json:"mix"`
}

// remember is ClipEditor._remember: the trim, and slider/100 per channel.
func (e *clipEditor) remember(r clipsRemember) {
	clips.WriteTrim(e.path, r.Start, r.End)
	if len(r.Mix) > 0 {
		var mix []clips.MixEntry
		for _, m := range r.Mix {
			mix = append(mix, clips.MixEntry{Name: m.Name, Volume: float64(m.Position) / 100.0, Muted: m.Muted})
		}
		clips.WriteMix(e.path, mix)
	}
}

func init() {
	// clips.editor.open {path} → what the dialog is built from.
	Handle("clips.editor.open", func(_ *Server, raw json.RawMessage) (any, error) {
		a, err := clipsDecode[struct{ Path string }](raw)
		if err != nil {
			return nil, err
		}
		if !clipsServable(a.Path) || !clipsFileExists(a.Path) {
			return nil, errors.New("forbidden")
		}
		work, err := os.MkdirTemp("", "asm-clip-")
		if err != nil {
			return nil, err
		}
		e := &clipEditor{path: a.Path, workdir: work, duration: clips.DurationS(a.Path)}
		e.tracks = clips.ProbeTracks(a.Path)
		clipsCtl.mu.Lock()
		if clipsCtl.editors == nil {
			clipsCtl.editors = map[string]*clipEditor{}
		}
		clipsCtl.nextEdit++
		id := strconv.Itoa(clipsCtl.nextEdit)
		clipsCtl.editors[id] = e
		clipsCtl.mu.Unlock()

		var trim any
		if s, en, ok := clips.ReadTrim(a.Path); ok {
			trim = []float64{s, en}
		}
		remembered := map[string]clips.MixEntry{}
		for _, m := range clips.ReadMix(a.Path) {
			remembered[m.Name] = m
		}
		rows := []clipsMixRow{}
		for _, n := range e.tracks {
			m, ok := remembered[n]
			if !ok {
				m = clips.MixEntry{Name: n, Volume: 1.0}
			}
			rows = append(rows, clipsMixRow{Name: n, Position: clips.SliderPosition(m.Volume), Muted: m.Muted})
		}
		rec, recOK := clips.RecordedFPS(a.Path, e.duration)
		_, ffErr := exec.LookPath("ffmpeg")
		return map[string]any{
			"id": id, "path": a.Path, "name": filepath.Base(a.Path), "duration": e.duration,
			"trim": trim, "tracks": rows, "fps_options": clips.FPSOptions(rec, recOK),
			"sizes": []any{nil, 10.0, 25.0, 50.0, 100.0}, "video": clipsFileURL(a.Path),
			"hooks": HooksMounted(), "has_ffmpeg": ffErr == nil,
		}, nil
	})
	// clips.editor.split {id} → per-channel file URLs ([] when it failed).
	Handle("clips.editor.split", func(_ *Server, raw json.RawMessage) (any, error) {
		a, err := clipsDecode[struct{ ID string }](raw)
		if err != nil {
			return nil, err
		}
		e, err := clipsEditor(a.ID)
		if err != nil {
			return nil, err
		}
		e.files = clips.SplitTracks(e.path, len(e.tracks), e.workdir)
		urls := []string{}
		for _, f := range e.files {
			urls = append(urls, clipsFileURL(f))
		}
		return urls, nil
	})
	// clips.editor.scan {id} → which channels are silent.
	Handle("clips.editor.scan", func(_ *Server, raw json.RawMessage) (any, error) {
		a, err := clipsDecode[struct{ ID string }](raw)
		if err != nil {
			return nil, err
		}
		e, err := clipsEditor(a.ID)
		if err != nil {
			return nil, err
		}
		flags := clips.SilentTracks(e.path, len(e.tracks))
		if flags == nil {
			flags = []bool{}
		}
		return flags, nil
	})
	// clips.editor.estimate {target, length, tracks} → {kbps} | {error}.
	Handle("clips.editor.estimate", func(_ *Server, raw json.RawMessage) (any, error) {
		a, err := clipsDecode[struct {
			Target float64
			Length float64
			Tracks int
		}](raw)
		if err != nil {
			return nil, err
		}
		kbps, err := clips.VideoBitrateKbps(a.Target, a.Length, max(1, a.Tracks))
		if err != nil {
			return map[string]any{"error": err.Error()}, nil
		}
		return map[string]any{"kbps": kbps}, nil
	})
	Handle("clips.editor.remember", func(_ *Server, raw json.RawMessage) (any, error) {
		a, err := clipsDecode[clipsRemember](raw)
		if err != nil {
			return nil, err
		}
		e, err := clipsEditor(a.ID)
		if err != nil {
			return nil, err
		}
		e.remember(a)
		return true, nil
	})
	// clips.editor.export {id, start, end, target, fps, mix} → {path, name,
	// size_mb} | {error}.
	Handle("clips.editor.export", func(_ *Server, raw json.RawMessage) (any, error) {
		a, err := clipsDecode[struct {
			clipsRemember
			Target float64 `json:"target"`
			FPS    int     `json:"fps"`
		}](raw)
		if err != nil {
			return nil, err
		}
		e, err := clipsEditor(a.ID)
		if err != nil {
			return nil, err
		}
		var dest string
		if err := os.MkdirAll(clips.ShareDir(), 0o777); err != nil {
			slog.Warn("cannot prepare the share folder", "err", err)
			dest = filepath.Join(filepath.Dir(e.path), stemOfBase(e.path)+"_share"+clips.ShareSuffix)
		} else {
			dest = clips.ExportDestination(e.path, clips.ShareSuffix, "")
		}
		e.remember(a.clipsRemember)
		var tracks []clips.TrackMix
		for _, m := range a.Mix {
			tracks = append(tracks, clips.TrackMix{Name: m.Name, Volume: clips.SliderGain(m.Position), Muted: m.Muted})
		}
		plan := clips.ExportPlan{Source: e.path, Destination: dest, StartS: a.Start, EndS: a.End,
			TargetMB: a.Target, Tracks: tracks, FPS: a.FPS}
		out, err := clips.Export(plan, 0)
		if err != nil {
			return map[string]any{"error": err.Error()}, nil
		}
		if out == "" {
			return map[string]any{"failed": true}, nil
		}
		if rec, err := clipsRecorder(); err == nil {
			rec.NoteLibraryChanged()
		}
		return clipsShareInfo(out), nil
	})
	// clips.editor.close {id, start, end, mix} → remember, drop the channels.
	Handle("clips.editor.close", func(_ *Server, raw json.RawMessage) (any, error) {
		a, err := clipsDecode[struct {
			clipsRemember
			Remember bool `json:"remember"`
		}](raw)
		if err != nil {
			return nil, err
		}
		e, err := clipsEditor(a.ID)
		if err != nil {
			return nil, err
		}
		if a.Remember {
			e.remember(a.clipsRemember)
		}
		clipsCtl.mu.Lock()
		delete(clipsCtl.editors, a.ID)
		clipsCtl.mu.Unlock()
		os.RemoveAll(e.workdir)
		if rec, err := clipsRecorder(); err == nil {
			rec.NoteLibraryChanged()
		}
		return true, nil
	})

	// ── share ──
	Handle("clips.share.folder", func(_ *Server, raw json.RawMessage) (any, error) {
		a, err := clipsDecode[struct{ Path string }](raw)
		if err != nil {
			return nil, err
		}
		if !clipsServable(a.Path) {
			return nil, errors.New("forbidden")
		}
		return clipsOpenExternally(filepath.Dir(a.Path)), nil
	})
	// clips.share.copy {path} → {copied} when a clipboard tool took the file.
	Handle("clips.share.copy", func(_ *Server, raw json.RawMessage) (any, error) {
		a, err := clipsDecode[struct{ Path string }](raw)
		if err != nil {
			return nil, err
		}
		if !clipsServable(a.Path) {
			return nil, errors.New("forbidden")
		}
		return map[string]any{"copied": clipsCopyFile(a.Path)}, nil
	})
}

func stemOfBase(p string) string {
	b := filepath.Base(p)
	return b[:len(b)-len(filepath.Ext(b))]
}

func clipsShareInfo(p string) map[string]any {
	info := map[string]any{"path": p, "name": filepath.Base(p),
		"uri": (&url.URL{Scheme: "file", Path: p}).String(), "url": clipsFileURL(p)}
	if st, err := os.Stat(p); err == nil {
		info["size_mb"] = float64(st.Size()) / (1024 * 1024)
		info["thumb"] = clipsThumbURL(p, 320, st.ModTime().UnixNano())
	}
	return info
}

// clipsCopyFile puts the file (uri-list) on the clipboard through
// wl-copy / xclip; false when neither is there (the page copies the path).
func clipsCopyFile(p string) bool {
	uri := (&url.URL{Scheme: "file", Path: p}).String() + "\r\n"
	for _, argv := range [][]string{
		{"wl-copy", "--type", "text/uri-list"},
		{"xclip", "-selection", "clipboard", "-t", "text/uri-list"},
	} {
		if _, err := exec.LookPath(argv[0]); err != nil {
			continue
		}
		cmd := exec.Command(argv[0], argv[1:]...)
		in, err := cmd.StdinPipe()
		if err != nil {
			continue
		}
		if err := cmd.Start(); err != nil {
			continue
		}
		fmt.Fprint(in, uri)
		in.Close()
		go cmd.Wait()
		return true
	}
	return false
}
