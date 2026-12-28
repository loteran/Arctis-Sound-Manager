#!/usr/bin/env bash
# Arctis Sound Manager — Distrobox installer for Fedora Silverblue / Kinoite
# Self-contained: no external dependencies, safe to run via curl | bash
#
# Usage:
#   bash <(curl -fsSL https://raw.githubusercontent.com/loteran/Arctis-Sound-Manager/main/scripts/distrobox/silverblue.sh)
#   bash silverblue.sh [--reinstall] [--no-services] [-h]
set -euo pipefail

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
_CONTAINER="arctis-sound-manager"
_LOG="${XDG_CACHE_HOME:-$HOME/.cache}/asm-distrobox-install.log"
mkdir -p "$(dirname "$_LOG")"
_SYSTEMD_USER_DIR="$HOME/.config/systemd/user"
_UDEV_RULES="/etc/udev/rules.d/91-steelseries-arctis.rules"
_UDEV_UACCESS_RULES="/etc/udev/rules.d/70-steelseries-arctis-uaccess.rules"
_HIDRAW_SYMLINK_RULES="/etc/udev/rules.d/90-asm-hidraw-symlink.rules"
_HIDRAW_RUN_DIR="/run/asm-hidraw"
_HIDRAW_TMPFILES_CONF="/etc/tmpfiles.d/asm-hidraw.conf"
_COPR_RESULTS="https://download.copr.fedorainfracloud.org/results/loteran/arctis-sound-manager"
# Oldest Fedora release the COPR still builds for. Below it the container
# could not install ASM at all (issue #476: the image was pinned to 41).
_FEDORA_FLOOR=42
_IMAGE=""   # resolved by pick_image() — the host's own Fedora release

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
_log()      { local l="$1"; shift; echo "$(date '+%Y-%m-%d %H:%M:%S') [$l] $*" | tee -a "$_LOG"; }
log_info()  { _log "INFO " "$@"; }
log_warn()  { _log "WARN " "$@" >&2; }
log_error() { _log "ERROR" "$@" >&2; }
log_step()  { echo ""; _log "====>" "$@"; }
log_ok()    { _log " OK  " "$@"; }

# ---------------------------------------------------------------------------
# Usage
# ---------------------------------------------------------------------------
usage() {
    cat <<'EOF'
Arctis Sound Manager — Distrobox installer for Fedora Silverblue / Kinoite

Usage:
  bash silverblue.sh [options]

Options:
  --reinstall    Remove and recreate the container, then reinstall
  --rust         Install the Rust preview (V.R.*); without it, the usual version
  --no-services  Skip enabling systemd services after install
  -h, --help     Show this help message

Note: uses a Fedora container matching the host release + ASM COPR. The rnnoise plugin (ClearCast) is installed
automatically via lkiesow/noise-suppression-for-voice COPR during ASM setup.

Log: ~/.cache/asm-distrobox-install.log
EOF
}

# ---------------------------------------------------------------------------
# Arg parsing
# ---------------------------------------------------------------------------
DO_REINSTALL=0
SKIP_SERVICES=0
USE_RUST=0

while [[ $# -gt 0 ]]; do
    case "$1" in
        --reinstall)   DO_REINSTALL=1 ;;
        --no-services) SKIP_SERVICES=1 ;;
        # Its package is built on Fedora 43.
        --rust)        USE_RUST=1; _FEDORA_FLOOR=43 ;;
        -h|--help)     usage; exit 0 ;;
        *) log_error "Unknown argument: $1"; usage; exit 1 ;;
    esac
    shift
done

trap 'log_error "Script FAILED at line $LINENO — see $_LOG for details"' ERR

