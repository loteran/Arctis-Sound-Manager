# Copyright (C) 2026 loteran
# SPDX-License-Identifier: GPL-3.0-or-later
"""Check every Mach-O file in an app against the macOS and CPU it targets.

Usage: check-bundle.py APP MIN_MACOS ARCH

A wheel's tag can promise an older macOS than its binaries were built for
(PySide6 6.12's say 14 and need 26), and the app then fails to start on
those Macs with no word as to why. Each binary's own minimum (its
LC_BUILD_VERSION or LC_VERSION_MIN_MACOSX) is read here instead, with the
architectures it holds. Standard library only: it reads the headers itself.
"""
import os
import struct
import sys

_CPU = {'arm64': 0x0100000C, 'x86_64': 0x01000007}
_LC_BUILD_VERSION, _LC_VERSION_MIN_MACOSX = 0x32, 0x24


def _version(encoded: int) -> tuple[int, int]:
    return encoded >> 16, (encoded >> 8) & 0xFF


def _thin(handle, offset: int):
    """(cputype, minimum macOS) of the Mach-O at offset, or None."""
    handle.seek(offset)
    head = handle.read(32)
    if len(head) < 28:
        return None
    magic, cputype, _, _, ncmds, sizeofcmds = struct.unpack_from('<IiIIII', head)
    if magic not in (0xFEEDFACF, 0xFEEDFACE):
        return None
    handle.seek(offset + (32 if magic == 0xFEEDFACF else 28))
    cmds = handle.read(sizeofcmds)
    pos, minos = 0, None
    for _ in range(ncmds):
        cmd, size = struct.unpack_from('<II', cmds, pos)
        if cmd == _LC_BUILD_VERSION:
            minos = _version(struct.unpack_from('<I', cmds, pos + 12)[0])
        elif cmd == _LC_VERSION_MIN_MACOSX:
            minos = _version(struct.unpack_from('<I', cmds, pos + 8)[0])
        pos += size
    return cputype, minos


def slices(path: str):
    with open(path, 'rb') as handle:
        head = handle.read(8)
        if len(head) < 8:
            return []
        magic, count = struct.unpack('>II', head)
        if magic in (0xCAFEBABE, 0xCAFEBABF) and count < 32:
            wide = magic == 0xCAFEBABF
            entry = 32 if wide else 20
            table = handle.read(entry * count)
            offsets = [struct.unpack_from('>iiQ' if wide else '>iiI', table, i * entry)[2]
                       for i in range(count)]
            return [s for s in (_thin(handle, o) for o in offsets) if s]
        found = _thin(handle, 0)
        return [found] if found else []


def main() -> int:
    app, minimum, arch = sys.argv[1], sys.argv[2], sys.argv[3]
    wanted = tuple(int(x) for x in (minimum.split('.') + ['0'])[:2])
    cpu = _CPU[arch]
    problems, checked = [], 0
    for folder, _dirs, files in os.walk(app):
        for name in files:
            path = os.path.join(folder, name)
            if os.path.islink(path):
                continue
            found = slices(path)
            if not found:
                continue
            checked += 1
            rel = os.path.relpath(path, app)
            mine = [m for c, m in found if c == cpu]
            if not mine:
                problems.append(f'{rel}: no {arch} code')
            elif mine[0] and mine[0] > wanted:
                problems.append(f'{rel}: needs macOS {mine[0][0]}.{mine[0][1]}')
    for line in sorted(problems):
        print(line, file=sys.stderr)
    print(f'{checked} binaries checked for macOS {minimum}+ on {arch}: '
          f'{len(problems)} problem(s)')
    return 1 if problems else 0


if __name__ == '__main__':
    sys.exit(main())
