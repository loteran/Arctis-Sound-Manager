"""ChatMix shown without the window: tray tooltip and Plasma widget (GetChatMix)."""
import json
from types import SimpleNamespace

from arctis_sound_manager import pactl
from arctis_sound_manager.pactl import mix_to_volume, summarize_mix


def test_summarize_mix_averages_the_included_channels():
    levels = {"game": 100, "media": 60, "aux": None, "chat": 40}
    assert summarize_mix(levels, ["game", "media"]) == {
        "channels": 80, "chat": 40, "included": ["game", "media"]}
    assert summarize_mix(levels, ["aux"]) == {}
    assert summarize_mix({"game": 100, "chat": None}, ["game"]) == {}


def test_tray_line():
    from arctis_sound_manager.gui.systray_app import chatmix_tooltip_line
    line = chatmix_tooltip_line({"channels": 100, "chat": 60, "included": ["game", "media"]})
    assert "100" in line and "60" in line
    assert chatmix_tooltip_line({}) is None


def test_tooltip_text_appends_the_mix_line():
    from arctis_sound_manager.gui.systray_app import QSystrayApp as SystrayApp
    text = SystrayApp._tooltip_text({}, 80, "ChatMix: Game 100% · Chat 60%")
    assert text.splitlines()[-1] == "ChatMix: Game 100% · Chat 60%"
    assert "\n" not in SystrayApp._tooltip_text({}, 80)


class Vol:
    def __init__(self, v):
        self.value_flat = v


def test_get_chat_mix_reads_the_streams(monkeypatch, tmp_path):
    from arctis_sound_manager import dbus_service, ducking
    monkeypatch.setattr(ducking, "STATE_FILE", tmp_path / "d.json")
    streams = [SimpleNamespace(proplist={"node.name": "Arctis_Game_sink_out"}, volume=Vol(mix_to_volume(70))),
               SimpleNamespace(proplist={"node.name": "Arctis_Chat_sink_out"}, volume=Vol(1.0))]
    pulse = SimpleNamespace(sink_input_list=lambda: streams)
    assert dbus_service.chat_mix_summary(pulse, ["game"]) == {
        "channels": 70, "chat": 100, "included": ["game"]}
    get = dbus_service.ArctisManagerDbusStatusService.get_chat_mix.__dict__["__DBUS_METHOD"].fn
    monkeypatch.setattr(dbus_service, "chat_mix_summary", lambda: {"channels": 1, "chat": 2, "included": []})
    assert json.loads(get(None)) == {"channels": 1, "chat": 2, "included": []}
