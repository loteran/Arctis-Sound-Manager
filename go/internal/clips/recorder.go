package clips

// The capture half of gui/clips_page.ClipsPage: the capture's lifetime, the
// global shortcut, following the game, and the status the page shows. The
// page itself (HTML/JS) renders State and calls these methods.

import (
	"fmt"
	"log/slog"
	"slices"
	"sync"
	"time"

	"github.com/loteran/arctis-sound-manager/go/internal/general"
	"github.com/loteran/arctis-sound-manager/go/internal/pyfmt"
)

const (
	GamePoll       = 5 * time.Second
	GameGoneGraceS = 45.0
	VideoStallS    = 10.0
	// PageDefaultFPS mirrors the page's _DEFAULT_FPS.
	PageDefaultFPS = 60
)

// Status is the page's status line: a translation key (with an argument),
// an error, or the live read-out.
type Status struct {
	Kind string `json:"kind"` // "key" | "error" | "live" | "idle" | "saved"
	Key  string `json:"key,omitempty"`
	Arg  string `json:"arg,omitempty"`
	// Saved: the file name and the measured rate (0 = unknown).
	Name string  `json:"name,omitempty"`
	FPS  float64 `json:"fps,omitempty"`
	// Warn prefixes "⚠ ".
	Warn bool `json:"warn,omitempty"`
}

// Live is the read-out while capturing.
type Live struct {
	Ready       float64  `json:"ready"`
	FPS         float64  `json:"fps"`
	Where       string   `json:"where"`
	BufferedFPS float64  `json:"buffered_fps"`
	Game        string   `json:"game"`
	Tracks      []string `json:"tracks"`
}

// State is everything the page draws from the recorder.
type State struct {
	Capturing      bool   `json:"capturing"`
	Starting       bool   `json:"starting"`
	Status         Status `json:"status"`
	Live           *Live  `json:"live,omitempty"`
	CaptureFPS     int    `json:"capture_fps"`
	Seconds        int    `json:"seconds"`
	Shortcut       string `json:"shortcut"`
	ShortcutBound  bool   `json:"shortcut_available"`
	ShortcutExists bool   `json:"shortcut_exists"`
	LibraryVersion int    `json:"library_version"`
}

// capturer is what the recorder drives (Capture, or a fake in tests).
type capturer interface {
	Start() error
	Stop()
	Restart() error
	SaveClip(seconds float64, path string) string
	ReadyS() float64
	AudioTracks() []AudioTrack
	AudioSourcesChanged() bool
	RecordingWithoutSonar() bool
	FPS() float64
	BufferedFPS() float64
	VideoStalledS() float64
	StreamLost() bool
	LastClipFPS() float64
	VideoPathLabel() string
	SetWindow(bool)
	SetMaxFPS(int)
	MaxFPSValue() int
	IsWindow() bool
}

func (c *Capture) SetWindow(w bool) { c.mu.Lock(); c.Window = w; c.mu.Unlock() }

// SetMaxFPS sets the ceiling; the convert chain carries it, so it is built anew.
func (c *Capture) SetMaxFPS(f int) {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.MaxFPS = f
	c.bmu.Lock()
	c.convertChain = nil
	c.bmu.Unlock()
}
func (c *Capture) MaxFPSValue() int { c.mu.Lock(); defer c.mu.Unlock(); return c.MaxFPS }
func (c *Capture) IsWindow() bool   { c.mu.Lock(); defer c.mu.Unlock(); return c.Window }

// NewCapturer builds a capture (a variable for tests).
var NewCapturer = func(historyS float64, fps int, window bool, game string) (capturer, error) {
	c, err := NewCapture(historyS, fps, 20000, window, game)
	if err != nil {
		return nil, err
	}
	return c, nil
}

// DetectGameStrict is detect_game(strict=True) (a variable for tests).
var DetectGameStrict = func() string { return GameName(true) }

// Monotonic is time.monotonic (a variable for tests).
var Monotonic = func() float64 { return float64(time.Now().UnixNano()) / 1e9 }

// GeneralGet reads one general setting (a variable for tests).
var GeneralGet = func(name string) any { return general.Load(slog.Default(), nil).Get(name) }

