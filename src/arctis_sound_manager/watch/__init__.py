# Copyright (C) 2026 loteran
# SPDX-License-Identifier: GPL-3.0-or-later
"""Behaviour watch: counters (always on, in memory) and a monitor (opt-in)."""
from .counters import (install, note_asm_action, note_event,  # noqa: F401
                       note_user_action, set_role)
from .monitor import start, setting_enabled  # noqa: F401
