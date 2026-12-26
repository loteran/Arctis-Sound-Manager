package clips

// clip_capture.ClipCapture: runs the capture and answers SaveClip from the
// rolling buffer.

import (
	"fmt"
	"log/slog"
	"math"
	"os"
	"path/filepath"
	"runtime/cgo"
	"strings"
	"sync"
	"time"
)

// Capture is ClipCapture.
type Capture struct {
	// MaxFPS is the ceiling asked of the screencast.
	MaxFPS      int
	BitrateKbps int
	Window      bool
	Game        string

	mu sync.Mutex // lifecycle: start / stop / restart / save

	bmu          sync.Mutex // the buffer, what the sinks touch, the video path
	buffer       *ClipBuffer
	caps         map[string]string
	ptsOffset    map[string]int64
	lastVideoAt  time.Time
	haveVideo    bool
	streamLost   bool
	lastClipFPS  float64
	audioTracks  []AudioTrack
	sourceIDs    map[string]int64
	sourceOrder  []string
	convertChain []string
	convertIndex int

	portal    *ScreenCastPortal
	pipeline  gstElem
	handles   []cgo.Handle
	watchStop chan struct{}
	x11Source string
}

// NewCapture is ClipCapture(history_s, fps, bitrate_kbps, window, game);
// fps 0 lets the encoder decide.
func NewCapture(historyS float64, fps, bitrateKbps int, window bool, game string) (*Capture, error) {
	if !GstInit() {
		return nil, &Unavailable{"Clip capture needs GStreamer (gst-plugins-base/good/bad, gst-plugin-pipewire)."}
	}
	if fps == 0 {
		fps = DefaultFPSFor(HaveElement)
	}
	return &Capture{
		MaxFPS: fps, BitrateKbps: bitrateKbps, Window: window, Game: game,
		buffer: NewClipBuffer(historyS), caps: map[string]string{}, ptsOffset: map[string]int64{},
	}, nil
}

// Start opens the source and builds the pipeline.
func (c *Capture) Start() error {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.start()
}

func (c *Capture) start() (err error) {
	defer func() {
		if err != nil && c.portal != nil {
			c.portal.Close() // no pipeline will ever use this session
			c.portal = nil
		}
	}()
	c.bmu.Lock()
	c.haveVideo = false
	c.streamLost = false
	c.bmu.Unlock()

	if c.portal != nil {
		c.portal.Close()
		c.portal = nil
	}

	c.x11Source = ""
	if !ScreencastPortalAvailable() {
		region := X11CaptureRegion()
		if region != nil {
			slog.Info(fmt.Sprintf("no ScreenCast portal — capturing X11 region %dx%d at %d,%d",
				region[2]-region[0]+1, region[3]-region[1]+1, region[0], region[1]))
		} else {
			slog.Info("no ScreenCast portal — capturing the whole X screen")
		}
		c.x11Source = X11Source(region, c.MaxFPS)
	}

	var fd int
	var node uint32
	if c.x11Source == "" {
		p, err := NewScreenCastPortal()
		if err != nil {
			return err
		}
		c.portal = p
		fd, node, err = p.Open(c.Window, c.Game)
		if err != nil {
			p.Close()
			c.portal = nil
			if _, ok := err.(*Unavailable); ok {
				return err
			}
			return &Unavailable{err.Error()}
		}
		slog.Info(fmt.Sprintf("screencast node %d on fd %d", node, fd))
	}

	encoder, needsGL, err := PickEncoder(HaveElement, c.MaxFPS, c.BitrateKbps)
	if err != nil {
		return err
	}
	c.bmu.Lock()
	if len(c.convertChain) == 0 {
		c.convertChain = ConvertChain(needsGL, c.MaxFPS)
		c.convertIndex = min(c.convertIndex, len(c.convertChain)-1)
	}
	convert := c.convertChain[c.convertIndex]
	c.bmu.Unlock()

	tracks := ResolveAudioSources()
	var names []string
	for _, t := range tracks {
		names = append(names, t.Source)
	}
	ids, _ := AudioSourceIDs(names)
	c.bmu.Lock()
	c.audioTracks = tracks
	c.sourceIDs = ids
	c.sourceOrder = names
	c.bmu.Unlock()
	var tn []string
	for _, t := range tracks {
		tn = append(tn, t.Name)
	}
	if len(tn) == 0 {
		slog.Info("audio tracks: none")
	} else {
		slog.Info("audio tracks: " + strings.Join(tn, ", "))
	}

	source := c.x11Source
	if source == "" {
		source = PortalSource(fd, node)
	}
	parts := VideoBranch(source, convert, encoder)
	for _, t := range tracks {
		parts = append(parts, AudioBranch(t.Name, t.Source))
	}
	desc := strings.Join(parts, " ")
	slog.Info(fmt.Sprintf("video path: %s | encoder: %s", strings.SplitN(convert, " !", 2)[0], strings.Fields(encoder)[0]))
	slog.Debug("capture pipeline: " + desc)
	pipe, err := parseLaunch(desc)
	if err != nil {
		return err
	}
	c.pipeline = pipe
	useSystemClock(pipe)

	c.bmu.Lock()
	c.buffer.AddVideo("video")
	for _, t := range tracks {
		c.buffer.AddAudio(t.Name)
	}
	c.bmu.Unlock()
	c.wireSink("video", "video")
	for _, t := range tracks {
		c.wireSink("audio_"+t.Name, t.Name)
	}

	stop := make(chan struct{})
	c.watchStop = stop
	go c.watchBus(pipe, stop)

	setState(pipe, true)
	return nil
}

