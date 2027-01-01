"""Render the tray icon with the Python GUI's own code (Qt offscreen), for
the Go parity test: get_tray_pixmap(pct, color) → icon_<pct>_<color>.png.

    QT_QPA_PLATFORM=offscreen PYTHONPATH=src python3 render_icon.py OUTDIR
"""
import os
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtWidgets import QApplication

app = QApplication([])
from arctis_sound_manager.gui.ui_utils import get_tray_pixmap  # noqa: E402

out = sys.argv[1]
for pct in (None, 5, 42, 100):
    for color in ("#ffffff", "#000000"):
        name = f"icon_{'none' if pct is None else pct}_{color[1:]}.png"
        img = get_tray_pixmap(pct, color=color).toImage()
        img.save(os.path.join(out, name))
print(app.font().family())