// ChosenFPS is the ceiling picked by hand, 0 when none (or not on offer).
func ChosenFPS() int {
	v, ok := general.Int(GeneralGet("clips_fps"))
	if !ok || !slices.Contains(FPSChoices, v) {
		return 0
	}
	return v
}

// SavedFPS is the ceiling to show selected.
func SavedFPS() int {
	if f := ChosenFPS(); f != 0 {
		return f
	}
	return PageDefaultFPS
}

// AutostartEnabled reads clips_autostart.
func AutostartEnabled() bool { return pyfmt.Truthy(GeneralGet("clips_autostart")) }

// CaptureWindowEnabled reads clips_capture_window.
func CaptureWindowEnabled() bool { return pyfmt.Truthy(GeneralGet("clips_capture_window")) }

// Recorder is the page's capture controller.
type Recorder struct {
	// Publish is told whenever State changes.
	Publish func(State)
	// Shortcuts: false keeps the portal binding out (tests, clipd).
	BindShortcut bool

	mu                 sync.Mutex
	capture            capturer
	err                string
	starting           bool
	status             Status
	seconds            int
	captureFPS         int
	autoStarted        bool
	gameGoneSince      float64
	gameGone           bool
	lastDetectedGame   string
	autostartFailedFor string
	autostartFailed    bool
	closing            bool
	shortcut           *ClipShortcut
	libVersion         int
	stop               chan struct{}
	pollMu             sync.Mutex
	// saveMu: one save at a time (a second press meanwhile is dropped).
	saveMu sync.Mutex
	// abortStart: told to stop while the capture was still starting (the
	// source picker can stay open for minutes).
	abortStart bool
	// userStopped: the capture was stopped by hand while stoppedFor was
	// playing; following the game leaves it off until that game is over.
	userStopped     bool
	stoppedFor      string
	stoppedGoneFrom float64
}

// NewRecorder builds the controller; Run starts its timers.
func NewRecorder(bindShortcut bool, publish func(State)) *Recorder {
	return &Recorder{Publish: publish, BindShortcut: bindShortcut, seconds: 30,
		captureFPS: SavedFPS(), status: Status{Kind: "idle"}, stop: make(chan struct{})}
}

// Run binds the shortcut and starts the 1 s tick and the 5 s game poll.
func (r *Recorder) Run() {
	if r.BindShortcut {
		// Off the portal's signal goroutine: a save (or the picker) must not
		// hold up the signals it waits for itself.
		s := NewClipShortcut(func() { go r.onShortcutFired() })
		s.OnChanged = r.publish
		r.mu.Lock()
		r.shortcut = s
		r.mu.Unlock()
		go func() {
			s.Bind()
			r.publish()
		}()
	}
	go r.loop()
}

func (r *Recorder) loop() {
	tick := time.NewTicker(time.Second)
	poll := time.NewTicker(GamePoll)
	defer tick.Stop()
	defer poll.Stop()
	r.PollGame()
	for {
		select {
		case <-r.stop:
			return
		case <-tick.C:
			// _tick: while capturing, the status line is the live
			// read-out (or the error) once a second.
			r.mu.Lock()
			on := r.capture != nil
			if on {
				r.updateStatus()
			}
			r.mu.Unlock()
			if on {
				r.publish()
			}
		case <-poll.C:
			r.PollGame()
		}
	}
}

// Shutdown releases the capture and the shortcut.
func (r *Recorder) Shutdown() {
	r.mu.Lock()
	if r.closing {
		r.mu.Unlock()
		return
	}
	r.closing = true
	close(r.stop)
	sc := r.shortcut
	r.shortcut = nil
	r.mu.Unlock()
	r.stopCapture()
	if sc != nil {
		sc.Close()
	}
}

func (r *Recorder) publish() {
	if r.Publish != nil {
		r.Publish(r.State())
	}
}

