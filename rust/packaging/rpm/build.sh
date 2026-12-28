#!/bin/bash
# Builds the rpm next to this script. Run it on the oldest Fedora to support;
# the packages it needs: dnf builddep, or the BuildRequires of the spec.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
repo="$(cd "$here/../../.." && pwd)"
version="$(sed -n 's/^version = "\(.*\)\.0"$/\1/p' "$repo/rust/Cargo.toml" | head -1)"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
rpmbuild -bb --define "_topdir $work" --define "asm_version $version" --define "asm_repo $repo" \
    --define "asm_target ${CARGO_TARGET_DIR:-$repo/rust/target}" "$@" "$here/arctis-sound-manager-rs.spec"
cp "$work"/RPMS/x86_64/*.rpm "$here/"
