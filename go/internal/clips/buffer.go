// Package clips is the Go port of ASM's Clips feature: the rolling
// screen + multi-track audio capture (clip_capture.py, clip_buffer.py), the
// clip library and its sidecars (clip_library.py), poster frames
// (clip_thumbs.py), share exports (clip_export.py), save feedback
// (clip_feedback.py), the GlobalShortcuts binding (clip_shortcut.py), the
// install/remove logic (gui/clips_setup.py) and the page's capture state
// machine (gui/clips_page.py).
package clips

import "log/slog"

// clip_buffer.py — rolling buffer of encoded media. Pure logic: the trimming
// rules are testable without a screen, a GPU or a compositor.

// Nanoseconds is clip_buffer.NANOSECONDS.
const Nanoseconds = 1_000_000_000

// StaleVideoNS is how far the newest video frame may trail the newest audio
// before the video track counts as dead.
const StaleVideoNS = 5 * Nanoseconds

// Frame is one encoded unit with the pts it was captured at (ns).
type Frame struct {
	PTS      int64
	Payload  []byte
	Keyframe bool
	Duration int64
}

// Track is a single stream's rolling window of frames.
type Track struct {
	Name     string
	WindowNS int64
	Frames   []Frame
}

// Push appends frame and drops whatever has aged out of the window.
// Out-of-order frames are dropped.
func (t *Track) Push(f Frame) {
	if n := len(t.Frames); n > 0 && f.PTS < t.Frames[n-1].PTS {
		slog.Debug("dropping out-of-order frame", "track", t.Name, "pts", f.PTS, "last", t.Frames[n-1].PTS)
		return
	}
	t.Frames = append(t.Frames, f)
	t.evict(f.PTS)
}

func (t *Track) evict(now int64) {
	horizon := now - t.WindowNS
	if len(t.Frames) == 0 || t.Frames[0].PTS >= horizon {
		return
	}
	keepFrom := 0
	for i, f := range t.Frames {
		if f.PTS >= horizon {
			break
		}
		if f.Keyframe {
			keepFrom = i
		}
	}
	if keepFrom > 0 {
		// Copy down so the backing array does not grow without bound.
		n := copy(t.Frames, t.Frames[keepFrom:])
		for i := n; i < len(t.Frames); i++ {
			t.Frames[i] = Frame{}
		}
		t.Frames = t.Frames[:n]
	}
}

// SpanNS is how much history the track holds.
func (t *Track) SpanNS() int64 {
	if len(t.Frames) < 2 {
		return 0
	}
	return t.Frames[len(t.Frames)-1].PTS - t.Frames[0].PTS
}

// LatestPTS is the newest pts, ok=false when empty.
func (t *Track) LatestPTS() (int64, bool) {
	if len(t.Frames) == 0 {
		return 0, false
	}
	return t.Frames[len(t.Frames)-1].PTS, true
}

// RateHz is frames per second over the last windowNS (3 s by default).
func (t *Track) RateHz(windowNS int64) float64 {
	if windowNS == 0 {
		windowNS = 3 * Nanoseconds
	}
	if len(t.Frames) < 2 {
		return 0
	}
	cutoff := t.Frames[len(t.Frames)-1].PTS - windowNS
	first, count := int64(0), 0
	for _, f := range t.Frames {
		if f.PTS >= cutoff {
			if count == 0 {
				first = f.PTS
			}
			count++
		}
	}
	if count < 2 {
		return 0
	}
	span := t.Frames[len(t.Frames)-1].PTS - first
	if span <= 0 {
		return 0
	}
	return float64(count-1) * Nanoseconds / float64(span)
}

// StartFor picks the keyframe to start a requestedNS clip ending at nowNS.
func (t *Track) StartFor(requestedNS, nowNS int64) (int64, bool) {
	if len(t.Frames) == 0 {
		return 0, false
	}
	target := nowNS - requestedNS
	var best int64
	have := false
	for _, f := range t.Frames {
		if !f.Keyframe {
			continue
		}
		if f.PTS <= target {
			best, have = f.PTS, true
		} else if !have {
			return f.PTS, true
		} else {
			break
		}
	}
	return best, have
}