// State is the page's view of the recorder.
func (r *Recorder) State() State {
	r.mu.Lock()
	c := r.capture
	st := State{Capturing: c != nil, Starting: r.starting, Status: r.status, CaptureFPS: r.captureFPS,
		Seconds: r.seconds, LibraryVersion: r.libVersion}
	game := r.lastDetectedGame
	sc := r.shortcut
	r.mu.Unlock()
	if sc != nil {
		st.ShortcutExists = true
		st.Shortcut = sc.CurrentTrigger()
		st.ShortcutBound = sc.Available()
	}
	if c == nil && st.Status.Kind == "live" {
		st.Status = Status{Kind: "idle"}
	} else if c != nil && st.Status.Kind == "live" {
		var tracks []string
		for _, t := range c.AudioTracks() {
			tracks = append(tracks, t.Name)
		}
		st.Live = &Live{Ready: c.ReadyS(), FPS: c.FPS(), Where: c.VideoPathLabel(),
			BufferedFPS: c.BufferedFPS(), Game: game, Tracks: tracks}
	}
	return st
}

// updateStatus is _update_status: the status line goes back to what the
// recorder's state says (mu held).
func (r *Recorder) updateStatus() {
	switch {
	case r.err != "":
		r.status = Status{Kind: "error", Arg: r.err, Warn: true}
	case r.capture == nil:
		r.status = Status{Kind: "idle"}
	default:
		r.status = Status{Kind: "live"}
	}
}

func (r *Recorder) setStatus(s Status) {
	r.mu.Lock()
	r.status = s
	r.mu.Unlock()
	r.publish()
}

// SetSeconds is the Length spin box (5–300).
func (r *Recorder) SetSeconds(n int) {
	r.mu.Lock()
	r.seconds = min(max(n, 5), 300)
	r.mu.Unlock()
}

// Toggle is the Start/Stop button (clears the autostart backoff).
func (r *Recorder) Toggle() {
	r.mu.Lock()
	r.autostartFailed = false
	r.autostartFailedFor = ""
	r.autoStarted = false
	r.userStopped = r.capture != nil && r.lastDetectedGame != ""
	r.stoppedFor = r.lastDetectedGame
	r.stoppedGoneFrom = 0
	r.mu.Unlock()
	r.toggle()
}

func (r *Recorder) toggle() {
	r.mu.Lock()
	on := r.capture != nil
	r.mu.Unlock()
	if !on {
		r.startCapture()
	} else {
		r.stopCapture()
	}
}

func (r *Recorder) startCapture() {
	r.mu.Lock()
	if r.starting || r.closing || r.capture != nil {
		r.mu.Unlock()
		return
	}
	r.starting = true
	r.abortStart = false
	r.status = Status{Kind: "key", Key: "clips_starting"}
	history := max(90.0, float64(r.seconds)*2.0)
	game := r.lastDetectedGame
	r.mu.Unlock()
	r.publish()
	defer func() {
		r.mu.Lock()
		r.starting = false
		r.mu.Unlock()
		r.publish()
	}()

	c, err := NewCapturer(history, ChosenFPS(), CaptureWindowEnabled(), game)
	if err == nil {
		err = c.Start()
		if err == nil && ChosenFPS() == 0 && slices.Contains(FPSChoices, c.MaxFPSValue()) {
			r.mu.Lock()
			r.captureFPS = c.MaxFPSValue()
			r.mu.Unlock()
		}
	}
	r.mu.Lock()
	if err == nil && (r.closing || r.abortStart) {
		r.err = ""
		r.updateStatus()
		r.mu.Unlock()
		slog.Info("clips: stopped while the capture was starting — releasing it")
		c.Stop()
		return
	}
	defer r.mu.Unlock()
	if err != nil {
		r.err = err.Error()
		if _, ok := err.(*Unavailable); ok {
			slog.Warn("clip capture unavailable", "err", err)
		} else {
			slog.Error("could not start clip capture", "err", err)
		}
		r.updateStatus()
		return
	}
	r.err = ""
	r.capture = c
	r.updateStatus()
}

func (r *Recorder) stopCapture() {
	r.mu.Lock()
	c := r.capture
	r.capture = nil
	r.abortStart = r.starting
	r.mu.Unlock()
	if c != nil {
		c.Stop()
	}
	r.mu.Lock()
	r.updateStatus()
	r.mu.Unlock()
	r.publish()
}

// failRestart is the common "could not rebuild" ending.
func (r *Recorder) restartOr(c capturer, what string) {
	if err := c.Restart(); err != nil {
		slog.Warn(what, "err", err)
		r.mu.Lock()
		r.err = err.Error()
		r.mu.Unlock()
		r.stopCapture()
		return
	}
	r.mu.Lock()
	if r.capture != c { // stopped meanwhile: the restart brought it back
		r.mu.Unlock()
		c.Stop()
		return
	}
	r.err = ""
	r.updateStatus()
	r.mu.Unlock()
	r.publish()
}

