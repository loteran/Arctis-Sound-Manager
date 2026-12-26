package clips

// clip_export.py — trim a clip, mix its tracks down, hit a target size.

import (
	"fmt"
	"log/slog"
	"math"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"

	"github.com/loteran/arctis-sound-manager/go/internal/pyfmt"
)

const (
	AudioKbps    = 128
	SizeHeadroom = 0.94
	MinVideoKbps = 300
	ShareSuffix  = ".mp4"
	SilentPeakDB = -70.0
)

// ExportFPSChoices are the export rates offered on top of "leave it alone".
var ExportFPSChoices = []int{15, 30, 60}

// TrackMix is how one audio track is treated in the export.
type TrackMix struct {
	Name   string  `json:"name"`
	Volume float64 `json:"volume"`
	Muted  bool    `json:"muted"`
}

// Gain is 0 when muted, else max(0, volume).
func (t TrackMix) Gain() float64 {
	if t.Muted {
		return 0
	}
	return math.Max(0, t.Volume)
}

// ExportPlan is everything the export needs.
type ExportPlan struct {
	Source      string
	Destination string
	StartS      float64
	EndS        float64
	TargetMB    float64 // 0: none
	Tracks      []TrackMix
	FPS         int // 0: none
}

// DurationS is max(0, end - start).
func (p ExportPlan) DurationS() float64 { return math.Max(0, p.EndS-p.StartS) }

// ValueError is Python's ValueError (the message is user-facing).
type ValueError struct{ Msg string }

func (e *ValueError) Error() string { return e.Msg }

// pyG is format(x, "g").
func pyG(x float64) string {
	s := strconv.FormatFloat(x, 'g', 6, 64)
	// Go's 'g' keeps trailing zeros in the mantissa only with '#'; it writes
	// exponents as e+06 like Python.
	if strings.ContainsAny(s, "e") {
		mant, exp, _ := strings.Cut(s, "e")
		if strings.Contains(mant, ".") {
			mant = strings.TrimRight(strings.TrimRight(mant, "0"), ".")
		}
		return mant + "e" + exp
	}
	if strings.Contains(s, ".") {
		s = strings.TrimRight(strings.TrimRight(s, "0"), ".")
	}
	return s
}

// pyFixed is format(x, ".Nf").
func pyFixed(x float64, n int) string { return strconv.FormatFloat(x, 'f', n, 64) }

// VideoBitrateKbps is the bitrate that lands durationS inside targetMB.
func VideoBitrateKbps(targetMB, durationS float64, trackCount int) (int, error) {
	if durationS <= 0 {
		return 0, &ValueError{"clip has no duration"}
	}
	if targetMB <= 0 {
		return 0, &ValueError{"target size must be positive"}
	}
	total := targetMB * 8 * 1024 * SizeHeadroom
	audio := float64(AudioKbps) * durationS * float64(max(1, trackCount))
	kbps := int((total - audio) / durationS)
	if kbps < MinVideoKbps {
		return 0, &ValueError{fmt.Sprintf("%s MB is not enough for %ss (%d kbit/s of video) — trim it shorter or pick a larger size",
			pyG(targetMB), pyFixed(durationS, 0), kbps)}
	}
	return kbps, nil
}

func ffmpegOr() string {
	if p := Which("ffmpeg"); p != "" {
		return p
	}
	return "ffmpeg"
}

// pyGain3 is f"{gain:.3f}".
func pyGain3(g float64) string { return pyFixed(g, 3) }