func (c *Capture) wireSink(element, track string) {
	sink := byName(c.pipeline, element)
	if sink == nil {
		slog.Warn("appsink missing from the pipeline", "element", element)
		return
	}
	c.handles = append(c.handles, wireSink(sink, &sinkTarget{c: c, track: track, video: track == "video"}))
	unref(sink)
}

func (c *Capture) onSample(track string, video bool, caps string, pts, duration int64, keyframe bool, payload []byte) {
	c.bmu.Lock()
	defer c.bmu.Unlock()
	if _, ok := c.caps[track]; !ok && caps != "" {
		c.caps[track] = caps
	}
	pts = c.toRunningTime(track, pts)
	if !video {
		keyframe = true
	} else {
		c.lastVideoAt = time.Now()
		c.haveVideo = true
	}
	if payload == nil {
		return
	}
	var target *Track
	if video {
		target = c.buffer.Video
	} else {
		target = c.buffer.Audio[track]
	}
	if target != nil {
		target.Push(Frame{PTS: pts, Payload: payload, Keyframe: keyframe, Duration: duration})
	}
}

// toRunningTime maps a track's own timestamps onto the pipeline's running
// time (bmu held).
func (c *Capture) toRunningTime(track string, pts int64) int64 {
	off, ok := c.ptsOffset[track]
	if !ok {
		running := pts
		if c.pipeline != nil {
			if rt, ok := runningTime(c.pipeline); ok {
				running = rt
			}
		}
		off = pts - running
		c.ptsOffset[track] = off
		if off != 0 {
			slog.Debug(fmt.Sprintf("track %s: rebasing timestamps by %.3fs", track, float64(off)/Nanoseconds))
		}
	}
	return max(pts-off, 0)
}

func (c *Capture) watchBus(pipe gstElem, stop chan struct{}) {
	bus := busOf(pipe)
	defer unrefBus(bus)
	for {
		select {
		case <-stop:
			return
		default:
		}
		m, ok := busPop(bus, 200_000_000, msgError|msgWarning)
		if !ok {
			continue
		}
		select {
		case <-stop:
			return
		default:
		}
		src := m.src
		if src == "" {
			src = "?"
		}
		if m.kind == 2 {
			slog.Warn(fmt.Sprintf("capture warning from %s: %s", src, m.message))
			continue
		}
		slog.Error(fmt.Sprintf("capture error from %s: %s", src, m.message))
		if m.debug != "" {
			slog.Debug(m.debug)
		}
		c.onBusError(stop)
		return
	}
}