# ---------------------------------------------------------------------------
# Prerequisites check
# ---------------------------------------------------------------------------
check_prereqs() {
    mkdir -p "$(dirname "$_LOG")"
    log_step "Checking host prerequisites..."
    local missing=()
    command -v distrobox &>/dev/null || missing+=("distrobox")
    command -v podman &>/dev/null || command -v docker &>/dev/null || missing+=("podman (or docker)")
    command -v systemctl &>/dev/null || missing+=("systemctl")
    if [[ ${#missing[@]} -gt 0 ]]; then
        log_error "Missing required host tools: ${missing[*]}"
        log_error "On Silverblue: sudo rpm-ostree install distrobox podman && systemctl reboot"
        return 1
    fi
    systemctl --user status &>/dev/null || log_warn "systemd --user not running — continuing anyway"
    log_ok "Host prerequisites satisfied"
}

# ---------------------------------------------------------------------------
# Container image: same Fedora release as the host (issue #476)
# ---------------------------------------------------------------------------
# A host-matched container keeps its PipeWire client libraries in step with
# the host daemon and never drifts onto an end-of-life release. The release
# must also be one the COPR builds for, otherwise `dnf copr enable` fails:
# walk down from the host release to the first one that has a repo. Offline
# (no answer at all), trust the host release.
_copr_has_release() {
    local code
    code=$(curl -sL -o /dev/null -w '%{http_code}' --max-time 10 \
        "$_COPR_RESULTS/fedora-$1-$(uname -m)/repodata/repomd.xml" 2>/dev/null) || code=000
    case "$code" in
        200) return 0 ;;
        000) return 2 ;;   # no network / no curl: cannot tell
        *)   return 1 ;;
    esac
}

pick_image() {
    local host_label host_ver ver rc
    host_label=$( . /etc/os-release 2>/dev/null; echo "${VERSION_ID:-unknown}" )
    host_ver=$host_label
    if ! [[ "$host_ver" =~ ^[0-9]+$ ]] || (( host_ver < _FEDORA_FLOOR )); then
        log_warn "Host Fedora release '$host_label' has no ASM build — using the newest COPR release"
        host_ver=$(( _FEDORA_FLOOR + 10 ))
    fi
    for (( ver = host_ver; ver >= _FEDORA_FLOOR; ver-- )); do
        _copr_has_release "$ver" && rc=0 || rc=$?
        if [[ $rc -eq 0 ]]; then
            break
        elif [[ $rc -eq 2 ]]; then
            log_warn "Could not reach the ASM COPR — assuming Fedora $ver is available"
            break
        fi
    done
    if (( ver < _FEDORA_FLOOR )); then
        log_error "The ASM COPR has no build for Fedora $_FEDORA_FLOOR..$host_ver ($(uname -m))"
        return 1
    fi
    _IMAGE="registry.fedoraproject.org/fedora-toolbox:$ver"
    log_info "Container image: $_IMAGE (host: Fedora $host_label)"
}

# ---------------------------------------------------------------------------
# Container helpers
# ---------------------------------------------------------------------------
container_exists() {
    distrobox list 2>/dev/null | grep -qw "$_CONTAINER"
}

create_container() {
    pick_image
    log_step "Creating container '$_CONTAINER' (image: $_IMAGE)..."
    local cmd=(distrobox create --name "$_CONTAINER" --image "$_IMAGE" --home "$HOME" --pull --yes)

    ensure_hidraw_dir

    # No :z/:Z SELinux relabel option on these --volume mounts, deliberately.
    # `distrobox create` itself unconditionally passes `--security-opt
    # label=disable --security-opt apparmor=unconfined` to podman/docker for
    # every container it creates (verified against distrobox's own source,
    # both the current Go rewrite and the legacy shell script, unchanged back
    # to at least v1.7.2.1: pkg/containermanager/providers/podman.go and
    # docker.go). A Distrobox container is therefore never SELinux-confined
    # to begin with, so :z/:Z on a bind mount here would be a no-op at best.
    # It would also be actively risky: :Z ("private") on /dev/bus/usb would
    # recursively relabel real host device nodes that other host processes
    # and other containers also read, and :z/:Z on the PipeWire sockets below
    # would touch a live resource the host's own pipewire/wireplumber and
    # other apps use concurrently. If a host policy or a distrobox fork ever
    # stops disabling SELinux confinement, the fix for arbitrary device
    # passthrough is `sudo setsebool -P container_use_devices on` (chcon must
    # not be used on device nodes, and Z on a shared socket the host also
    # uses can break the host) — not a blind :z/:Z here. verify_mount_access
    # below is the diagnostic that actually catches this failure class
    # instead of letting install/health-check report success either way.
    cmd+=("--volume" "$_HIDRAW_RUN_DIR:$_HIDRAW_RUN_DIR:rslave")
    [[ -d /dev/bus/usb ]] && cmd+=("--volume" "/dev/bus/usb:/dev/bus/usb:rslave")

    local rt="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
    [[ -S "$rt/pipewire-0" ]]         && cmd+=("--volume" "$rt/pipewire-0:$rt/pipewire-0")
    [[ -S "$rt/pipewire-0-manager" ]] && cmd+=("--volume" "$rt/pipewire-0-manager:$rt/pipewire-0-manager")
    [[ -d "$rt/pulse" ]]              && cmd+=("--volume" "$rt/pulse:$rt/pulse")

    log_info "Running: ${cmd[*]}"
    "${cmd[@]}"
    log_ok "Container '$_CONTAINER' created"
}

