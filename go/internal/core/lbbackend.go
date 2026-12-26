package core

import (
	"time"

	"github.com/loteran/arctis-sound-manager/go/internal/loopback"
	"github.com/loteran/arctis-sound-manager/go/internal/pw"
	"github.com/loteran/arctis-sound-manager/go/internal/svc"
)

// LoopbackBackend is the loopback.Backend view of Core: pw_utils links,
// service_control, the sonar runtime and output_balance.
type LoopbackBackend struct {
	C *Core
	Sonar
}

var _ loopback.Backend = (*LoopbackBackend)(nil)

func (b *LoopbackBackend) EnsureLoopbackLink(pb, target string) (bool, error) {
	ok, _ := b.C.Tools.EnsureLoopbackLink(pb, target, nil)
	return ok, nil
}

func (b *LoopbackBackend) NodeExists(name string) (bool, error) {
	return pw.PwNodeExists(name, b.C.Tools.PwDump()), nil
}

func (b *LoopbackBackend) Restart(names []string, timeout time.Duration, force bool) error {
	b.C.Svc.Restart(svc.Opts{Timeout: timeout, Force: force}, names...)
	return nil
}

func (b *LoopbackBackend) ApplyOutputBalance(sinks []string, current *[2]float64) (bool, error) {
	l, r := BalanceLevels(b.C.General.Get)
	return ApplyBalance(b.C.Tools, b.C.Log, sinks, [2]float64{l, r}, current)
}