func (c *Capture) onBusError(stop chan struct{}) {
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.watchStop != stop { // the pipeline it was watching is gone
		return
	}
	c.bmu.Lock()
	had := c.haveVideo
	c.bmu.Unlock()
	if had {
		slog.Warn("screencast stream lost after it had been running")
		c.releasePipeline()
		c.bmu.Lock()
		c.streamLost = true
		c.bmu.Unlock()
		return
	}
	if c.convertIndex+1 < len(c.convertChain) {
		c.bmu.Lock()
		c.convertIndex++
		c.bmu.Unlock()
		slog.Warn(fmt.Sprintf("video path failed — retrying on the system-memory path (%s)", c.convertChain[c.convertIndex]))
		if err := c.restart(); err != nil {
			slog.Error("could not restart capture on the fallback path", "err", err)
		}
	}
}

// Restart tears the pipeline down and builds it again.
func (c *Capture) Restart() error {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.restart()
}

func (c *Capture) restart() error {
	if c.pipeline != nil {
		c.releasePipeline()
	}
	c.bmu.Lock()
	c.buffer.Clear()
	c.caps = map[string]string{}
	c.ptsOffset = map[string]int64{}
	c.bmu.Unlock()
	if c.portal != nil {
		c.portal.Close()
	}
	c.portal = nil
	return c.start()
}

func (c *Capture) releasePipeline() {
	pipe := c.pipeline
	c.bmu.Lock()
	c.pipeline = nil
	c.bmu.Unlock()
	if c.watchStop != nil {
		close(c.watchStop)
		c.watchStop = nil
	}
	if pipe == nil {
		return
	}
	setState(pipe, false)
	unref(pipe)
	for _, h := range c.handles {
		h.Delete()
	}
	c.handles = nil
}

// Stop releases the pipeline and closes the portal session.
func (c *Capture) Stop() {
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.pipeline != nil {
		c.releasePipeline()
	}
	if c.portal != nil {
		c.portal.Close()
	}
	c.portal = nil
}

// ReadyS is the seconds of history available.
func (c *Capture) ReadyS() float64 {
	c.bmu.Lock()
	defer c.bmu.Unlock()
	return c.buffer.ReadyS()
}

// AudioTracks is what this capture records.
func (c *Capture) AudioTracks() []AudioTrack {
	c.bmu.Lock()
	defer c.bmu.Unlock()
	return append([]AudioTrack(nil), c.audioTracks...)
}

// AudioSourcesChanged is whether a recorded source has been recreated.
func (c *Capture) AudioSourcesChanged() bool {
	c.bmu.Lock()
	order := append([]string(nil), c.sourceOrder...)
	ids := c.sourceIDs
	c.bmu.Unlock()
	current, err := AudioSourceIDs(order)
	if err != nil { // could not ask: no reason to drop what is buffered
		return false
	}
	for _, name := range order {
		node := ids[name]
		if node == -1 {
			continue
		}
		if current[name] != node {
			return true
		}
	}
	return false
}

// RecordingWithoutSonar is true when no Sonar channel was there at start.
func (c *Capture) RecordingWithoutSonar() bool {
	c.bmu.Lock()
	defer c.bmu.Unlock()
	for _, t := range c.audioTracks {
		for _, m := range SonarMonitors {
			if t.Source == m.Monitor {
				return false
			}
		}
	}
	return true
}