// Since is every frame from startPTS onwards.
func (t *Track) Since(startPTS int64) []Frame {
	var out []Frame
	for _, f := range t.Frames {
		if f.PTS >= startPTS {
			out = append(out, f)
		}
	}
	return out
}

// ClipBuffer is the video track plus any number of audio tracks.
type ClipBuffer struct {
	WindowNS   int64
	Video      *Track
	Audio      map[string]*Track
	audioOrder []string
}

// NewClipBuffer is ClipBuffer(window_s).
func NewClipBuffer(windowS float64) *ClipBuffer {
	return &ClipBuffer{WindowNS: int64(windowS * Nanoseconds), Audio: map[string]*Track{}}
}

// AddVideo creates the video track.
func (b *ClipBuffer) AddVideo(name string) *Track {
	b.Video = &Track{Name: name, WindowNS: b.WindowNS}
	return b.Video
}

// AddAudio creates (or replaces) an audio track.
func (b *ClipBuffer) AddAudio(name string) *Track {
	t := &Track{Name: name, WindowNS: b.WindowNS}
	if _, ok := b.Audio[name]; !ok {
		b.audioOrder = append(b.audioOrder, name)
	}
	b.Audio[name] = t
	return t
}

// Tracks is video first, then audio in insertion order.
func (b *ClipBuffer) Tracks() []*Track {
	var out []*Track
	if b.Video != nil {
		out = append(out, b.Video)
	}
	for _, n := range b.audioOrder {
		out = append(out, b.Audio[n])
	}
	return out
}

// NowNS is the most recent timestamp on any track.
func (b *ClipBuffer) NowNS() int64 {
	var now int64
	for _, t := range b.Tracks() {
		if p, ok := t.LatestPTS(); ok && p > now {
			now = p
		}
	}
	return now
}

// ReadyS is the shortest track's span, in seconds.
func (b *ClipBuffer) ReadyS() float64 {
	var min int64
	have := false
	for _, t := range b.Tracks() {
		if len(t.Frames) == 0 {
			continue
		}
		s := t.SpanNS()
		if !have || s < min {
			min, have = s, true
		}
	}
	return float64(min) / Nanoseconds
}

// Take cuts a clip of at most seconds, ending now: {track: frames}, actual s.
// Order is the order of Tracks().
func (b *ClipBuffer) Take(seconds float64) (map[string][]Frame, []string, float64) {
	requested := int64(seconds * Nanoseconds)
	now := b.NowNS()
	if now == 0 {
		return map[string][]Frame{}, nil, 0
	}
	video := b.Video
	if video != nil && len(video.Frames) == 0 {
		video = nil
	}
	if video != nil && now-video.Frames[len(video.Frames)-1].PTS > StaleVideoNS {
		slog.Warn("video stopped — saving the audio only", "ago_s", float64(now-video.Frames[len(video.Frames)-1].PTS)/Nanoseconds)
		video = nil
	}
	var start int64
	if video != nil {
		s, ok := video.StartFor(requested, now)
		if !ok {
			return map[string][]Frame{}, nil, 0
		}
		start = s
	} else {
		start = now - requested
		if start < 0 {
			start = 0
		}
	}
	out := map[string][]Frame{}
	var order []string
	for _, t := range b.Tracks() {
		if t == b.Video && video == nil {
			continue
		}
		if fr := t.Since(start); len(fr) > 0 {
			out[t.Name] = fr
			order = append(order, t.Name)
		}
	}
	return out, order, float64(now-start) / Nanoseconds
}

// Clear empties every track.
func (b *ClipBuffer) Clear() {
	for _, t := range b.Tracks() {
		t.Frames = nil
	}
}