verify_container_health() {
    log_step "Verifying container health..."
    local timeout=30 elapsed=0
    until distrobox enter "$_CONTAINER" -- true 2>/dev/null; do
        sleep 1; elapsed=$((elapsed + 1))
        if [[ $elapsed -ge $timeout ]]; then
            log_error "Container not responding after ${timeout}s."
            log_error "Inspect: distrobox enter $_CONTAINER -- bash"
            return 1
        fi
    done
    log_ok "Container healthy (${elapsed}s)"
}

# ---------------------------------------------------------------------------
# Verify the bind-mounted paths are actually usable from inside the container
# ---------------------------------------------------------------------------
# verify_container_health only proves the container *responds*; it says
# nothing about whether the paths bind-mounted in create_container() are
# readable once inside. If a host denies access to one of them (an SELinux
# policy that overrides distrobox's label=disable, or anything else), install
# and the health check above both report success while asm-daemon silently
# sees no hidraw device, no USB bus, or no PipeWire socket — "appears
# installed and does nothing", with nothing above to catch it. This does.
verify_mount_access() {
    log_step "Verifying bind-mounted paths are usable inside the container..."
    local rt problems
    rt="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
    problems="$(distrobox enter "$_CONTAINER" -- bash -lc '
        fail=0
        [[ -r "'"$_HIDRAW_RUN_DIR"'" ]] || { echo "  - '"$_HIDRAW_RUN_DIR"' is not readable in the container"; fail=1; }
        if [[ -d /dev/bus/usb ]]; then
            [[ -r /dev/bus/usb ]] || { echo "  - /dev/bus/usb is not readable in the container"; fail=1; }
        fi
        if [[ -S "'"$rt"'/pipewire-0" ]]; then
            [[ -r "'"$rt"'/pipewire-0" ]] || { echo "  - '"$rt"'/pipewire-0 is not readable in the container"; fail=1; }
        fi
        exit "$fail"
    ' 2>&1)"
    if [[ -n "$problems" ]]; then
        log_warn "Bind-mounted paths exist on the host but are not usable inside the container:"
        echo "$problems" | tee -a "$_LOG" >&2
        local enforce="n/a"
        command -v getenforce &>/dev/null && enforce="$(getenforce 2>/dev/null || echo unknown)"
        log_warn "Host SELinux mode: $enforce"
        log_warn "asm-daemon will look installed and running while doing nothing."
        log_warn "To confirm whether this is SELinux and not something else, run on the host:"
        log_warn "  getenforce"
        log_warn "  sudo ausearch -m avc -ts recent | grep -i asm"
        log_warn "and attach that output to a bug report."
    else
        log_ok "Bind-mounted paths are usable inside the container"
    fi
}

