// asm-cli is scripts/cli.py: udev rules, desktop entries, reverse-engineering
// tools, channel volumes, headset status, USB reset and the diagnostic dump.
package main

import (
	"os"

	"github.com/loteran/arctis-sound-manager/go/internal/cli"
)

func main() {
	os.Exit(cli.Run(cli.RealEnv()))
}
