# SPDX-License-Identifier: GPL-3.0-or-later
"""One portal session for the tray's device actions and optional clip recorder."""
from __future__ import annotations

from functools import partial

from PySide6.QtCore import QObject, QThreadPool, QTimer, Signal, Slot

from arctis_sound_manager.clip_shortcut import DEFAULT_TRIGGER, SHORTCUT_ID, GlobalShortcuts
from arctis_sound_manager.device_shortcuts import cycle_configured, load_shortcuts, portal_trigger
from arctis_sound_manager.i18n import I18n
from arctis_sound_manager.remote_control import RemoteError


def _label(channel):
    return I18n.translate("ui", "mic" if channel == "micro" else channel)


class ShortcutController(QObject):
    changed = Signal()
    notify = Signal(str)
    switched = Signal(str)
    _finished = Signal(str, str, bool)

    def __init__(self, parent):
        super().__init__(parent)
        self._portal = None
        self._binding = None
        self._clip = None
        self._keys = {}
        self._requested = {}
        self._pending = set()
        self._closed = False
        self._finished.connect(self._report)

    def set_clip(self, callback):
        self._clip = callback
        # Coalesce a recorder being torn down and rebuilt in the same event.
        QTimer.singleShot(0, self.reload)

    def _save_clip(self):
        if self._clip and not self._closed:
            self._clip()

    def reload(self, *, retry=False):
        if self._closed:
            return
        actions = {}
        if self._clip:
            actions[SHORTCUT_ID] = (I18n.translate("ui", "clips_save"), DEFAULT_TRIGGER,
                                    self._save_clip)
        for channel, entry in load_shortcuts().items():
            trigger = portal_trigger(entry["key"])
            if trigger:
                description = I18n.translate("ui", "device_cycle_action").format(_label(channel))
                # If Clips was enabled later, let the desktop offer a free key.
                preferred = "" if self._clip and trigger == DEFAULT_TRIGGER else trigger
                actions["cycle-" + channel] = (description, preferred, partial(self._cycle, channel))

        # Editing the order alone must not prompt again. Each activation
        # reads the saved list, just like a desktop binding invoking asm-cli.
        keys = {sid: action[1] for sid, action in actions.items()}
        if keys == self._requested and not retry:
            return
        self._requested = keys
        if self._binding:
            self._binding.close()
            self._binding = None
        if self.available and keys == self._keys and all(self.current_trigger(s) for s in keys):
            return

        # Never leave a removed binding active. When only adding a shortcut,
        # keep the previous session (including Clips) if the user cancels.
        if self._portal and not self._keys.items() <= keys.items():
            self._portal.close()
            self._portal = None
            self._keys = {}
        if actions:
            pending = self._binding = GlobalShortcuts(actions, self.changed.emit)
            bound = pending.bind()  # pumps the event loop while the portal asks
            if self._binding is not pending:
                pending.close()
                return
            self._binding = None
            if bound:
                if self._portal:
                    self._portal.close()
                self._portal, self._keys = pending, keys
        self.changed.emit()

    @property
    def available(self):
        return bool(self._portal and self._portal.available)

    def current_trigger(self, sid=SHORTCUT_ID):
        return self._portal.current_trigger(sid) if self.available else None

    def triggers(self):
        if not self.available:
            return None
        return {sid.removeprefix("cycle-"): trigger for sid in self._keys
                if sid.startswith("cycle-") and (trigger := self.current_trigger(sid))}

    def configure(self):
        return self.available and self._portal.configure()

    def edit(self, parent):
        from arctis_sound_manager.gui.device_shortcuts_dialog import DeviceShortcutsDialog
        dlg = DeviceShortcutsDialog(parent, triggers=self.triggers(),
                                    clip_trigger=DEFAULT_TRIGGER if self._clip else None,
                                    configure=self.configure if self.available else None)

        def update():
            dlg.update_triggers(self.triggers())

        self.changed.connect(update)
        try:
            accepted = dlg.exec()
        finally:
            self.changed.disconnect(update)
            dlg.deleteLater()
        if accepted:
            self.reload(retry=True)
            if any(s.startswith("cycle-") and not self.current_trigger(s) for s in self._requested):
                self.notify.emit(I18n.translate("ui", "device_cycle_fallback"))

    def _cycle(self, channel):
        if self._closed or channel in self._pending:
            return
        self._pending.add(channel)

        def run():
            try:
                label = cycle_configured(channel)
            except RemoteError as exc:
                self._finished.emit(channel, str(exc), False)
            else:
                self._finished.emit(channel, label, True)

        QThreadPool.globalInstance().start(run)

    @Slot(str, str, bool)
    def _report(self, channel, message, ok):
        self._pending.discard(channel)
        if not self._closed:
            if ok:
                self.switched.emit(channel)
            self.notify.emit(f"{_label(channel)} · {message}")

    def close(self):
        self._closed = True
        if self._binding:
            self._binding.close()
            self._binding = None
        if self._portal:
            self._portal.close()
        self._keys.clear()
        self._clip = self._portal = None
