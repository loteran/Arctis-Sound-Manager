package clips

import (
	"compress/gzip"
	"encoding/json"
	"fmt"
	"io"
	"math"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
	"time"
)

// The parity test replays testdata/parity.json.gz (written by
// testdata/gen_parity.py from the Python modules) against the Go port and
// compares the results. Like the generator it runs under a scratch HOME,
// never the user's own, and touches no bus, portal or capture.

type parityCase struct {
	Fn   string          `json:"fn"`
	Args json.RawMessage `json:"args"`
	Want json.RawMessage `json:"want"`
}

func loadParity(t *testing.T) (string, []parityCase) {
	t.Helper()
	f, err := os.Open(filepath.Join("testdata", "parity.json.gz"))
	if err != nil {
		t.Skip("testdata/parity.json.gz missing; run gen_parity.py")
	}
	defer f.Close()
	r, err := gzip.NewReader(f)
	if err != nil {
		t.Fatal(err)
	}
	b, err := io.ReadAll(r)
	if err != nil {
		t.Fatal(err)
	}
	var file struct {
		Home  string       `json:"home"`
		Cases []parityCase `json:"cases"`
	}
	if err := json.Unmarshal(b, &file); err != nil {
		t.Fatal(err)
	}
	return file.Home, file.Cases
}

// normalise round-trips v through JSON so it compares like the Python side.
func normalise(t *testing.T, v any) any {
	t.Helper()
	b, err := json.Marshal(v)
	if err != nil {
		t.Fatal(err)
	}
	var out any
	if err := json.Unmarshal(b, &out); err != nil {
		t.Fatal(err)
	}
	return out
}

func sameJSON(a, b any) bool {
	switch x := a.(type) {
	case float64:
		y, ok := b.(float64)
		return ok && (x == y || math.Abs(x-y) <= 1e-9*math.Max(1, math.Abs(x)))
	case []any:
		y, ok := b.([]any)
		if !ok || len(x) != len(y) {
			return false
		}
		for i := range x {
			if !sameJSON(x[i], y[i]) {
				return false
			}
		}
		return true
	case map[string]any:
		y, ok := b.(map[string]any)
		if !ok || len(x) != len(y) {
			return false
		}
		for k, v := range x {
			if !sameJSON(v, y[k]) {
				return false
			}
		}
		return true
	}
	return reflect.DeepEqual(a, b)
}

func decode[T any](t *testing.T, raw json.RawMessage) T {
	t.Helper()
	var v T
	if err := json.Unmarshal(raw, &v); err != nil {
		t.Fatalf("decode %s: %v", raw, err)
	}
	return v
}

func optInt(v int64, ok bool) any {
	if !ok {
		return nil
	}
	return v
}

func optStr(s string) any {
	if s == "" {
		return nil
	}
	return s
}

var contextFallback = map[string]string{
	"clips_open_folder": "Open folder", "clips_open": "Open", "clips_rename_menu": "Rename…",
	"clips_delete_one_menu": "Delete", "clips_delete_many_menu": "Delete {n} clips",
}

