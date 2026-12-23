import pytest

from arctis_sound_manager.scripts import gui


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for k in ("DISPLAY", "WAYLAND_DISPLAY", "QT_QPA_PLATFORM"):
        monkeypatch.delenv(k, raising=False)


def test_env_offscreen_ok(monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    gui._check_display_or_exit(argv=[])


def test_env_offscreen_with_options_ok(monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen:foo=bar")
    gui._check_display_or_exit(argv=[])


def test_env_minimal_ok(monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "minimal")
    gui._check_display_or_exit(argv=[])


def test_argv_platform_offscreen_ok():
    gui._check_display_or_exit(argv=["--systray", "-platform", "offscreen"])


def test_argv_platform_equals_ok():
    gui._check_display_or_exit(argv=["-platform=vnc"])


def test_xcb_without_display_exits(monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "xcb")
    with pytest.raises(SystemExit) as e:
        gui._check_display_or_exit(argv=[])
    assert e.value.code == 2


def test_nothing_set_exits():
    with pytest.raises(SystemExit) as e:
        gui._check_display_or_exit(argv=[])
    assert e.value.code == 2


def test_display_set_ok(monkeypatch):
    monkeypatch.setenv("DISPLAY", ":0")
    gui._check_display_or_exit(argv=[])