// FPS is the live capture rate (last 3 s).
func (c *Capture) FPS() float64 {
	c.bmu.Lock()
	defer c.bmu.Unlock()
	if c.buffer.Video == nil {
		return 0
	}
	return c.buffer.Video.RateHz(0)
}

// BufferedFPS is the average rate across everything buffered.
func (c *Capture) BufferedFPS() float64 {
	c.bmu.Lock()
	defer c.bmu.Unlock()
	v := c.buffer.Video
	if v == nil || len(v.Frames) < 2 {
		return 0
	}
	span := v.SpanNS()
	if span <= 0 {
		return 0
	}
	return float64(len(v.Frames)-1) * Nanoseconds / float64(span)
}

// VideoStalledS is seconds since the last encoded video frame.
func (c *Capture) VideoStalledS() float64 {
	c.bmu.Lock()
	defer c.bmu.Unlock()
	if !c.haveVideo || c.pipeline == nil {
		return 0
	}
	return time.Since(c.lastVideoAt).Seconds()
}

// StreamLost is set when a stream that had delivered frames errored out.
func (c *Capture) StreamLost() bool {
	c.bmu.Lock()
	defer c.bmu.Unlock()
	return c.streamLost
}

// LastClipFPS is what the last saved clip measured.
func (c *Capture) LastClipFPS() float64 {
	c.bmu.Lock()
	defer c.bmu.Unlock()
	return c.lastClipFPS
}

// VideoPathLabel is "GPU", "CPU" or "".
//
// Not under c.mu: a start holds that while the source picker is open, and
// the page's state must stay readable meanwhile.
func (c *Capture) VideoPathLabel() string {
	c.bmu.Lock()
	defer c.bmu.Unlock()
	if len(c.convertChain) == 0 {
		return ""
	}
	if strings.HasPrefix(c.convertChain[c.convertIndex], "glupload") {
		return "GPU"
	}
	return "CPU"
}

// MeasuredCaps stamps the clip's real frame rate onto the video caps.
// ok=false leaves the caps alone.
func MeasuredCaps(caps string, frames []Frame) (string, float64, bool) {
	if len(frames) < 2 {
		return caps, 0, false
	}
	span := frames[len(frames)-1].PTS - frames[0].PTS
	if span <= 0 {
		return caps, 0, false
	}
	fps := float64(len(frames)-1) * Nanoseconds / float64(span)
	if !(fps >= 1.0 && fps <= 240.0) {
		slog.Debug(fmt.Sprintf("measured %.1f fps — leaving the caps alone", fps))
		return caps, 0, false
	}
	return fmt.Sprintf("%s, framerate=(fraction)%d/1000", caps, int64(math.RoundToEven(fps*1000))), fps, true
}

// ClipStamp is time.strftime("%Y-%m-%d_%H-%M-%S") (a variable for tests).
var ClipStamp = func() string { return time.Now().Format("2006-01-02_15-04-05") }