# ---------------------------------------------------------------------------
# Persistent /run/asm-hidraw provisioning
# ---------------------------------------------------------------------------
# /run is a tmpfs wiped at every boot. Without this, the container bind-mount
# fails on the next boot with: crun: cannot stat /run/asm-hidraw
# systemd-tmpfiles runs at sysinit.target, well before distrobox starts.
install_hidraw_tmpfiles() {
    log_step "Installing systemd-tmpfiles rule for $_HIDRAW_RUN_DIR..."
    sudo tee "$_HIDRAW_TMPFILES_CONF" >/dev/null <<'TMPF'
# Arctis Sound Manager — recreate /run/asm-hidraw at every boot so the
# Distrobox container bind-mount source exists before crun starts the container.
d /run/asm-hidraw 0755 root root - -
TMPF
    sudo systemd-tmpfiles --create "$_HIDRAW_TMPFILES_CONF" \
        || sudo mkdir -p "$_HIDRAW_RUN_DIR"
    log_ok "tmpfiles rule: $_HIDRAW_TMPFILES_CONF"
}

ensure_hidraw_dir() {
    [[ -d "$_HIDRAW_RUN_DIR" ]] && return 0
    sudo mkdir -p "$_HIDRAW_RUN_DIR"
    sudo chmod 0755 "$_HIDRAW_RUN_DIR"
}

# ---------------------------------------------------------------------------
# Install ASM inside container via Fedora COPR
# ---------------------------------------------------------------------------
# _rust.sh, next to this script or, when it came through a pipe, downloaded.
rust_library() {
    local lib
    lib="$(dirname "${BASH_SOURCE[0]:-}")/_rust.sh"
    if [[ ! -f $lib ]]; then
        lib="$(mktemp)"
        curl -fsSL -o "$lib" \
            https://raw.githubusercontent.com/loteran/Arctis-Sound-Manager/rust/scripts/distrobox/_rust.sh || return 1
    fi
    echo "$lib"
}

install_asm() {
    # Found before the container is touched: it may not be there.
    local RUST_TAG="" RUST_PACKAGE=""
    if [[ $USE_RUST -eq 1 ]]; then
        # shellcheck source=scripts/distrobox/_rust.sh
        source "$(rust_library)" || return 1
        rust_find_package 'arctis-sound-manager-rs-.*\.x86_64\.rpm' || return 1
    fi
    log_step "Installing ASM inside container (Fedora / COPR)..."
    distrobox enter "$_CONTAINER" -- bash -lc '
        set -euo pipefail
        echo "[fedora-install] Updating system..."
        sudo dnf upgrade -y
        if [ -n "$1" ]; then
            echo "[fedora-install] Installing the Rust preview..."
            sudo dnf install -y --allowerasing "$1"
            exit 0
        fi
        echo "[fedora-install] Installing USB libraries..."
        sudo dnf install -y libusbx hidapi
        echo "[fedora-install] Enabling COPR: loteran/arctis-sound-manager..."
        sudo dnf copr enable -y loteran/arctis-sound-manager
        echo "[fedora-install] Installing arctis-sound-manager..."
        # --allowerasing: takes the place of the Rust preview.
        sudo dnf install -y --allowerasing arctis-sound-manager
        echo "[fedora-install] Done."
    ' _ "$RUST_PACKAGE"
}

# ---------------------------------------------------------------------------
# Export binaries to host
# ---------------------------------------------------------------------------
export_binaries() {
    log_step "Exporting ASM binaries to host..."
    for bin in asm-daemon asm-gui asm-cli asm-setup asm-router; do
        distrobox enter "$_CONTAINER" -- distrobox-export \
            --bin "/usr/bin/$bin" --export-path "$HOME/.local/bin" 2>>"$_LOG" \
            || log_warn "Could not export $bin"
    done
    distrobox enter "$_CONTAINER" -- distrobox-export --app /usr/share/applications/ArctisManager.desktop 2>>"$_LOG" \
        || log_warn "Could not export desktop entry"
    log_ok "Binaries at $HOME/.local/bin/"
}

