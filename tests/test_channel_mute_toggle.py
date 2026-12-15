"""A muted channel must show it on its card (Discord report, 15 Dec 2026:
Arctis_Media muted from the desktop showed "80 %" and played nothing)."""
from __future__ import annotations

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication  # noqa: E402


@pytest.fixture
def card():
    QApplication.instance() or QApplication([])
    from arctis_sound_manager.gui.home_page import AudioCard
    c = AudioCard("Media", "#3b82f6")
    calls = []
    c.set_on_mute(calls.append)
    c.calls = calls
    return c


def test_mute_read_from_pipewire_shows_on_the_card_without_writing_back(card):
    card.set_muted(True)
    assert card.is_muted() and card._mute_btn.isChecked()
    assert "line-through" in card._pct_label.styleSheet()
    assert card.calls == []          # reflecting a state is not a user action


def test_clicking_the_toggle_unmutes_the_channel(card):
    card.set_muted(True)
    card._mute_btn.click()
    assert card.calls == [False]
    assert not card.is_muted()
    assert "line-through" not in card._pct_label.styleSheet()


def test_mute_toggle_hidden_on_a_card_without_a_sink():
    QApplication.instance() or QApplication([])
    from arctis_sound_manager.gui.home_page import AudioCard
    c = AudioCard("Mic", "#22c55e")
    assert c._mute_btn.isHidden()
