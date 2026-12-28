#!/usr/bin/env bash
# Arctis Sound Manager — Distrobox uninstaller
# Usage: bash scripts/distrobox/uninstall.sh [--keep-container] [--remove-udev] [-h]
set -euo pipefail

DISTROBOX_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/distrobox/_common.sh
source "$DISTROBOX_DIR/_common.sh"

trap 'log_error "Script FAILED at line $LINENO — see $ASM_LOG_FILE for details"' ERR

usage() {
    cat <<'EOF'
Arctis Sound Manager — Distrobox uninstaller

Usage:
  bash scripts/distrobox/uninstall.sh [options]

Options:
  --keep-container  Disable services and remove exports but leave the container
  --remove-udev     Also remove udev rules from /etc/udev/rules.d/
  -h, --help        Show this help message
EOF
}

KEEP_CONTAINER=0
REMOVE_UDEV=0

while [[ $# -gt 0 ]]; do
    case "$1" in
        --keep-container) KEEP_CONTAINER=1 ;;
        --remove-udev)    REMOVE_UDEV=1 ;;
        -h|--help)        usage; exit 0 ;;
        *)
            log_error "Unknown argument: $1"
            usage
            exit 1
            ;;
    esac
    shift
done

do_uninstall() {
    log_step "Uninstalling ASM Distrobox setup..."

    local services=(app-ArctisManager.service arctis-video-router.service arctis-manager.service asm-container.service)
    for svc in "${services[@]}"; do
        if systemctl --user is-enabled "$svc" &>/dev/null; then
            log_info "Disabling $svc..."
            systemctl --user disable --now "$svc" 2>>"$ASM_LOG_FILE" || true
        fi
        local unit_file="$ASM_SYSTEMD_USER_DIR/$svc"
        if [[ -f "$unit_file" ]]; then
            rm -f "$unit_file"
            log_info "Removed unit file: $unit_file"
        fi
    done
    systemctl --user daemon-reload

    # The services above are off now. Drop the first-run flag so the next
    # install (a layered RPM, a native package...) runs asm-setup again on
    # login and turns them back on (issue #476). Settings stay untouched.
    rm -f "$HOME/.config/arctis_manager/.setup_done"

    log_info "Removing exported binaries..."
    if asm_container_exists; then
        local binaries=(asm-daemon asm-gui asm-cli asm-setup asm-router)
        for bin in "${binaries[@]}"; do
            distrobox enter "$ASM_CONTAINER_NAME" -- distrobox-export \
                --bin "/usr/bin/$bin" \
                --export-path "$HOME/.local/bin" \
                --delete \
                2>>"$ASM_LOG_FILE" || true
        done
        distrobox enter "$ASM_CONTAINER_NAME" -- distrobox-export \
            --app /usr/share/applications/ArctisManager.desktop \
            --delete \
            2>>"$ASM_LOG_FILE" || true
    fi

    for bin in asm-daemon asm-gui asm-cli asm-setup asm-router; do
        local stub="$HOME/.local/bin/$bin"
        if [[ -f "$stub" ]] && grep -q "distrobox" "$stub" 2>/dev/null; then
            rm -f "$stub"
            log_info "Removed distrobox stub: $stub"
        fi
    done

    # The Game Mode plugin drives the asm-cli removed above (steamos.sh).
    if [[ -d "$HOME/homebrew/plugins/arctis-sound-manager" ]]; then
        sudo rm -rf "$HOME/homebrew/plugins/arctis-sound-manager" \
            && log_info "Removed the Decky plugin" \
            && { sudo systemctl restart plugin_loader 2>>"$ASM_LOG_FILE" || true; }
    fi

    if [[ $KEEP_CONTAINER -eq 0 ]]; then
        if asm_container_exists; then
            log_info "Removing container '$ASM_CONTAINER_NAME'..."
            distrobox rm --force "$ASM_CONTAINER_NAME" 2>>"$ASM_LOG_FILE" || true
            log_ok "Container removed"
        else
            log_info "Container '$ASM_CONTAINER_NAME' not found — nothing to remove"
        fi
    else
        log_info "Container '$ASM_CONTAINER_NAME' kept (--keep-container)"
    fi

    if [[ $REMOVE_UDEV -eq 1 ]]; then
        local removed=0
        if [[ -f "$ASM_UDEV_RULES_PATH" ]]; then
            sudo rm -f "$ASM_UDEV_RULES_PATH"
            removed=1
            log_info "Removed: $ASM_UDEV_RULES_PATH"
        fi
        if [[ -f "$ASM_UDEV_UACCESS_RULES_PATH" ]]; then
            sudo rm -f "$ASM_UDEV_UACCESS_RULES_PATH"
            removed=1
            log_info "Removed: $ASM_UDEV_UACCESS_RULES_PATH"
        fi
        if [[ -f "$ASM_HIDRAW_SYMLINK_RULES" ]]; then
            sudo rm -f "$ASM_HIDRAW_SYMLINK_RULES"
            removed=1
            log_info "Removed: $ASM_HIDRAW_SYMLINK_RULES"
        fi
        if [[ -f "$ASM_HIDRAW_TMPFILES_CONF" ]]; then
            sudo rm -f "$ASM_HIDRAW_TMPFILES_CONF"
            log_info "Removed: $ASM_HIDRAW_TMPFILES_CONF (issue #59 boot rule)"
        fi
        if [[ $removed -eq 1 ]]; then
            sudo udevadm control --reload-rules
            log_ok "udev rules removed and reloaded"
        else
            log_info "No udev rules found to remove"
        fi
    else
        echo ""
        echo "Note: udev rules were NOT removed."
        echo "Remove manually: bash scripts/distrobox/uninstall.sh --remove-udev"
    fi

    log_ok "Uninstall complete"
}

log_info "=== ASM Distrobox uninstall started ($(date)) ==="
asm_check_host_prereqs
do_uninstall
log_info "=== ASM Distrobox uninstall finished ==="
