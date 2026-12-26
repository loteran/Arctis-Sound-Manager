// asm-diag-dinit is the Go port of scripts/diag_dinit.py: a read-only
// diagnostic for dinit-based ASM installations. Like the Python script it
// takes no options (any arguments are ignored) and changes nothing.
package main

import (
	"bufio"
	"os"

	"github.com/loteran/arctis-sound-manager/go/internal/diagdinit"
)

func main() {
	out := bufio.NewWriter(os.Stdout)
	e := diagdinit.Default()
	e.Out = out
	code := e.Main(os.Stderr)
	out.Flush()
	os.Exit(code)
}
