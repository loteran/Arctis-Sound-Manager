#!/bin/sh
# Run the behaviour oracle in CI, inside an Arch Linux container.
#
#   docker run --rm --privileged -v "$PWD:/repo:ro" -v "$OUT:/out" \
#       archlinux:latest sh /repo/oracle/ci.sh /repo /out
#
# Arch, not the Ubuntu runner itself: Ubuntu 24.04 ships WirePlumber 0.4, far
# behind what ASM's users run; Arch has the current PipeWire and WirePlumber.
# The container must be privileged (mount and user namespaces) and the host
# must allow unprivileged user namespaces (on Ubuntu 24.04:
# kernel.apparmor_restrict_unprivileged_userns=0) — see oracle/preflight.sh.
#
# Two passes of 60 s: at rest, and at rest with the GUI (offscreen). The GUI
# pass is the one that catches the interface's own loops (#479: the GUI opened
# a D-Bus connection per status poll for days, unseen because nobody ran the
# bench with --gui).
#
# Exit code: 0 no untracked violation, 1 untracked violations, 2 a bench
# failed to start. Each pass leaves <name>.log and <name>.json in OUT.
set -u
REPO=${1:-/repo}
OUT=${2:-/out}
DURATION=${ORACLE_CI_DURATION:-60}

pacman -Syu --noconfirm --needed \
    pipewire wireplumber pipewire-pulse libpulse dbus util-linux \
    python uv git libusb systemd-libs \
    mesa libglvnd libxkbcommon fontconfig freetype2 >/dev/null || exit 2

# The bench runs as an ordinary user with its own /run/user (oracle/run.sh).
useradd -m -u 1000 bench 2>/dev/null || true
install -d -o bench -g bench -m 700 /run/user/1000
# A copy the bench user owns: the checkout is mounted read-only and the
# bench writes .venv and caches next to it.
cp -a "$REPO" /home/bench/asm && chown -R bench:bench /home/bench/asm
install -d -m 777 "$OUT"

runuser -u bench -- sh -c '
    cd ~/asm &&
    uv venv -q --python 3.12 .venv &&
    uv pip install -q --python .venv/bin/python -e ".[dev]"
' || exit 2

worst=0
for pass in idle idle-gui; do
    case $pass in idle) gui= ;; idle-gui) gui=--gui ;; esac
    runuser -u bench -- sh -c "cd ~/asm && oracle/run.sh --duration $DURATION \
        --scenario idle $gui --json $OUT/$pass.json" > "$OUT/$pass.log" 2>&1
    rc=$?
    echo "== $pass: exit $rc"
    sed -n '/untracked violation/,$p' "$OUT/$pass.log" | head -60
    [ "$rc" -eq 2 ] && tail -30 "$OUT/$pass.log"
    [ "$rc" -gt "$worst" ] && worst=$rc
done
exit "$worst"
