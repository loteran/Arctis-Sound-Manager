#!/bin/sh
# Preflight helpers for oracle/run.sh (sourced; POSIX sh). They only read.
#
# Overridable for tests: ORACLE_PROC_SYS (default /proc/sys), ORACLE_OS_RELEASE
# (default /etc/os-release), ORACLE_PATH_DIRS (default: $PATH, to look tools up).

_ps() { printf '%s' "${ORACLE_PROC_SYS:-/proc/sys}"; }

_knob() {   # _knob kernel/foo -> value, or empty when the knob does not exist
    f="$(_ps)/$1"
    [ -r "$f" ] && tr -d '[:space:]' < "$f" || true
}

# Print the fix for the knob that blocks unprivileged user namespaces, and only
# that one. Returns 0 when a known knob explains it, 1 when none does.
oracle_userns_diagnose() {
    if [ "$(_knob kernel/apparmor_restrict_unprivileged_userns)" = 1 ]; then
        cat <<'MSG'
oracle: unprivileged user namespaces are blocked by AppArmor (Ubuntu 23.10+/24.04):
    kernel.apparmor_restrict_unprivileged_userns = 1
  Fix, until the next reboot:
    sudo sysctl -w kernel.apparmor_restrict_unprivileged_userns=0
  Fix, permanent:
    echo 'kernel.apparmor_restrict_unprivileged_userns = 0' | sudo tee /etc/sysctl.d/60-oracle-userns.conf
  Security note: this lets any unprivileged program create user namespaces, which
  widens the kernel attack surface; undo it with =1 when you are done.
MSG
        return 0
    fi
    if [ "$(_knob kernel/unprivileged_userns_clone)" = 0 ]; then
        cat <<'MSG'
oracle: unprivileged user namespaces are disabled (Debian / older kernels):
    kernel.unprivileged_userns_clone = 0
  Fix, until the next reboot:
    sudo sysctl -w kernel.unprivileged_userns_clone=1
  Fix, permanent:
    echo 'kernel.unprivileged_userns_clone = 1' | sudo tee /etc/sysctl.d/60-oracle-userns.conf
  Security note: unprivileged user namespaces widen the kernel attack surface;
  set it back to 0 when you are done.
MSG
        return 0
    fi
    if [ "$(_knob user/max_user_namespaces)" = 0 ]; then
        cat <<'MSG'
oracle: user namespaces are disabled: user.max_user_namespaces = 0
  Fix, until the next reboot:
    sudo sysctl -w user.max_user_namespaces=15000
  Fix, permanent:
    echo 'user.max_user_namespaces = 15000' | sudo tee /etc/sysctl.d/60-oracle-userns.conf
  Security note: user namespaces widen the kernel attack surface.
MSG
        return 0
    fi
    return 1
}

# Does `unshare -r` work? Prints the diagnosis and returns 1 when it does not.
oracle_check_userns() {
    command -v unshare >/dev/null 2>&1 || return 0   # reported with the missing tools
    if unshare -r true >/dev/null 2>&1; then return 0; fi
    echo "oracle: cannot create a user namespace (unshare -r true failed)." >&2
    if ! oracle_userns_diagnose >&2; then
        cat >&2 <<'MSG'
oracle: none of the usual switches explains it (kernel.apparmor_restrict_unprivileged_userns,
  kernel.unprivileged_userns_clone, user.max_user_namespaces are all permissive). Likely
  causes: running inside a container or sandbox that forbids nested namespaces
  (Docker/Podman without --privileged, a seccomp profile), SELinux policy, or a
  hardened kernel. Run `unshare -r true` yourself to see the exact error.
MSG
    fi
    return 1
}

# Prints the missing required tools, one per line. $1.. = tools to skip.
oracle_missing_tools() {
    for t in unshare mount pipewire wireplumber pipewire-pulse pw-dump pw-cli pw-link \
             pactl pacat parec dbus-run-session; do
        skip=0
        for s in "$@"; do [ "$s" = "$t" ] && skip=1; done
        [ "$skip" = 1 ] && continue
        command -v "$t" >/dev/null 2>&1 || echo "$t"
    done
}

# Where a missing tool usually comes from, per distro family (one line).
oracle_install_hint() {
    f="${ORACLE_OS_RELEASE:-/etc/os-release}"
    id=$(sed -n 's/^ID=//p' "$f" 2>/dev/null | tr -d '"')
    like=$(sed -n 's/^ID_LIKE=//p' "$f" 2>/dev/null | tr -d '"')
    case " $id $like " in
        *" arch "*|*" cachyos "*)  echo "pacman -S pipewire wireplumber pipewire-pulse libpulse dbus util-linux" ;;
        *" debian "*|*" ubuntu "*) echo "apt install pipewire wireplumber pipewire-pulse pulseaudio-utils dbus-daemon util-linux (pw-dump comes with pipewire-bin)" ;;
        *" fedora "*|*" rhel "*)   echo "dnf install pipewire wireplumber pipewire-pulseaudio pulseaudio-utils dbus-daemon util-linux" ;;
        *" suse "*|*" opensuse "*) echo "zypper install pipewire wireplumber pipewire-pulseaudio pulseaudio-utils dbus-1 util-linux" ;;
        *) echo "install PipeWire, WirePlumber, pipewire-pulse, the PulseAudio client tools (pactl/pacat/parec), dbus and util-linux" ;;
    esac
}
