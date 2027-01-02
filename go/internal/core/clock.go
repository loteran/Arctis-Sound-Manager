package core

import (
	"context"
	"time"

	"github.com/loteran/arctis-sound-manager/go/internal/health"
	"github.com/loteran/arctis-sound-manager/go/internal/watchdog"
)

// RealClock is watchdog.Clock on the system clock.
type RealClock struct{}

var _ watchdog.Clock = RealClock{}

func (RealClock) Now() float64 { return health.Monotonic() }

func (RealClock) Sleep(ctx context.Context, s float64) error {
	t := time.NewTimer(time.Duration(s * float64(time.Second)))
	defer t.Stop()
	select {
	case <-ctx.Done():
		return ctx.Err()
	case <-t.C:
		return nil
	}
}

func (RealClock) AfterFunc(s float64, f func()) watchdog.Timer {
	return time.AfterFunc(time.Duration(s*float64(time.Second)), f)
}
