# Porting guide (Go → Rust)

`../go` is the reference: same behaviour, same files on disk, same D-Bus API,
same command output. `../go/internal/<pkg>` becomes `crates/asm-<pkg>`
(`gui/server` → `asm-guiserver`, `gui/{app,shared,window,osd,tray}` → `asm-gui`),
with the Go exported names in Rust case (`pw.IndexNodes` → `asm_pw::index_nodes`),
so other crates can predict them. Look at `asm-streamguard` for the style.

## Shared pieces
- `asm_base::Value` / `Dict` / `dict!`: every JSON or YAML value. Replaces
  `any`, `pyfmt.Obj`, `pwconf.Object`, `json.Number`. `loads`, `dumps` (Python
  format), `dumps_indent2`, `dumps_js`.
- `asm_base::pyfmt`: `repr`, `str`, `float`, `int`, `strip`, `splitlines`, …
- `asm_base::{Runner, Cmd, ExecRunner, Clock, RealClock}`: every command and
  sleep goes through these, so tests can fake them. Keep the Go's argv exactly.
- `log::info!` etc. for logging; `asm_base::logging::capture` in tests.
- `asm_base::assets`: data and config directories. `asm_base::VERSION`.
- `asm_pwlive::Live`: the PipeWire graph in-process, the same objects as
  `pw-dump`. Its `Dump` (`Vec<Arc<Value>>`) is the dump type everywhere.
- `asm_pulselive::PulseRunner`: wraps a `Runner` and answers
  `pactl --format=json list …` in-process. Binaries build their `Tools` with it.
- D-Bus: `zbus` (blocking API). YAML: `asm-yaml`.

## Rules
- Idiomatic Rust: enums, `Result`, `Option`, ownership instead of shared state
  where it fits. Not a line-by-line transliteration, and no unused code: skip Go
  helpers nothing calls. Short comments, only for what the code cannot say.
- No `unwrap`/`expect`/slicing that input, a device or another process could
  make panic. Never hold a lock while running a command or calling out.
- `unsafe` only around FFI, with a SAFETY note.
- Tests: replay the package's `../go/internal/<pkg>/testdata/parity*` files in
  place (do not copy them; `flate2` for .gz), and port the other Go tests that
  check behaviour. Tests must not touch the real HOME, session bus or PipeWire.
- A bug found in the Go: fix it in the Rust, add a test, and report it.
- New external crates: small, maintained, common ones only; put the version in
  `[workspace.dependencies]`.
- Code, comments and messages in English.

## Testing safely
End-to-end runs go through `tools/sandbox.sh`: its own PipeWire, session bus and
HOME, so the installed app and the real audio graph are left alone.