func runCase(t *testing.T, c parityCase) any {
	switch c.Fn {
	case "buffer":
		a := decode[struct {
			Window float64
			Video  bool
			Audio  []string
			Ops    [][]any
		}](t, c.Args)
		b := NewClipBuffer(a.Window)
		tracks := map[string]*Track{}
		if a.Video {
			tracks["video"] = b.AddVideo("video")
		}
		for _, n := range a.Audio {
			tracks[n] = b.AddAudio(n)
		}
		for _, op := range a.Ops {
			tracks[op[1].(string)].Push(Frame{PTS: int64(op[2].(float64)), Keyframe: op[3].(bool)})
		}
		want := map[string]any{"ready": b.ReadyS(), "now": b.NowNS()}
		tw := map[string]any{}
		for _, tr := range b.Tracks() {
			latest, ok := tr.LatestPTS()
			tw[tr.Name] = map[string]any{"span": tr.SpanNS(), "latest": optInt(latest, ok),
				"rate": tr.RateHz(0), "rate1": tr.RateHz(Nanoseconds), "count": len(tr.Frames)}
		}
		want["tracks"] = tw
		var takes []any
		for _, s := range []float64{0.5, 3.0, 10.0, 30.0, 120.0} {
			got, _, actual := b.Take(s)
			frames := map[string]any{}
			for name, fs := range got {
				pts := []int64{}
				for _, f := range fs {
					pts = append(pts, f.PTS)
				}
				frames[name] = pts
			}
			takes = append(takes, map[string]any{"seconds": s, "actual": actual, "frames": frames})
		}
		want["takes"] = takes
		if v := tracks["video"]; v != nil {
			now := b.NowNS()
			var sf []any
			for _, req := range []int64{Nanoseconds, 5 * Nanoseconds, 20 * Nanoseconds, 200 * Nanoseconds} {
				st, ok := v.StartFor(req, now)
				sf = append(sf, []any{req, optInt(st, ok)})
			}
			want["start_for"] = sf
		}
		return want
	case "is_export":
		return IsExport(decode[struct{ Path string }](t, c.Args).Path)
	case "clip_title":
		title, untitled := ClipTitle(decode[struct{ Path string }](t, c.Args).Path)
		if untitled {
			return "Clip"
		}
		return title
	case "sidecars":
		return Sidecars(decode[struct{ Path string }](t, c.Args).Path)
	case "export_destination":
		a := decode[struct{ Source, Suffix, Dir string }](t, c.Args)
		return ExportDestination(a.Source, a.Suffix, a.Dir)
	case "list_clips":
		a := decode[struct {
			Dir   string
			Files map[string]*int64
		}](t, c.Args)
		os.MkdirAll(a.Dir, 0o755)
		for name, mt := range a.Files {
			p := filepath.Join(a.Dir, name)
			if mt == nil {
				os.Mkdir(p, 0o755)
				continue
			}
			os.WriteFile(p, []byte("x"), 0o644)
			ts := time.Unix(*mt, 0)
			os.Chtimes(p, ts, ts)
		}
		var names []string
		for _, p := range ListClips(a.Dir) {
			names = append(names, filepath.Base(p))
		}
		return names
	case "trim":
		a := decode[struct {
			Clip       string
			Start, End float64
		}](t, c.Args)
		os.MkdirAll(filepath.Dir(a.Clip), 0o755)
		ok := WriteTrim(a.Clip, a.Start, a.End)
		var file any
		if b, err := os.ReadFile(TrimSidecar(a.Clip)); err == nil {
			file = string(b)
		}
		var read any
		if s, e, ok := ReadTrim(a.Clip); ok {
			read = []float64{s, e}
		}
		return map[string]any{"ok": ok, "file": file, "read": read}
	case "read_trim":
		a := decode[struct{ Clip, Raw string }](t, c.Args)
		side := TrimSidecar(a.Clip)
		os.MkdirAll(filepath.Dir(side), 0o755)
		os.WriteFile(side, []byte(a.Raw), 0o644)
		if s, e, ok := ReadTrim(a.Clip); ok {
			return []float64{s, e}
		}
		return nil
	case "mix":
		a := decode[struct {
			Clip string
			Mix  [][]any
		}](t, c.Args)
		var mix []MixEntry
		for _, m := range a.Mix {
			mix = append(mix, MixEntry{Name: m[0].(string), Volume: m[1].(float64), Muted: m[2].(bool)})
		}
		ok := WriteMix(a.Clip, mix)
		var file any
		if b, err := os.ReadFile(MixSidecar(a.Clip)); err == nil {
			file = string(b)
		}
		read := []any{}
		for _, m := range ReadMix(a.Clip) {
			read = append(read, []any{m.Name, m.Volume, m.Muted})
		}
		return map[string]any{"ok": ok, "file": file, "read": read}
	case "bitrate":
		a := decode[struct {
			Target, Duration float64
			Tracks           int
		}](t, c.Args)
		k, err := VideoBitrateKbps(a.Target, a.Duration, a.Tracks)
		if err != nil {
			return map[string]any{"error": err.Error()}
		}
		return map[string]any{"kbps": k}
	case "build_command":
		a := decode[struct {
			Source, Dest, Encoder string
			Start, End, Target    float64
			FPS                   int
			Tracks                [][]any
		}](t, c.Args)
		plan := ExportPlan{Source: a.Source, Destination: a.Dest, StartS: a.Start, EndS: a.End, TargetMB: a.Target, FPS: a.FPS}
		for _, tr := range a.Tracks {
			plan.Tracks = append(plan.Tracks, TrackMix{Name: tr[0].(string), Volume: tr[1].(float64), Muted: tr[2].(bool)})
		}
		argv, err := BuildCommand(plan, a.Encoder)
		if err != nil {
			return map[string]any{"error": err.Error()}
		}
		return map[string]any{"argv": argv}
	case "thumb_cache":
		a := decode[struct {
			Clip    string
			MtimeNS int64 `json:"mtime_ns"`
			Width   int
		}](t, c.Args)
		os.MkdirAll(filepath.Dir(a.Clip), 0o755)
		os.WriteFile(a.Clip, nil, 0o644)
		ts := time.Unix(0, a.MtimeNS)
		os.Chtimes(a.Clip, ts, ts)
		return ThumbCachePath(a.Clip, a.Width)
	case "thumb_command":
		a := decode[struct {
			Clip, Dest string
			Width      int
			Offset     float64
		}](t, c.Args)
		return ThumbCommand(a.Clip, a.Dest, a.Width, a.Offset)
	case "is_not_a_game":
		return IsNotAGame(decode[struct{ Name string }](t, c.Args).Name)
	case "track_label":
		return TrackLabel(decode[struct{ App string }](t, c.Args).App)
	case "capture_stream_properties":
		return CaptureStreamProperties(decode[struct{ Track string }](t, c.Args).Track)
	case "track_title":
		return TrackTitle(decode[struct{ Track string }](t, c.Args).Track)
	case "unique_tracks":
		a := decode[struct{ Tracks [][]string }](t, c.Args)
		var in []AudioTrack
		for _, tr := range a.Tracks {
			in = append(in, AudioTrack{Name: tr[0], Source: tr[1]})
		}
		out := [][]string{}
		for _, tr := range UniqueTracks(in) {
			out = append(out, []string{tr.Name, tr.Source})
		}
		return out
	case "convert_chain":
		a := decode[struct {
			GL  bool
			FPS int
		}](t, c.Args)
		return ConvertChain(a.GL, a.FPS)
	case "video_branch":
		a := decode[struct{ Source, Convert, Encoder string }](t, c.Args)
		return VideoBranch(a.Source, a.Convert, a.Encoder)
	case "tokens":
		a := decode[struct{ Steps [][]any }](t, c.Args)
		os.Remove(TokenFile())
		var log []any
		for _, s := range a.Steps {
			game, _ := s[3].(string)
			window := s[2].(bool)
			if s[0] == "save" {
				SaveToken(s[1].(string), window, game)
				b, _ := os.ReadFile(TokenFile())
				log = append(log, string(b))
			} else {
				log = append(log, optStr(LoadToken(window, game)))
			}
		}
		return log
	case "clip_size":
		return ClipSize(decode[struct{ Size int64 }](t, c.Args).Size)
	case "clip_caption":
		a := decode[struct {
			Mtime float64
			Size  int64
		}](t, c.Args)
		return ClipCaption(a.Mtime, a.Size)
	case "fps_options":
		a := decode[struct{ Recorded *float64 }](t, c.Args)
		var opts []FPSOption
		if a.Recorded == nil {
			opts = FPSOptions(0, false)
		} else {
			opts = FPSOptions(*a.Recorded, true)
		}
		var out []any
		for _, o := range opts {
			label := o.Label
			switch o.Key {
			case "clip_fps_source":
				label = "As recorded"
			case "clip_fps_original":
				label = strings.ReplaceAll("{n} fps (original)", "{n}", o.N)
			}
			var v any
			if o.Value != 0 {
				v = o.Value
			}
			out = append(out, []any{label, v})
		}
		return out
	case "slider_gain":
		return SliderGain(decode[struct{ Position int }](t, c.Args).Position)
	case "slider_position":
		return SliderPosition(decode[struct{ Gain float64 }](t, c.Args).Gain)
	case "context_actions":
		var out []any
		for _, a := range ContextActions(decode[struct{ N int }](t, c.Args).N) {
			label := ""
			if a.Name != "" {
				label = strings.ReplaceAll(contextFallback[a.Key], "{n}", fmt.Sprint(a.N))
			}
			out = append(out, []any{a.Name, label, a.Enabled})
		}
		return out
	case "packages_in":
		return append([]string{}, PackagesIn(decode[struct{ Argv []string }](t, c.Args).Argv)...)
	case "manual_command":
		return optStr(ManualCommand(decode[struct{ Argvs [][]string }](t, c.Args).Argvs))
	case "last_line":
		return LastLine(decode[struct{ Output string }](t, c.Args).Output)
	case "dependency_conflict":
		return LooksLikeDependencyConflict(decode[struct{ Output string }](t, c.Args).Output)
	case "batch_argv":
		a := decode[struct {
			Argvs [][]string
			Keep  bool
		}](t, c.Args)
		return BatchArgv([]string{"pkexec"}, a.Argvs, a.Keep)
	}
	t.Fatalf("unknown parity fn %q", c.Fn)
	return nil
}

