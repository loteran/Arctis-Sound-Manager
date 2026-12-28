#!/usr/bin/env bash
# The Rust preview (V.R.*) instead of the Python version, for the installers
# next to this file: sourced when they are given --rust.
(return 0 2>/dev/null) || { echo "_rust.sh is a library; source it, do not execute it." >&2; exit 1; }

_RUST_API="https://api.github.com/repos/loteran/Arctis-Sound-Manager/releases?per_page=50"

# rust_find_package <file name pattern>: sets RUST_TAG and RUST_PACKAGE, the
# URL of the newest preview's package. $ASM_RUST_PACKAGE, a file in the home
# directory (which the container shares), is used instead when set.
rust_find_package() {
    RUST_TAG="" RUST_PACKAGE="${ASM_RUST_PACKAGE:-}"
    if [[ -n $RUST_PACKAGE ]]; then
        [[ -f $RUST_PACKAGE ]] || { log_error "No such file: $RUST_PACKAGE"; return 1; }
        RUST_PACKAGE="$(realpath "$RUST_PACKAGE")"
        return 0
    fi
    # Newest first, and only previews: the others are the Python version's.
    RUST_PACKAGE=$(curl -fsSL "$_RUST_API" | grep -oE 'https://[^"]*/releases/download/V\.R\.[^"]*' \
        | grep -E "/$1\$" | head -n 1) || true
    if [[ -z $RUST_PACKAGE ]]; then
        log_error "No Rust preview has a package for this system yet."
        return 1
    fi
    RUST_TAG=$(basename "$(dirname "$RUST_PACKAGE")")
    log_info "Rust preview: $RUST_TAG"
}
