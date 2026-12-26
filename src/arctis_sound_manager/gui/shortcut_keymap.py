# SPDX-License-Identifier: GPL-3.0-or-later
"""Resolve symbolic and numeric Hyprland bindings with the system XKB library."""
from __future__ import annotations

import ctypes as c
from functools import lru_cache


class _Names(c.Structure):
    _fields_ = [(name, c.c_char_p) for name in ("rules", "model", "layout", "variant", "options")]


def keycode_symbols(codes, keyboards):
    """Include every configured layout, so switching groups cannot create a collision."""
    if not isinstance(keyboards, list) or not keyboards:
        raise RuntimeError("No Hyprland keyboard to check")
    layouts = set()
    for keyboard in keyboards:
        if not isinstance(keyboard, dict) or not all(
                isinstance(keyboard.get(k, ""), str) for k, _ in _Names._fields_):
            raise RuntimeError("Cannot read Hyprland keyboard layout")
        layouts.add(tuple(keyboard.get(k, "").encode() for k, _ in _Names._fields_))
    result = {code: set() for code in codes}
    for names in layouts:
        for code, symbol in _symbols(tuple(sorted(codes)), names):
            result[code].add(symbol)
    return result


@lru_cache(maxsize=1)
def _xkb():
    # libxkbcommon is already used by the compositor. Keep it optional for
    # desktops without Hyprland and avoid launching a process per key.
    try:
        lib = c.CDLL("libxkbcommon.so.0")
    except OSError as exc:
        raise RuntimeError("Cannot check keyboard bindings without libxkbcommon") from exc
    lib.xkb_context_new.argtypes = [c.c_int]
    lib.xkb_context_new.restype = c.c_void_p
    lib.xkb_context_unref.argtypes = [c.c_void_p]
    lib.xkb_context_unref.restype = None
    lib.xkb_keymap_new_from_names.argtypes = [c.c_void_p, c.POINTER(_Names), c.c_int]
    lib.xkb_keymap_new_from_names.restype = c.c_void_p
    lib.xkb_keymap_unref.argtypes = [c.c_void_p]
    lib.xkb_keymap_unref.restype = None
    lib.xkb_keymap_num_layouts_for_key.argtypes = [c.c_void_p, c.c_uint32]
    lib.xkb_keymap_num_layouts_for_key.restype = c.c_uint32
    lib.xkb_keymap_key_get_syms_by_level.argtypes = [
        c.c_void_p, c.c_uint32, c.c_uint32, c.c_uint32, c.POINTER(c.POINTER(c.c_uint32))]
    lib.xkb_keysym_from_name.argtypes = [c.c_char_p, c.c_int]
    lib.xkb_keysym_from_name.restype = c.c_uint32
    lib.xkb_keysym_get_name.argtypes = [c.c_uint32, c.c_char_p, c.c_size_t]
    return lib


@lru_cache(maxsize=1024)
def canonical_keysym(name: str) -> str:
    """Resolve XKB aliases such as L1, Page_Up, XF86_Launch7 and U0067."""
    lib = _xkb()
    symbol = lib.xkb_keysym_from_name(name.encode(), 1)  # XKB_KEYSYM_CASE_INSENSITIVE
    buf = c.create_string_buffer(128)
    if symbol and lib.xkb_keysym_get_name(symbol, buf, len(buf)) > 0:
        return buf.value.decode("ascii").lower()
    return name.lower()


@lru_cache(maxsize=16)
def _symbols(codes, names):
    lib = _xkb()
    context = lib.xkb_context_new(2)  # XKB_CONTEXT_NO_ENVIRONMENT_NAMES
    if not context:
        raise RuntimeError("Cannot create XKB context")
    keymap = None
    try:
        keymap = lib.xkb_keymap_new_from_names(context, _Names(*names), 0)
        if not keymap:
            raise RuntimeError("Cannot resolve Hyprland keyboard layout")
        result = []
        buf = c.create_string_buffer(128)
        syms = c.POINTER(c.c_uint32)()
        for code in codes:
            for group in range(lib.xkb_keymap_num_layouts_for_key(keymap, code)):
                count = lib.xkb_keymap_key_get_syms_by_level(keymap, code, group, 0, c.byref(syms))
                for i in range(count):
                    if lib.xkb_keysym_get_name(syms[i], buf, len(buf)) > 0:
                        result.append((code, buf.value.decode("ascii").lower()))
        return tuple(result)
    finally:
        if keymap:
            lib.xkb_keymap_unref(keymap)
        lib.xkb_context_unref(context)
