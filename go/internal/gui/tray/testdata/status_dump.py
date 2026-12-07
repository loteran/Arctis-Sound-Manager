"""For each GetStatus payload on stdin (a JSON list), the Python tray's
battery % and tooltip: [[pct, tooltip_with_battery, tooltip_without], ...].

    PYTHONPATH=src QT_QPA_PLATFORM=offscreen python3 status_dump.py < statuses.json
"""
import json
import sys
from unittest import mock

from arctis_sound_manager.gui import systray_app as sa

out = []
for status in json.load(sys.stdin):
    pct = sa.QSystrayApp._extract_battery_percent(status)
    row = [pct]
    for show in (True, False):
        with mock.patch.object(sa, "_show_battery_in_tray", lambda: show):
            row.append(sa.QSystrayApp._tooltip_text(status, pct if show else None))
    out.append(row)
print(json.dumps(out, ensure_ascii=False))
