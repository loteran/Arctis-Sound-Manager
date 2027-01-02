# Copyright (C) 2026 loteran
# SPDX-License-Identifier: GPL-3.0-or-later
"""The update banner is written once, when the check answers: a language change
has to write it again, or it stays in the old language until a restart."""
from __future__ import annotations

from types import SimpleNamespace

import pytest


class _Text:
    text = ""

    def setText(self, text):
        self.text = text


@pytest.mark.parametrize("label_key, button_key", [
    ("update_available", "install_update"), ("restart_required", "restart_now")])
def test_the_banner_follows_a_language_change(monkeypatch, label_key, button_key):
    pytest.importorskip("PySide6")
    from arctis_sound_manager.gui import home_page

    lang = {"now": "en"}
    monkeypatch.setattr(home_page.I18n, "translate", staticmethod(
        lambda _section, key: f"{lang['now']}:{key} {{version}}"))
    page = SimpleNamespace(_update_label=_Text(), _update_link_btn=_Text(),
                           _update_install_btn=_Text())
    page._retranslate_update_banner = (
        lambda: home_page.HomePage._retranslate_update_banner(page))

    home_page.HomePage._set_update_banner(page, label_key, "9.9.9", button_key)
    assert page._update_label.text == f"en:{label_key} 9.9.9"

    lang["now"] = "hu"
    page._retranslate_update_banner()
    assert page._update_label.text == f"hu:{label_key} 9.9.9"
    assert page._update_install_btn.text.startswith(f"hu:{button_key}")
    assert page._update_link_btn.text.startswith("hu:view_release")
