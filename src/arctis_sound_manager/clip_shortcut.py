# Copyright (C) 2026 loteran
# SPDX-License-Identifier: GPL-3.0-or-later

"""One xdg-desktop-portal GlobalShortcuts session for ASM's global actions.

On Wayland an application cannot grab a key combination for itself — the same
boundary that stops it reading the screen unasked. The portal is the sanctioned
route: the app declares the shortcut it wants and a preferred trigger, the
compositor owns the binding, and the user can rebind it in their own system
settings (:meth:`GlobalShortcuts.configure` opens that UI).

This means the default below is a *request*, not a guarantee: if Alt+F is
already taken the compositor may hand out something else, and the binding the
user actually has is whatever :meth:`GlobalShortcuts.current_trigger` reports.
The UI must show that value rather than the requested one, or it will confidently
display a shortcut that does nothing.
"""

from __future__ import annotations

import logging
import secrets
from functools import partial
from typing import Callable

log = logging.getLogger(__name__)

PORTAL = "org.freedesktop.portal.Desktop"
PORTAL_PATH = "/org/freedesktop/portal/desktop"
SHORTCUTS = "org.freedesktop.portal.GlobalShortcuts"
REQUEST = "org.freedesktop.portal.Request"
SESSION = "org.freedesktop.portal.Session"
PORTAL_RESPONSE_TIMEOUT_S = 120

SHORTCUT_ID = "save-clip"
# Portal trigger syntax: modifiers joined by '+', see the GlobalShortcuts spec.
DEFAULT_TRIGGER = "ALT+f"