// ChangeSource forgets the token and re-asks the picker.
func (r *Recorder) ChangeSource() {
	Forget()
	r.mu.Lock()
	c := r.capture
	r.mu.Unlock()
	if c == nil {
		r.setStatus(Status{Kind: "key", Key: "clips_source_forgotten"})
		return
	}
	r.restartOr(c, "could not re-open the capture source")
}

// SourceKindChanged switches screen / window capture.
func (r *Recorder) SourceKindChanged(window bool) {
	if err := SetGeneral("clips_capture_window", window); err != nil {
		slog.Warn("could not persist clips_capture_window", "err", err)
	}
	Forget()
	r.mu.Lock()
	c := r.capture
	r.mu.Unlock()
	if c == nil {
		r.setStatus(Status{Kind: "key", Key: "clips_source_forgotten"})
		return
	}
	c.SetWindow(window)
	r.restartOr(c, "could not re-open the capture source")
}

// FPSChanged remembers the ceiling and rebuilds a running capture on it.
func (r *Recorder) FPSChanged(fps int) {
	if fps == 0 {
		fps = PageDefaultFPS
	}
	if err := SetGeneral("clips_fps", fps); err != nil {
		slog.Warn("could not persist clips_fps", "err", err)
	}
	r.mu.Lock()
	r.captureFPS = fps
	c := r.capture
	r.mu.Unlock()
	if c == nil {
		r.publish()
		return
	}
	c.SetMaxFPS(fps)
	r.restartOr(c, fmt.Sprintf("could not rebuild the capture at %d fps", fps))
}

// AutostartToggled persists clips_autostart and polls when switched on.
func (r *Recorder) AutostartToggled(on bool) {
	if err := SetGeneral("clips_autostart", on); err != nil {
		slog.Warn("could not persist clips_autostart", "err", err)
	}
	r.mu.Lock()
	r.gameGone = false
	r.userStopped = false
	r.mu.Unlock()
	if on {
		r.PollGame()
	}
}

// PowerOff is the title-row switch going off: stop, and switch Clips off.
func (r *Recorder) PowerOff() {
	r.stopCapture()
	SetEnabled(false)
}

// Save writes the last seconds.
func (r *Recorder) Save() {
	if !r.saveMu.TryLock() {
		return
	}
	defer r.saveMu.Unlock()
	r.mu.Lock()
	c := r.capture
	secs := r.seconds
	r.mu.Unlock()
	if c == nil {
		return
	}
	path := c.SaveClip(float64(secs), "")
	if path == "" {
		r.setStatus(Status{Kind: "key", Key: "clips_not_ready"})
		return
	}
	r.mu.Lock()
	r.libVersion++
	r.status = Status{Kind: "saved", Name: baseName(path), FPS: c.LastClipFPS()}
	r.mu.Unlock()
	r.publish()
	ClipSaved(path, true, true)
}

func baseName(p string) string {
	for i := len(p) - 1; i >= 0; i-- {
		if p[i] == '/' {
			return p[i+1:]
		}
	}
	return p
}

// NoteLibraryChanged bumps the library version (a refresh is due).
func (r *Recorder) NoteLibraryChanged() {
	r.mu.Lock()
	r.libVersion++
	r.mu.Unlock()
	r.publish()
}

// SetStatus shows a page-provided status (e.g. after a delete).
func (r *Recorder) SetStatus(s Status) { r.setStatus(s) }

func (r *Recorder) onShortcutFired() {
	r.mu.Lock()
	on := r.capture != nil
	r.mu.Unlock()
	if !on {
		slog.Warn("clip shortcut pressed, but the capture is off")
		r.setStatus(Status{Kind: "key", Key: "clips_shortcut_idle"})
		return
	}
	r.Save()
}

// ConfigureShortcut opens the desktop's shortcut editor.
func (r *Recorder) ConfigureShortcut() {
	r.mu.Lock()
	sc := r.shortcut
	r.mu.Unlock()
	if sc != nil && !sc.Configure() {
		r.setStatus(Status{Kind: "key", Key: "clips_shortcut_no_editor"})
	}
}

