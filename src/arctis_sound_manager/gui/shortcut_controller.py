# SPDX-License-Identifier: GPL-3.0-or-later
"""One portal session for the tray's device actions and optional clip recorder."""
from __future__ import annotations

from functools import partial

from PySide6.QtCore import QObject, QThreadPool, QTimer, Signal, Slot

from arctis_sound_manager.clip_shortcut import DEFAULT_TRIGGER, SHORTCUT_ID, GlobalShortcuts
from arctis_sound_manager.device_shortcuts import cycle_configured, load_shortcuts, portal_trigger
from arctis_sound_manager.gui.hyprland_shortcuts import HyprlandShortcuts, socket_path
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
        self._unwatch = None
        self._waiting_for_portal = False
        self._dialog = None
        self._clip = None
        self._keys = {}
        self._requested = {}
        self._pending = set()
        self._closed = False
        self._finished.connect(self._report)
        path = socket_path()
        self._hyprland = HyprlandShortcuts(path, self) if path else None
        if self._hyprland:
            self._hyprland.activated.connect(self._cycle)
            self._hyprland.notify.connect(self.notify)
            self._hyprland.changed.connect(self.changed)

    def set_clip(self, callback):
        self._clip = callback
        # Coalesce a recorder being torn down and rebuilt in the same event.
        QTimer.singleShot(0, self.reload)

    def _save_clip(self):
        if self._clip and not self._closed:
            self._clip()

    def _clip_trigger(self):
        if not self._clip:
            return None
        # Desktops report a localized display string. Use it when it can
        # be parsed and reserve the preferred key otherwise.
        actual = self.current_trigger()
        if isinstance(actual, str) and actual:
            return portal_trigger(actual) or DEFAULT_TRIGGER
        return DEFAULT_TRIGGER

    def _portal_owner_changed(self, old, new):
        if self._closed:
            return
        # A clean shutdown may deliver Session.Closed before NameOwnerChanged.
        if old and (self._portal or self._binding):
            self._waiting_for_portal = True
            for session in (self._portal, self._binding):
                if session:
                    session.owner_lost()
            self._portal = self._binding = None
            self._keys = {}
            self.changed.emit()
        if new and self._waiting_for_portal:
            # Run outside the interrupted portal request's nested event loop.
            self._waiting_for_portal = False
            if self._binding is None:  # an explicit Save can itself start the portal
                self._requested = {}
                QTimer.singleShot(0, self.reload)

    def _stop_watching(self):
        self._waiting_for_portal = False
        if self._unwatch:
            self._unwatch()
            self._unwatch = None

    def reload(self, *, retry=False):
        if self._closed:
            return
        actions = {}
        keys = {}
        direct = {}

        def activate(sid, callback, *args):
            # Ignore activations from pending or superseded sessions.
            if self._keys is keys and self.registered(sid):
                callback(*args)

        clip_trigger = self._clip_trigger()
        if clip_trigger:
            keys[SHORTCUT_ID] = DEFAULT_TRIGGER
            actions[SHORTCUT_ID] = (I18n.translate("ui", "clips_save"), clip_trigger,
                                    partial(activate, SHORTCUT_ID, self._save_clip))
        for channel, entry in load_shortcuts().items():
            trigger = portal_trigger(entry["key"])
            if trigger and self._hyprland and entry.get("hyprland"):
                direct[channel] = entry["key"]
                continue
            if trigger:
                sid = "cycle-" + channel
                keys[sid] = trigger
                description = I18n.translate("ui", "device_cycle_action").format(_label(channel))
                # If Clips was enabled later, let the desktop offer a free key
                # without treating the existing device preference as changed.
                preferred = "" if trigger == clip_trigger else trigger
                actions[sid] = (description, preferred, partial(activate, sid, self._cycle, channel))

        if self._hyprland:
            self._hyprland.apply(direct, force=retry)

        # Editing the order alone must not prompt again. Each activation
        # reads the saved list, just like a desktop binding invoking asm-cli.
        if keys == self._requested and not retry:
            return
        self._requested = keys
        if self._binding:
            self._binding.close()
            self._binding = None
        if self.available and keys == self._keys and all(self.current_trigger(s) for s in keys):
            return

        # A session cannot unbind individual actions. Keep it until the
        # replacement succeeds only if some shortcuts are still wanted.
        if self._portal and not (self._keys.items() & keys.items()):
            self._portal.close()
            self._portal = None
            self._keys = {}
        if actions:
            pending = self._binding = GlobalShortcuts(actions, self.changed.emit)
            if self._unwatch is None:
                self._unwatch = pending.watch_owner(self._portal_owner_changed)
            bound = pending.bind()  # pumps the event loop while the portal asks
            if self._binding is not pending:
                pending.close()
                return
            self._binding = None
            if bound:
                self._waiting_for_portal = False
                if self._portal:
                    self._portal.close()
                self._portal, self._keys = pending, keys
            else:
                # The tray can start before the portal has a bus owner.
                # Only retry automatically if no request got through.
                self._waiting_for_portal = not pending.portal_reached
        else:
            self._stop_watching()
        self.changed.emit()

    @property
    def available(self):
        return bool(self._portal and self._portal.available)

    def registered(self, sid=SHORTCUT_ID):
        # Stop dispatching and advertising an old binding as soon as its
        # preference changes, even while the portal prompt is still open.
        return bool(self.available and sid in self._keys
                    and self._keys[sid] == self._requested.get(sid)
                    and self._portal.registered(sid))

    def current_trigger(self, sid=SHORTCUT_ID):
        return self._portal.current_trigger(sid) if self.registered(sid) else None

    def triggers(self):
        direct = self._hyprland.active if self._hyprland else {}
        if not self.available and not direct:
            return None
        portal = {sid.removeprefix("cycle-"): trigger for sid in self._keys
                  if sid.startswith("cycle-") and (trigger := self.current_trigger(sid))}
        return {**portal, **direct}

    def configure(self):
        return self.available and self._portal.configure()

    def edit(self, parent):
        if self._closed:
            return
        if self._dialog is not None:
            self._dialog.raise_()
            self._dialog.activateWindow()
            return
        from arctis_sound_manager.gui.device_shortcuts_dialog import DeviceShortcutsDialog
        dlg = DeviceShortcutsDialog(parent, triggers=self.triggers(),
                                    check_hyprland=self._hyprland.check if self._hyprland else None,
                                    clip_trigger=self._clip_trigger(),
                                    configure=self.configure if self.available else None)
        self._dialog = dlg

        def update():
            dlg.update_bindings(self.triggers(), self._clip_trigger())

        self.changed.connect(update)
        try:
            accepted = dlg.exec()
        finally:
            self._dialog = None
            self.changed.disconnect(update)
            dlg.deleteLater()
        if accepted and not self._closed:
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
        self._stop_watching()
        if self._hyprland:
            self._hyprland.close()
        if self._dialog is not None:
            self._dialog.reject()
        if self._binding:
            self._binding.close()
            self._binding = None
        if self._portal:
            self._portal.close()
        self._keys.clear()
        self._clip = self._portal = None