# ---------------------------------------------------------------------------
# Write systemd units on host
# ---------------------------------------------------------------------------
write_systemd_units() {
    log_step "Writing host systemd user units..."
    mkdir -p "$_SYSTEMD_USER_DIR"

    # Starts the container once, before the units below. After a reboot it is
    # stopped, and several distrobox-enter calls starting it at the same time
    # break each other (89luca89/distrobox#2271, #467). KillMode=process:
    # stopping this unit must not take the container down with it.
    cat > "$_SYSTEMD_USER_DIR/asm-container.service" <<EOF
[Unit]
Description=Arctis Sound Manager — container start

[Service]
Type=oneshot
RemainAfterExit=yes
KillMode=process
TimeoutStartSec=90
ExecStart=/usr/bin/distrobox enter ${_CONTAINER} -- true
EOF

    cat > "$_SYSTEMD_USER_DIR/arctis-manager.service" <<EOF
[Unit]
Description=Arctis Sound Manager (Distrobox)
Wants=asm-container.service
After=asm-container.service
After=pipewire.service pipewire-pulse.service
Wants=pipewire.service
ConditionPathIsDirectory=/run/asm-hidraw
StartLimitInterval=1min
StartLimitBurst=5

[Service]
Type=simple
ExecStart=/usr/bin/distrobox enter ${_CONTAINER} -- /usr/bin/asm-daemon
Restart=on-failure
RestartSec=5

[Install]
WantedBy=graphical-session.target
EOF

    cat > "$_SYSTEMD_USER_DIR/app-ArctisManager.service" <<EOF
[Unit]
Description=Arctis Sound Manager — System Tray (Distrobox)
Wants=asm-container.service
After=asm-container.service
After=graphical-session.target arctis-manager.service
Wants=arctis-manager.service

[Service]
Type=simple
ExecStart=/usr/bin/distrobox enter ${_CONTAINER} -- /usr/bin/asm-gui --systray
Restart=on-failure
RestartSec=5

[Install]
WantedBy=graphical-session.target
EOF

    cat > "$_SYSTEMD_USER_DIR/arctis-video-router.service" <<EOF
[Unit]
Description=Arctis Sound Manager — Media Router (Distrobox)
Wants=asm-container.service
After=asm-container.service
After=pipewire.service arctis-manager.service
Requires=pipewire.service

[Service]
Type=simple
ExecStart=/usr/bin/distrobox enter ${_CONTAINER} -- /usr/bin/asm-router
Restart=always
RestartSec=3

[Install]
WantedBy=default.target
EOF
    log_ok "systemd units written"
}

# ---------------------------------------------------------------------------
# Install udev rules on host
# ---------------------------------------------------------------------------
install_udev_rules() {
    log_step "Installing udev rules on host..."

    sudo tee "$_HIDRAW_SYMLINK_RULES" >/dev/null <<'RULES'
# Arctis Sound Manager — hot-plug hidraw symlink rule
ACTION!="add|change|remove", GOTO="asm_hidraw_end"
SUBSYSTEM!="hidraw",          GOTO="asm_hidraw_end"
ACTION=="add|change", ATTRS{idVendor}=="1038", \
    RUN+="/bin/sh -c 'mkdir -p /run/asm-hidraw && ln -sf /dev/$kernel /run/asm-hidraw/$kernel'"
ACTION=="remove", SUBSYSTEM=="hidraw", \
    RUN+="/bin/sh -c 'rm -f /run/asm-hidraw/$kernel'"
LABEL="asm_hidraw_end"
RULES
    log_ok "Hot-plug hidraw rule: $_HIDRAW_SYMLINK_RULES"

    local rules_tmp
    rules_tmp="$(mktemp /tmp/91-steelseries-arctis.rules.XXXXXX)"
    distrobox enter "$_CONTAINER" -- bash -lc "asm-cli udev dump-rules" > "$rules_tmp"
    if [[ -s "$rules_tmp" ]]; then
        sudo install -m644 "$rules_tmp" "$_UDEV_RULES"
        log_ok "Device rules: $_UDEV_RULES"
    else
        log_warn "asm-cli udev dump-rules empty — skipping device rules"
    fi
    rm -f "$rules_tmp"

    # uaccess ACL companion (#297): must sort before 73-seat-late.rules
    local uaccess_tmp
    uaccess_tmp="$(mktemp /tmp/70-steelseries-arctis-uaccess.rules.XXXXXX)"
    # || true: an ASM older than 1.4.32 in the container rejects --uaccess,
    # which must not abort the whole install under set -e.
    distrobox enter "$_CONTAINER" -- bash -lc "asm-cli udev dump-rules --uaccess" > "$uaccess_tmp" || true
    if [[ -s "$uaccess_tmp" ]]; then
        sudo install -m644 "$uaccess_tmp" "$_UDEV_UACCESS_RULES"
        log_ok "uaccess rules: $_UDEV_UACCESS_RULES"
    else
        log_warn "asm-cli udev dump-rules --uaccess empty — skipping uaccess rules"
    fi
    rm -f "$uaccess_tmp"

    sudo udevadm control --reload-rules
    sudo udevadm trigger --subsystem-match=usb --attr-match=idVendor=1038 || true
    # The hidraw transport opens these nodes: re-apply their mode too.
    sudo udevadm trigger --subsystem-match=hidraw || true
    log_ok "udev rules reloaded"
}