// BuildCommand is the ffmpeg invocation for plan (encoder "" = libx264).
func BuildCommand(plan ExportPlan, encoder string) ([]string, error) {
	if encoder == "" {
		encoder = "libx264"
	}
	if len(plan.Tracks) == 0 {
		return nil, &ValueError{"no audio tracks selected"}
	}
	var audible []TrackMix
	for _, t := range plan.Tracks {
		if t.Gain() > 0 {
			audible = append(audible, t)
		}
	}
	cmd := []string{ffmpegOr(), "-hide_banner", "-loglevel", "error", "-y"}
	if plan.StartS > 0 {
		cmd = append(cmd, "-ss", pyFixed(plan.StartS, 3))
	}
	cmd = append(cmd, "-i", plan.Source)
	if plan.DurationS() > 0 {
		cmd = append(cmd, "-t", pyFixed(plan.DurationS(), 3))
	}
	if len(audible) > 0 {
		var parts []string
		inputs := ""
		for i, t := range plan.Tracks {
			if t.Gain() > 0 {
				parts = append(parts, fmt.Sprintf("[0:a:%d]volume=%s[a%d]", i, pyGain3(t.Gain()), i))
				inputs += fmt.Sprintf("[a%d]", i)
			}
		}
		parts = append(parts, fmt.Sprintf("%samix=inputs=%d:normalize=0,alimiter=limit=0.97:level=false:attack=5:release=60[aout]", inputs, len(audible)))
		cmd = append(cmd, "-filter_complex", strings.Join(parts, ";"), "-map", "0:v:0", "-map", "[aout]")
	} else {
		cmd = append(cmd, "-map", "0:v:0", "-an")
	}
	if plan.TargetMB != 0 {
		kbps, err := VideoBitrateKbps(plan.TargetMB, plan.DurationS(), max(len(audible), 1))
		if err != nil {
			return nil, err
		}
		if encoder == "h264_nvenc" {
			cmd = append(cmd, "-c:v", encoder, "-preset", "p5", "-rc", "vbr")
		} else {
			cmd = append(cmd, "-c:v", "libx264", "-preset", "medium")
		}
		cmd = append(cmd, "-b:v", strconv.Itoa(kbps)+"k",
			"-maxrate", strconv.Itoa(int(float64(kbps)*1.2))+"k", "-bufsize", strconv.Itoa(kbps*2)+"k")
	} else if plan.FPS != 0 {
		if encoder == "h264_nvenc" {
			cmd = append(cmd, "-c:v", encoder, "-preset", "p5", "-rc", "vbr", "-cq", "20", "-b:v", "0")
		} else {
			cmd = append(cmd, "-c:v", "libx264", "-preset", "veryfast", "-crf", "20")
		}
	} else {
		cmd = append(cmd, "-c:v", "copy")
	}
	if plan.FPS != 0 {
		cmd = append(cmd, "-r", strconv.Itoa(plan.FPS))
	}
	if len(audible) > 0 {
		cmd = append(cmd, "-c:a", "aac", "-b:a", strconv.Itoa(AudioKbps)+"k")
	}
	cmd = append(cmd, "-movflags", "+faststart", plan.Destination)
	return cmd, nil
}

var (
	gpuMu     sync.Mutex
	gpuEnc    string
	gpuProbed bool
)

// GPUEncoder is h264_nvenc when it can actually encode here. Probed once.
func GPUEncoder() string {
	gpuMu.Lock()
	defer gpuMu.Unlock()
	if gpuProbed {
		return gpuEnc
	}
	gpuProbed = true
	ff := Which("ffmpeg")
	if ff == "" {
		return ""
	}
	r, err := Run(15, ff, "-hide_banner", "-loglevel", "error", "-f", "lavfi",
		"-i", "color=c=black:s=256x144:d=0.1", "-c:v", "h264_nvenc", "-f", "null", "-")
	if err != nil {
		return ""
	}
	if r.Code == 0 {
		gpuEnc = "h264_nvenc"
	}
	return gpuEnc
}

// Export runs the export: the file written, "" on failure. A ValueError is
// returned for a plan that cannot be met.
func Export(plan ExportPlan, timeoutS float64) (string, error) {
	if timeoutS == 0 {
		timeoutS = 300
	}
	cmd, err := BuildCommand(plan, "")
	if err != nil {
		slog.Warn("cannot export", "err", err)
		return "", err
	}
	slog.Info("exporting", "from", filepath.Base(plan.Source), "to", filepath.Base(plan.Destination))
	if contains(cmd, "libx264") {
		if enc := GPUEncoder(); enc != "" {
			gcmd, err := BuildCommand(plan, enc)
			if err != nil {
				return "", err
			}
			if out := runFitted(gcmd, plan, timeoutS); out != "" {
				return out, nil
			}
			slog.Warn("export failed — retrying on the CPU", "encoder", enc)
		}
	}
	return runFitted(cmd, plan, timeoutS), nil
}

// keepFrames makes a re-encode keep every captured frame. A clip's frames
// come at irregular times, and its header only names their average rate:
// the encoder counts time in steps of that rate and drops the frames that
// share a step. Millisecond steps (Matroska's own) keep them apart.
func keepFrames(cmd []string) []string {
	n := len(cmd) - 1
	return append(append(append([]string(nil), cmd[:n]...), "-enc_time_base", "1:1000"), cmd[n])
}

// runFitted runs a size-targeted export with every frame kept, and the plain
// command when that fails or comes out over the target.
func runFitted(cmd []string, plan ExportPlan, timeoutS float64) string {
	if plan.TargetMB != 0 && plan.FPS == 0 {
		if out := runExport(keepFrames(cmd), plan, timeoutS); out != "" {
			if float64(fileSize(out)) <= plan.TargetMB*1024*1024 {
				return out
			}
			slog.Info("export came out over the target size — encoding at the clip's average rate")
		}
	}
	return runExport(cmd, plan, timeoutS)
}

func contains(l []string, s string) bool {
	for _, x := range l {
		if x == s {
			return true
		}
	}
	return false
}

