"""The Python ChatMix OSD's numbers and pixels, for the Go parity test.

    QT_QPA_PLATFORM=offscreen PYTHONPATH=src python3 osd_dump.py OUTDIR < cases.json

stdin: {"positions": [[levels, channels], ...], "volumes": [...],
        "wheels": [payload, ...], "renders": [[kind, value, channels], ...]}
stdout: {"positions": [...], "volumes": [...], "wheels": [...],
         "styles": [...], "sizes": [[w, h], ...]}; renders → OUTDIR/osd_<i>.png
"""
import json
import os
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtWidgets import QApplication

app = QApplication([])
from arctis_sound_manager.gui import chatmix_osd as co  # noqa: E402
from arctis_sound_manager.gui.home_page import chatmix_bar_position  # noqa: E402
from arctis_sound_manager.pactl import volume_to_mix  # noqa: E402

cases = json.load(sys.stdin)
out = {
    "positions": [chatmix_bar_position(levels, levels.get("chat"), chans) for levels, chans in cases["positions"]],
    "volumes": [volume_to_mix(v) for v in cases["volumes"]],
    "wheels": [co.dac_wheel_level(p) for p in cases["wheels"]],
    "styles": [],
    "sizes": [],
}
osd = co.ChatMixOsd()
for i, (kind, value, chans) in enumerate(cases["renders"]):
    if kind == "chatmix":
        out["styles"].append(co.osd_style(chans))
        osd.show_position(value, chans)
    else:
        out["styles"].append(co.master_osd_style(value))
        osd.show_volume(value)
    app.processEvents()
    pm = osd.grab()
    out["sizes"].append([pm.width(), pm.height()])
    pm.toImage().save(os.path.join(sys.argv[1], f"osd_{i}.png"))
print(json.dumps(out, ensure_ascii=False))
