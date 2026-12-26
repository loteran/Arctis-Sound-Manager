package clips

import (
	"slices"
	"testing"
	"time"
)

type fakeCapture struct {
	gate             chan struct{} // Start waits for it (the source picker)
	started, stopped bool
	onRestart        func()
}

func (f *fakeCapture) Start() error                    { <-f.gate; f.started = true; return nil }
func (f *fakeCapture) Stop()                           { f.stopped = true }
func (f *fakeCapture) Restart() error                  { f.onRestart(); f.stopped = false; return nil }
func (f *fakeCapture) SaveClip(float64, string) string { return "" }
func (f *fakeCapture) ReadyS() float64                 { return 0 }
func (f *fakeCapture) AudioTracks() []AudioTrack       { return nil }
func (f *fakeCapture) AudioSourcesChanged() bool       { return false }
func (f *fakeCapture) RecordingWithoutSonar() bool     { return false }
func (f *fakeCapture) FPS() float64                    { return 0 }
func (f *fakeCapture) BufferedFPS() float64            { return 0 }
func (f *fakeCapture) VideoStalledS() float64          { return 0 }
func (f *fakeCapture) StreamLost() bool                { return false }
func (f *fakeCapture) LastClipFPS() float64            { return 0 }
func (f *fakeCapture) VideoPathLabel() string          { return "" }
func (f *fakeCapture) SetWindow(bool)                  {}
func (f *fakeCapture) SetMaxFPS(int)                   {}
func (f *fakeCapture) MaxFPSValue() int                { return 60 }
func (f *fakeCapture) IsWindow() bool                  { return false }

func fakeRecorder(t *testing.T, autostart bool) (*Recorder, *fakeCapture, *string, *float64) {
	oc, og, od, om := NewCapturer, GeneralGet, DetectGameStrict, Monotonic
	t.Cleanup(func() { NewCapturer, GeneralGet, DetectGameStrict, Monotonic = oc, og, od, om })
	f := &fakeCapture{gate: make(chan struct{}), onRestart: func() {}}
	game, now := "", 1000.0
	NewCapturer = func(float64, int, bool, string) (capturer, error) { return f, nil }
	GeneralGet = func(n string) any {
		if n == "clips_autostart" {
			return autostart
		}
		return nil
	}
	DetectGameStrict = func() string { return game }
	Monotonic = func() float64 { return now }
	return NewRecorder(false, nil), f, &game, &now
}

func TestSwitchedOffWhileThePickerIsOpen(t *testing.T) {
	for name, off := range map[string]func(*Recorder){"shutdown": (*Recorder).Shutdown, "stop": (*Recorder).stopCapture} {
		t.Run(name, func(t *testing.T) {
			r, f, _, _ := fakeRecorder(t, false)
			done := make(chan struct{})
			go func() { r.Toggle(); close(done) }()
			for !r.State().Starting {
				time.Sleep(time.Millisecond)
			}
			off(r)
			close(f.gate)
			<-done
			if !f.stopped || r.State().Capturing {
				t.Errorf("the capture kept running: stopped=%v capturing=%v", f.stopped, r.State().Capturing)
			}
		})
	}
}

func TestStoppedDuringARestart(t *testing.T) {
	r, f, _, _ := fakeRecorder(t, false)
	close(f.gate)
	r.Toggle()
	f.onRestart = r.stopCapture
	r.restartOr(f, "")
	if !f.stopped {
		t.Error("the restart brought a stopped capture back")
	}
}

func TestManualStopHoldsUntilTheGameIsOver(t *testing.T) {
	r, f, game, now := fakeRecorder(t, true)
	close(f.gate)
	poll := func(g string, after float64) bool {
		*game = g
		*now += after
		r.PollGame()
		return r.State().Capturing
	}
	if !poll("A", 5) {
		t.Fatal("the game did not start the capture")
	}
	r.Toggle()
	if poll("A", 5) || poll("", 5) || poll("A", 5) {
		t.Fatal("a manual stop was undone while the game still ran")
	}
	if !poll("B", 5) {
		t.Fatal("another game must start it again")
	}
	r.Toggle()
	poll("", 5)
	poll("", GameGoneGraceS+1)
	if !poll("B", 5) {
		t.Error("the same game, started anew, must start it again")
	}
}

func TestSizedExportKeepsEveryFrame(t *testing.T) {
	got := keepFrames([]string{"ffmpeg", "-i", "a.mkv", "b.mp4"})
	if want := []string{"ffmpeg", "-i", "a.mkv", "-enc_time_base", "1:1000", "b.mp4"}; !slices.Equal(got, want) {
		t.Errorf("got %v", got)
	}
}