func TestParity(t *testing.T) {
	home, cases := loadParity(t)
	os.RemoveAll(home)
	if err := os.MkdirAll(home, 0o755); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { os.RemoveAll(home) })
	t.Setenv("HOME", home)
	t.Setenv("TZ", "UTC")
	for _, kv := range os.Environ() {
		if strings.HasPrefix(kv, "XDG_") {
			t.Setenv(strings.SplitN(kv, "=", 2)[0], "")
			os.Unsetenv(strings.SplitN(kv, "=", 2)[0])
		}
	}
	time.Local = time.UTC
	// The export destinations collide with files the generator created.
	dest := filepath.Join(home, "dest")
	os.MkdirAll(dest, 0o755)
	for _, n := range []string{"a_share.mp4", "b_share.mp4", "b_share_2.mp4", "c d_share.mp4"} {
		os.WriteFile(filepath.Join(dest, n), nil, 0o644)
	}

	failed := map[string]int{}
	for i, c := range cases {
		var want any
		if err := json.Unmarshal(c.Want, &want); err != nil {
			t.Fatal(err)
		}
		got := normalise(t, runCase(t, c))
		if !sameJSON(want, got) {
			failed[c.Fn]++
			if failed[c.Fn] <= 3 {
				t.Errorf("case %d %s %s:\n want %s\n  got %s", i, c.Fn, c.Args, c.Want, mustJSON(got))
			}
		}
	}
	for fn, n := range failed {
		t.Errorf("%s: %d mismatches", fn, n)
	}
	t.Logf("%d parity cases", len(cases))
}

func mustJSON(v any) string {
	b, _ := json.Marshal(v)
	return string(b)
}