// SaveClip writes the last seconds to an .mkv; "" when nothing is buffered
// or the write failed. path "" chooses the library name.
func (c *Capture) SaveClip(seconds float64, path string) string {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.bmu.Lock()
	frames, _, actual := c.buffer.Take(seconds)
	caps := map[string]string{}
	for k, v := range c.caps {
		caps[k] = v
	}
	tracks := append([]AudioTrack(nil), c.audioTracks...)
	c.bmu.Unlock()
	if len(frames) == 0 {
		slog.Warn("nothing buffered yet — clip not saved")
		return ""
	}
	game := GameName(false)
	if path == "" {
		dir := ClipDir()
		_ = os.MkdirAll(dir, 0o777)
		path = filepath.Join(dir, ClipFileName(ClipStamp(), game))
	}
	var order []string
	for _, t := range append([]string{"video"}, trackNames(tracks)...) {
		if _, ok := frames[t]; ok {
			order = append(order, t)
		}
	}
	if !GstInit() {
		return ""
	}
	writer := newPipeline("clip-writer")
	defer func() {
		setState(writer, false)
		unref(writer)
	}()
	mux := makeElement("matroskamux", "mux")
	sink := makeElement("filesink", "sink")
	if mux == nil || sink == nil {
		slog.Error("matroskamux/filesink unavailable — cannot write the clip")
		return ""
	}
	setLocation(sink, path)
	binAdd(writer, mux)
	binAdd(writer, sink)
	if !link(mux, sink) {
		slog.Error("could not link muxer to file")
		return ""
	}
	sources := map[string]gstElem{}
	for _, track := range order {
		src := makeElement("appsrc", "src_"+track)
		queue := makeElement("queue", "q_"+track)
		if src == nil || queue == nil {
			slog.Error("appsrc/queue unavailable — cannot write the clip")
			return ""
		}
		cp := caps[track]
		if cp != "" && track == "video" {
			if out, fps, ok := MeasuredCaps(cp, frames[track]); ok {
				if capsValid(out) {
					c.bmu.Lock()
					c.lastClipFPS = fps
					c.bmu.Unlock()
					span := frames[track][len(frames[track])-1].PTS - frames[track][0].PTS
					slog.Info(fmt.Sprintf("clip video: %.1f fps measured over %.1fs", fps, float64(span)/Nanoseconds))
					cp = out
				} else {
					c.bmu.Lock()
					c.lastClipFPS = fps
					c.bmu.Unlock()
					slog.Debug("could not restamp the framerate — leaving the caps alone")
				}
			}
		}
		setupAppsrc(src, cp)
		binAdd(writer, src)
		binAdd(writer, queue)
		if !link(src, queue) {
			slog.Error(fmt.Sprintf("could not link appsrc for track '%s'", track))
			return ""
		}
		tmpl := "audio_%u"
		if track == "video" {
			tmpl = "video_%u"
		}
		switch linkRequest(queue, mux, tmpl) {
		case -1:
			slog.Error(fmt.Sprintf("muxer refused a '%s' pad for track '%s'", tmpl, track))
			return ""
		case 0:
			slog.Error(fmt.Sprintf("could not link track '%s' into the muxer", track))
			return ""
		}
		sources[track] = src
	}
	if !setState(writer, true) {
		slog.Error("clip writer refused to start")
		return ""
	}
	var base int64 = math.MaxInt64
	for _, fr := range frames {
		if fr[0].PTS < base {
			base = fr[0].PTS
		}
	}
	for _, track := range order {
		src := sources[track]
		for _, f := range frames[track] {
			if ret := pushBuffer(src, f, max(f.PTS-base, 0)); ret != 0 {
				slog.Error(fmt.Sprintf("track '%s': push rejected (%d) — clip truncated", track, ret))
				break
			}
		}
		endOfStream(src)
	}
	bus := busOf(writer)
	m, ok := busPop(bus, 30*Nanoseconds, msgEOS|msgError)
	unrefBus(bus)
	setState(writer, false)
	if !ok {
		slog.Error(fmt.Sprintf("clip writer timed out before EOS — %s is incomplete", path))
		return ""
	}
	if m.kind == 1 {
		slog.Error("clip writer failed: " + m.message)
		if m.debug != "" {
			slog.Debug(m.debug)
		}
		os.Remove(path)
		return ""
	}
	size := fileSize(path)
	if size <= 0 {
		slog.Error("clip writer produced an empty file — " + path)
		os.Remove(path)
		return ""
	}
	finishMatroska(path, order, frames)
	g := ""
	if game != "" {
		g = ", " + game
	}
	slog.Info(fmt.Sprintf("clip saved: %s (%.1fs, %d tracks, %.1f MB%s)", path, actual, len(order), float64(size)/(1024*1024), g))
	return path
}

func trackNames(t []AudioTrack) []string {
	out := make([]string, len(t))
	for i, x := range t {
		out[i] = x.Name
	}
	return out
}
