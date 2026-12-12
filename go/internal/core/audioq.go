package core

import (
	"fmt"
	"log/slog"
	"sync"
	"time"

	"github.com/loteran/arctis-sound-manager/go/internal/watchdog"
)

// AudioQueue is audio_actions.AudioActionQueue: one worker runs every
// action that talks to the PulseAudio/PipeWire server, in FIFO order.
type AudioQueue struct {
	Log  *slog.Logger
	once sync.Once
	jobs chan *audioJob
	mu   sync.Mutex
	// worker goroutine id stand-in: set while a job runs on the worker.
	inWorker     bool
	TimeoutCount int
	LastTimeout  time.Time
}

type audioJob struct {
	fn        func() error
	done      chan error
	mu        sync.Mutex
	cancelled bool
	started   bool
}

func (q *AudioQueue) start() {
	q.once.Do(func() {
		q.jobs = make(chan *audioJob, 1024)
		go func() {
			for j := range q.jobs {
				j.mu.Lock()
				if j.cancelled {
					j.mu.Unlock()
					continue // caller timed out before we started: drop it
				}
				j.started = true
				j.mu.Unlock()
				q.mu.Lock()
				q.inWorker = true
				q.mu.Unlock()
				err := func() (err error) {
					defer func() {
						if r := recover(); r != nil {
							err = fmt.Errorf("panic: %v", r)
						}
					}()
					return j.fn()
				}()
				q.mu.Lock()
				q.inWorker = false
				q.mu.Unlock()
				j.done <- err
			}
		}()
	})
}

// Submit queues fn (fire and forget).
func (q *AudioQueue) Submit(fn func() error) {
	q.start()
	q.jobs <- &audioJob{fn: fn, done: make(chan error, 1)}
}

// Run runs fn on the worker and waits up to timeout (watchdog.ErrAudioActionTimeout).
func (q *AudioQueue) Run(fn func() error, timeoutS float64) error {
	q.start()
	j := &audioJob{fn: fn, done: make(chan error, 1)}
	q.jobs <- j
	select {
	case err := <-j.done:
		return err
	case <-time.After(time.Duration(timeoutS * float64(time.Second))):
		j.mu.Lock()
		j.cancelled = true
		j.mu.Unlock()
		q.mu.Lock()
		q.TimeoutCount++
		q.LastTimeout = time.Now()
		q.mu.Unlock()
		if q.Log != nil {
			q.Log.Warn(fmt.Sprintf("audio action did not finish within %.1fs", timeoutS))
		}
		return watchdog.ErrAudioActionTimeout
	}
}

// Timeouts is get_queue().stats()[0].
func (q *AudioQueue) Timeouts() int {
	q.mu.Lock()
	defer q.mu.Unlock()
	return q.TimeoutCount
}
