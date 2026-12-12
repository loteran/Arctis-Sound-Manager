// asm-setup is the Go port of scripts/setup.py: the per-user post-install
// step (PipeWire confs, HRIR, desktop entry, udev rules, services,
// autostart). Like the Python script it takes no options: any arguments are
// ignored and the setup runs.
package main

import (
	"os"

	"github.com/loteran/arctis-sound-manager/go/internal/setup"
)

func main() {
	os.Exit(setup.Default().Main())
}
