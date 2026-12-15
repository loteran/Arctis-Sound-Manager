#!/usr/bin/env bash
# Build the Decky plugin zip: build/decky/arctis-sound-manager-decky.zip
#
# Usage: scripts/build-decky-zip.sh [VERSION]
#   VERSION defaults to pyproject.toml's; the plugin always carries ASM's
#   version, since it drives that ASM's asm-cli.
#
# The zip holds one folder, as Decky expects for "install from URL":
#   arctis-sound-manager/{dist/index.js, main.py, package.json, plugin.json, LICENSE, README.md}
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
VERSION="${1:-$(grep -m1 '^version' "$ROOT/pyproject.toml" | cut -d'"' -f2)}"
OUT="$ROOT/build/decky"
STAGE="$OUT/arctis-sound-manager"

cd "$ROOT/decky"
node -e '
  const fs = require("fs");
  const p = JSON.parse(fs.readFileSync("package.json"));
  p.version = process.argv[1];
  fs.writeFileSync("package.json", JSON.stringify(p, null, 2) + "\n");
' "$VERSION"
npx -y pnpm@9 install --frozen-lockfile
npx -y pnpm@9 run build

rm -rf "$OUT"
mkdir -p "$STAGE/dist"
cp dist/index.js "$STAGE/dist/"
cp main.py package.json plugin.json LICENSE README.md "$STAGE/"
(cd "$OUT" && zip -qr arctis-sound-manager-decky.zip arctis-sound-manager)
echo "built $OUT/arctis-sound-manager-decky.zip ($VERSION)"