func runExport(cmd []string, plan ExportPlan, timeoutS float64) string {
	r, err := Run(timeoutS, cmd...)
	if err != nil {
		slog.Error("export failed to run", "err", err)
		return ""
	}
	if r.Code != 0 {
		slog.Error("ffmpeg failed", "stderr", truncate(pyfmt.Strip(string(r.Stderr)), 400))
		os.Remove(plan.Destination)
		return ""
	}
	if fileSize(plan.Destination) <= 0 {
		slog.Error("export produced no file")
		os.Remove(plan.Destination)
		return ""
	}
	return plan.Destination
}

// ProbeTracks is the names of the audio tracks in path, in order.
func ProbeTracks(path string) []string {
	fp := Which("ffprobe")
	if fp == "" {
		return nil
	}
	r, err := Run(15, fp, "-v", "error", "-select_streams", "a",
		"-show_entries", "stream=index:stream_tags=title", "-of", "csv=p=0", path)
	if err != nil || r.Code != 0 {
		return nil
	}
	var names []string
	for n, line := range pyfmt.Splitlines(string(r.Stdout)) {
		title := ""
		if _, rest, ok := strings.Cut(line, ","); ok {
			title = pyfmt.Strip(rest)
		}
		if title == "" {
			title = fmt.Sprintf("Track %d", n+1)
		}
		names = append(names, title)
	}
	return names
}

// TrackPeakDB is the loudest sample in audio track index, ok=false unknown.
func TrackPeakDB(path string, index int, timeoutS float64) (float64, bool) {
	ff := Which("ffmpeg")
	if ff == "" {
		return 0, false
	}
	if timeoutS == 0 {
		timeoutS = 30
	}
	r, err := Run(timeoutS, ff, "-hide_banner", "-nostats", "-i", path,
		"-map", fmt.Sprintf("0:a:%d", index), "-af", "volumedetect", "-f", "null", "-")
	if err != nil {
		return 0, false
	}
	for _, line := range pyfmt.Splitlines(string(r.Stderr)) {
		if _, after, ok := strings.Cut(line, "max_volume:"); ok {
			f := strings.Fields(after)
			if len(f) == 0 {
				return 0, false
			}
			v, ok := pyfmt.ParseFloat(f[0])
			return v, ok
		}
	}
	return 0, false
}

// SplitTracks writes each of the first count audio tracks into its own
// file under into; nil if any fails.
func SplitTracks(path string, count int, into string) []string {
	ff := Which("ffmpeg")
	if ff == "" || count <= 0 {
		return nil
	}
	var out []string
	for i := 0; i < count; i++ {
		target := filepath.Join(into, fmt.Sprintf("track_%d.mka", i))
		r, err := Run(60, ff, "-hide_banner", "-loglevel", "error", "-y",
			"-i", path, "-map", fmt.Sprintf("0:a:%d", i), "-c", "copy", target)
		if err != nil {
			slog.Debug("could not split track", "index", i, "clip", filepath.Base(path), "err", err)
			return nil
		}
		if r.Code != 0 || fileSize(target) <= 0 {
			slog.Debug("track did not split", "index", i, "clip", filepath.Base(path))
			return nil
		}
		out = append(out, target)
	}
	return out
}

// SilentTracks is which of the first count audio tracks are silent.
func SilentTracks(path string, count int) []bool {
	out := make([]bool, 0, count)
	for i := 0; i < count; i++ {
		peak, ok := TrackPeakDB(path, i, 0)
		out = append(out, ok && peak <= SilentPeakDB)
	}
	return out
}

// DurationS is path's length in seconds, 0 when unreadable.
func DurationS(path string) float64 {
	fp := Which("ffprobe")
	if fp == "" {
		return 0
	}
	r, err := Run(15, fp, "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path)
	if err != nil {
		return 0
	}
	s := pyfmt.Strip(string(r.Stdout))
	if s == "" {
		return 0
	}
	v, ok := pyfmt.ParseFloat(s)
	if !ok {
		return 0
	}
	return v
}

// RecordedFPS is path's video frames over its length; ok=false unknown.
func RecordedFPS(path string, duration float64) (float64, bool) {
	fp := Which("ffprobe")
	if fp == "" || duration <= 0 {
		return 0, false
	}
	r, err := Run(15, fp, "-v", "error", "-select_streams", "v:0", "-count_packets",
		"-show_entries", "stream=nb_read_packets", "-of", "csv=p=0", path)
	if err != nil {
		return 0, false
	}
	first, _, _ := strings.Cut(pyfmt.Strip(string(r.Stdout)), ",")
	frames, ok := pyfmt.Int(first)
	if !ok {
		return 0, false
	}
	fps := float64(frames) / duration
	if fps >= 1 && fps <= 240 {
		return fps, true
	}
	return 0, false
}