// ── following the game ──────────────────────────────────────────────────────

func (r *Recorder) rebuildOnceSonarIsUp() {
	r.mu.Lock()
	c := r.capture
	r.mu.Unlock()
	if c == nil || !c.RecordingWithoutSonar() {
		return
	}
	if !SonarSinksPresent() {
		return
	}
	slog.Info("Sonar channels are up — rebuilding the capture with them")
	r.restartOr(c, "could not rebuild the capture on the Sonar channels")
}

func (r *Recorder) rebuildIfSourcesRecreated() {
	r.mu.Lock()
	c := r.capture
	r.mu.Unlock()
	if c == nil || !c.AudioSourcesChanged() {
		return
	}
	slog.Info("audio sources were recreated — rebuilding the capture on them")
	r.restartOr(c, "could not rebuild the capture on the new sources")
}

func (r *Recorder) restartIfVideoStalled(game string) {
	r.mu.Lock()
	c := r.capture
	auto := r.autoStarted
	r.mu.Unlock()
	if c == nil {
		return
	}
	lost := c.StreamLost()
	stalled := c.VideoStalledS()
	if !lost && stalled < VideoStallS {
		return
	}
	if game == "" && (auto || c.IsWindow()) {
		slog.Info("screencast ended with no game running — stopping the capture")
		r.stopCapture()
		return
	}
	slog.Warn(fmt.Sprintf("no video for %.0fs — rebuilding the capture", stalled))
	r.restartOr(c, "could not rebuild the stalled capture")
}

// PollGame starts the capture when a game shows up and drops it (after a
// grace) when the game goes — only a capture it started itself.
func (r *Recorder) PollGame() {
	if !r.pollMu.TryLock() {
		return
	}
	defer r.pollMu.Unlock()
	r.mu.Lock()
	if r.closing || r.starting {
		r.mu.Unlock()
		return
	}
	r.mu.Unlock()

	game := DetectGameStrict()
	r.mu.Lock()
	r.lastDetectedGame = game
	r.mu.Unlock()

	r.rebuildOnceSonarIsUp()
	r.rebuildIfSourcesRecreated()
	r.restartIfVideoStalled(game)

	if !AutostartEnabled() {
		return
	}
	r.mu.Lock()
	on := r.capture != nil
	if r.userStopped {
		switch {
		case game == r.stoppedFor:
			r.stoppedGoneFrom = 0
			r.mu.Unlock()
			return
		case game != "": // another game
			r.userStopped = false
		case r.stoppedGoneFrom == 0:
			r.stoppedGoneFrom = Monotonic()
		case Monotonic()-r.stoppedGoneFrom >= GameGoneGraceS:
			r.userStopped = false
		}
	}
	if game != "" {
		r.gameGone = false
		if on {
			r.mu.Unlock()
			return
		}
		if r.autostartFailed && r.autostartFailedFor == game {
			r.mu.Unlock()
			return
		}
		r.mu.Unlock()
		slog.Info(fmt.Sprintf("clips: '%s' is playing — starting the capture", game))
		r.toggle()
		r.mu.Lock()
		if r.capture != nil {
			r.autoStarted = true
			r.autostartFailed = false
			r.autostartFailedFor = ""
		} else {
			r.autostartFailed = true
			r.autostartFailedFor = game
			why := r.err
			if why == "" {
				why = "no reason given"
			}
			slog.Warn(fmt.Sprintf("clips: could not autostart the capture for '%s' (%s) — not retrying until the game changes or you start it yourself", game, why))
		}
		r.mu.Unlock()
		return
	}
	if !on || !r.autoStarted {
		r.mu.Unlock()
		return
	}
	now := Monotonic()
	if !r.gameGone {
		r.gameGone = true
		r.gameGoneSince = now
		r.mu.Unlock()
		return
	}
	if now-r.gameGoneSince < GameGoneGraceS {
		r.mu.Unlock()
		return
	}
	slog.Info(fmt.Sprintf("clips: no game for %.0fs — stopping the capture", GameGoneGraceS))
	r.gameGone = false
	r.autoStarted = false
	r.mu.Unlock()
	r.stopCapture()
}