# ---------------------------------------------------------------------------
# Verify PipeWire access from container
# ---------------------------------------------------------------------------
verify_pipewire() {
    log_step "Verifying PipeWire access from container..."
    distrobox enter "$_CONTAINER" -- bash -lc 'pactl info &>/dev/null' \
        && log_ok "PipeWire accessible from container" \
        || log_warn "pactl info failed — may work after reboot"
}

# ---------------------------------------------------------------------------
# Enable services
# ---------------------------------------------------------------------------
enable_services() {
    log_step "Enabling ASM systemd user services..."
    systemctl --user daemon-reload
    for svc in arctis-manager.service arctis-video-router.service app-ArctisManager.service; do
        systemctl --user enable --now "$svc" 2>>"$_LOG" \
            && log_ok "Enabled: $svc" \
            || log_warn "Could not enable $svc (may need a desktop session restart)"
    done
}

# ---------------------------------------------------------------------------
# Reload PipeWire on host
# ---------------------------------------------------------------------------
reload_pipewire() {
    log_step "Reloading PipeWire on host..."
    if systemctl --user is-active pipewire.service &>/dev/null; then
        systemctl --user restart pipewire pipewire-pulse wireplumber 2>/dev/null \
            && log_ok "PipeWire restarted" \
            || log_warn "PipeWire restart partially failed — check manually"
    else
        log_warn "pipewire.service not active — skipping"
    fi
}

# ---------------------------------------------------------------------------
# Summary
# ---------------------------------------------------------------------------
print_summary() {
    echo ""
    echo "============================================================"
    echo "  Arctis Sound Manager — Distrobox install complete (Silverblue)"
    echo "============================================================"
    echo "Container : $_CONTAINER"
    echo "Log file  : $_LOG"
    echo ""
    echo "Services:"
    for svc in arctis-manager arctis-video-router app-ArctisManager; do
        printf "  %-35s %s\n" "${svc}.service" \
            "$(systemctl --user is-active "${svc}.service" 2>/dev/null || echo inactive)"
    done
    echo ""
    echo "How to test:"
    echo "  journalctl --user -u arctis-manager.service -f"
    echo "  distrobox enter $_CONTAINER -- asm-gui"
    echo "============================================================"
}

# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
log_info "=== ASM Distrobox install (Silverblue) started ($(date)) ==="

if ! grep -qiE 'silverblue|kinoite' /etc/os-release 2>/dev/null; then
    log_warn "Host does not appear to be Silverblue/Kinoite — continuing anyway (Ctrl-C to abort)"
    sleep 5
fi

check_prereqs
install_hidraw_tmpfiles

if [[ $DO_REINSTALL -eq 1 ]] && container_exists; then
    log_step "Reinstall: removing existing container..."
    distrobox rm --force "$_CONTAINER"
    log_ok "Container removed"
fi

if container_exists; then
    log_step "Container already exists — upgrading ASM (skipping create)..."
else
    create_container
fi

verify_container_health || exit 1
verify_mount_access
install_asm
export_binaries
write_systemd_units
install_udev_rules
verify_pipewire

[[ $SKIP_SERVICES -eq 0 ]] && enable_services || log_info "Skipping service activation (--no-services)"
[[ "${ASM_RESTART_PIPEWIRE:-1}" == "1" ]] && reload_pipewire

print_summary
log_info "=== ASM Distrobox install (Silverblue) finished ==="