class GlobalShortcuts:
    """Bind all actions together. The portal permits only one bind per session."""

    def __init__(self, actions: dict[str, tuple[str, str, Callable[[], None]]],
                 on_changed: Callable[[], None] | None = None):
        self._actions = dict(actions)
        self._notify = on_changed
        self.session: str | None = None
        self.available = False
        self.portal_reached = False
        self._shortcuts: dict[str, str | None] = {}
        self._subscriptions: list[int] = []
        self._loop = None
        self._owner_lost = False

        try:
            import gi
            gi.require_version("Gio", "2.0")
            from gi.repository import Gio, GLib
        except (ImportError, ValueError) as exc:
            log.info("global shortcuts unavailable (no PyGObject): %s", exc)
            self._Gio = self._GLib = self.bus = None
            return

        self._Gio, self._GLib = Gio, GLib
        try:
            self.bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        except Exception as exc:
            log.warning("no session bus for global shortcuts: %s", exc)
            self.bus = None

    # ── portal plumbing ───────────────────────────────────────────────────────

    def watch_owner(self, changed: Callable[[str, str], None]) -> Callable[[], None] | None:
        """Watch the portal across session replacements. Return an unsubscribe callback."""
        if self.bus is None:
            return None

        def owner_changed(_c, _s, _p, _i, _sig, params):
            name, old, new = params.unpack()
            if name == PORTAL:
                changed(old, new)

        try:
            sub = self.bus.signal_subscribe(
                "org.freedesktop.DBus", "org.freedesktop.DBus", "NameOwnerChanged",
                "/org/freedesktop/DBus", PORTAL, self._Gio.DBusSignalFlags.NONE, owner_changed)
        except Exception as exc:
            log.warning("cannot watch shortcut portal: %s", exc)
            return None
        return partial(self.bus.signal_unsubscribe, sub)

    def owner_lost(self) -> None:
        # A dead portal cannot send Session.Closed. Sending Close to its
        # well-known name could activate a new service for an obsolete path.
        self._owner_lost = True
        self.session = None
        self.close()

    def _call(self, method: str, signature: str, pre_args: tuple,
              options: dict) -> dict:
        GLib, Gio = self._GLib, self._Gio
        token = f"asm_sc_{secrets.token_hex(12)}"
        req_path = (f"/org/freedesktop/portal/desktop/request/"
                    f"{self.bus.get_unique_name()[1:].replace('.', '_')}/{token}")

        loop = GLib.MainLoop()
        result: dict = {}

        def on_response(*args):
            code, values = args[-1].unpack()
            result["code"] = code
            result["values"] = values
            loop.quit()

        def timeout():
            nonlocal timer
            timer = None
            loop.quit()
            return False

        sub = self.bus.signal_subscribe(
            PORTAL, REQUEST, "Response", req_path,
            None, Gio.DBusSignalFlags.NONE, on_response)
        self._loop = loop
        timer = None
        try:
            opts = dict(options)
            opts["handle_token"] = GLib.Variant("s", token)
            self.bus.call_sync(PORTAL, PORTAL_PATH, SHORTCUTS, method,
                               GLib.Variant(signature, (*pre_args, opts)),
                               None, Gio.DBusCallFlags.NONE, 5000, None)
            # The service accepted the request. A later cancellation or
            # denial is a response from the portal, even if binding fails.
            self.portal_reached = True
            # A dismissed picker may never reply. close() can also stop this
            # nested loop when a settings change supersedes the request.
            if not result:
                timer = GLib.timeout_add_seconds(PORTAL_RESPONSE_TIMEOUT_S, timeout)
                loop.run()
        finally:
            self._loop = None
            if timer is not None:
                GLib.source_remove(timer)
            self.bus.signal_unsubscribe(sub)

        if self._owner_lost:
            raise RuntimeError(f"{method}: shortcut portal stopped")
        if not result:
            self._close_handle(req_path, REQUEST)
            raise RuntimeError(f"{method}: request cancelled or timed out")
        if result.get("code") != 0:
            raise RuntimeError(f"{method}: portal returned {result.get('code')}")
        return result.get("values", {})

    def bind(self) -> bool:
        """Create the session and bind its shortcuts. Returns True on success."""
        if self.available:
            return True
        if self.bus is None or not self._actions or self._loop is not None:
            return False

        self._owner_lost = False
        self.portal_reached = False
        GLib, Gio = self._GLib, self._Gio
        try:
            res = self._call("CreateSession", "(a{sv})", (), {
                "session_handle_token": GLib.Variant("s", f"asm_sc_{secrets.token_hex(12)}")})
            self.session = res["session_handle"]

            for interface, signal, path, handler in (
                (SHORTCUTS, "Activated", PORTAL_PATH, self._on_activated),
                (SHORTCUTS, "ShortcutsChanged", PORTAL_PATH, self._on_changed),
                (SESSION, "Closed", self.session, self._on_closed),
            ):
                self._subscriptions.append(self.bus.signal_subscribe(
                    PORTAL, interface, signal, path, None,
                    Gio.DBusSignalFlags.NONE, handler))

            # A plain list, not a pre-built Variant: the outer GLib.Variant()
            # call below packs this whole tuple from raw Python values, and
            # handing it an already-packed child is what raises "Expected
            # GLib.Variant, but got str". Only the a{sv} *values* are Variants,
            # because 'v' is the one type that has to carry its own signature.
            shortcuts = []
            for sid, (description, trigger, _) in self._actions.items():
                props = {"description": GLib.Variant("s", description)}
                if trigger:
                    props["preferred_trigger"] = GLib.Variant("s", trigger)
                shortcuts.append((sid, props))
            res = self._call("BindShortcuts", "(oa(sa{sv})sa{sv})",
                             (self.session, shortcuts, ""), {})
            if self.session is None:
                return False
            self._remember(res.get("shortcuts") or [])
            self.available = True
            return True
        except Exception as exc:
            log.warning("could not bind global shortcuts: %s", exc)
            self.close()
            return False

    def _remember(self, shortcuts) -> None:
        """Record what the compositor actually bound, per shortcut id."""
        self._shortcuts.clear()
        for entry in shortcuts:
            if not isinstance(entry, (tuple, list)) or len(entry) != 2:
                continue
            sid, props = entry
            if not isinstance(sid, str) or sid not in self._actions or not isinstance(props, dict):
                continue
            # Some desktops register an action but report no physical key.
            # An omitted action, in contrast, must not receive activations.
            trigger = props.get("trigger_description") or props.get("trigger")
            self._shortcuts[sid] = trigger if isinstance(trigger, str) and trigger.strip() else None

    def _on_activated(self, _c, _s, _p, _i, _sig, params) -> None:
        try:
            session, shortcut_id = params.unpack()[:2]
        except Exception:
            return
        if session != self.session or not self.registered(shortcut_id):
            return
        try:
            self._actions[shortcut_id][2]()
        except Exception:
            log.exception("shortcut handler failed for %s", shortcut_id)

    def _on_changed(self, _c, _s, _p, _i, _sig, params) -> None:
        try:
            session, shortcuts = params.unpack()
        except Exception:
            return
        if not self.available or session != self.session:
            return
        self._remember(shortcuts)
        if self._notify:
            self._notify()

    def _on_closed(self, _c, _s, path, _i, _sig, _params) -> None:
        if path == self.session:
            self.session = None  # The portal already closed it.
            self.close()
            if self._notify:
                self._notify()

    # ── queries ───────────────────────────────────────────────────────────────

    def registered(self, shortcut_id: str) -> bool:
        """Whether the latest portal response includes this action."""
        return self.available and shortcut_id in self._shortcuts

    def current_trigger(self, shortcut_id: str) -> str | None:
        """What the compositor bound, or None if it has not said yet.

        Never fall back to the requested trigger here: showing "Alt+F" when the
        compositor refused it is worse than showing nothing, because the user
        then blames the feature for not firing.
        """
        return self._shortcuts.get(shortcut_id)

    def configure(self) -> bool:
        """Open the desktop's own shortcut editor for this session."""
        if not self.available:
            return False
        GLib, Gio = self._GLib, self._Gio
        try:
            self.bus.call_sync(
                PORTAL, PORTAL_PATH, SHORTCUTS, "ConfigureShortcuts",
                GLib.Variant("(osa{sv})", (self.session, "", {})),
                None, Gio.DBusCallFlags.NONE, 5000, None)
            return True
        except Exception as exc:
            log.warning("could not open the shortcut editor: %s", exc)
            return False

    def _close_handle(self, path: str, interface: str) -> None:
        try:
            self.bus.call_sync(
                PORTAL, path, interface, "Close",
                None, None, self._Gio.DBusCallFlags.NONE, 1500, None)
        except Exception as exc:
            log.debug("could not close %s: %s", interface, exc)

    def close(self) -> None:
        session, self.session = self.session, None
        self.available = False
        self._shortcuts.clear()
        if self._loop is not None:
            self._loop.quit()
        for sub in self._subscriptions:
            self.bus.signal_unsubscribe(sub)
        self._subscriptions.clear()
        if session is not None:
            self._close_handle(session, SESSION)


class ClipShortcut(GlobalShortcuts):
    """Compatibility for callers that only save clips."""

    def __init__(self, on_activate: Callable[[], None],
                 trigger: str = DEFAULT_TRIGGER,
                 description: str = "Save the last seconds as a clip"):
        super().__init__({SHORTCUT_ID: (description, trigger, on_activate)})

    def current_trigger(self, shortcut_id: str = SHORTCUT_ID) -> str | None:
        return super().current_trigger(shortcut_id)
