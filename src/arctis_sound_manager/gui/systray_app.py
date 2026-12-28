# Copyright (C) 2022 Giacomo Furlan (elegos) — original work
# Copyright (C) 2026 loteran — modifications
# SPDX-License-Identifier: GPL-3.0-or-later

import asyncio
import json
import locale
import logging
import subprocess
from logging import Logger
from pathlib import Path
from threading import Thread
from time import monotonic, sleep

from dbus_next.aio.message_bus import MessageBus
from dbus_next.constants import MessageType
from dbus_next.message import Message
from PySide6.QtCore import QFileSystemWatcher, QThread, QTimer, Qt, Signal, Slot
from PySide6.QtGui import QAction, QIcon
from PySide6.QtWidgets import QApplication, QMenu, QSystemTrayIcon

from arctis_sound_manager import service_control as sc
from arctis_sound_manager import telemetry
from arctis_sound_manager.constants import (DBUS_BUS_NAME,
                                            DBUS_SETTINGS_INTERFACE_NAME,
                                            DBUS_SETTINGS_OBJECT_PATH,
                                            DBUS_STATUS_INTERFACE_NAME,
                                            DBUS_STATUS_OBJECT_PATH,
                                            SETTINGS_FOLDER)
from arctis_sound_manager.gui.base_app import QBaseDesktopApp
from arctis_sound_manager.gui.chatmix_osd import (ChatMixWatcher,
                                                  enable_gnome_extension_once)
from arctis_sound_manager.gui.dbus_wrapper import DbusWrapper, PersistentBus
from arctis_sound_manager.gui.main_app import QMainApp
from arctis_sound_manager.gui.tray_eq_presets import (
    SONAR_CHANNELS,
    SonarPresetApplier,
    apply_custom_preset,
    current_eq_mode,
    get_sonar_active_preset,
    list_custom_presets,
    list_sonar_channel_presets,
)
from arctis_sound_manager.gui.ui_utils import (get_tray_pixmap,
                                               resolve_tray_icon_color)
from arctis_sound_manager.i18n import I18n
from arctis_sound_manager.power_status import HeadsetPower, normalize_power_value

# Background tray-icon refresh cadence (seconds) when the menu is closed. The
# poll only reads the daemon's cached device status over D-Bus — it never wakes
# the headset — so this is cheap. Keeps the battery-% icon current (#119).
_BG_POLL_INTERVAL = 30.0

# How often the tray looks whether today's anonymous usage ping is still to be
# sent. Once it is, each look only reads telemetry.yaml.
_TELEMETRY_CHECK_INTERVAL = 300.0


def chatmix_tooltip_line(summary: dict) -> str | None:
    """"ChatMix: Game, Media 100% · Chat 60%" from pactl.summarize_mix()."""
    if not summary:
        return None
    names = ", ".join(I18n.translate("ui", ch) for ch in summary["included"])
    return I18n.translate("ui", "tray_chatmix_line").format(
        channels=names, channels_pct=summary["channels"], chat=I18n.translate("ui", "chat"),
        chat_pct=summary["chat"])


def _show_battery_in_tray() -> bool:
    """Whether to draw the battery % on the tray icon (setting, default True).

    The tray runs in a separate process from the daemon, so it reads the shared
    settings file directly rather than holding a GeneralSettings instance."""
    try:
        from arctis_sound_manager.constants import SETTINGS_FOLDER
        from ruamel.yaml import YAML
        f = SETTINGS_FOLDER / 'general_settings.yaml'
        if f.is_file():
            data = YAML(typ='safe').load(f.read_text(encoding='utf-8')) or {}
            return bool(data.get('systray_show_battery', True))
    except Exception:
        pass
    return True


def _read_general_settings_file() -> dict:
    try:
        from arctis_sound_manager.constants import SETTINGS_FOLDER
        from ruamel.yaml import YAML
        f = SETTINGS_FOLDER / 'general_settings.yaml'
        if f.is_file():
            return YAML(typ='safe').load(f.read_text(encoding='utf-8')) or {}
    except Exception:
        pass
    return {}


def _tray_icon_color() -> str:
    """Resolve the tray icon color from the systray_icon_color setting
    (default 0 = auto), read directly from the shared settings file — the
    tray runs in a separate process from the daemon (#130)."""
    try:
        from arctis_sound_manager.constants import SETTINGS_FOLDER
        from ruamel.yaml import YAML
        f = SETTINGS_FOLDER / 'general_settings.yaml'
        if f.is_file():
            data = YAML(typ='safe').load(f.read_text(encoding='utf-8')) or {}
            return resolve_tray_icon_color(int(data.get('systray_icon_color', 0)))
    except Exception:
        pass
    return resolve_tray_icon_color(0)


class _ServiceActionWorker(QThread):
    """Run a blocking service_control call off the Qt UI thread.

    A ``filter-chain``/``arctis-manager`` restart can take a few seconds; the
    tray's context menu lives on the Qt event loop, so calling
    ``service_control.restart()`` straight from a QAction's ``triggered``
    slot would freeze the whole menu for that long. Mirrors the pattern
    already used for the safe-mode reset worker in gui/sonar_page.py
    (``_SafeModeResetWorker``). Unlike ``service_control.restart_detached()``
    (fire-and-forget, used when the caller process is about to exit), this
    stays synchronous underneath so the caller gets an accurate success/
    failure result to report back to the user — the tray process itself
    isn't going away, so there's no need to detach.

    The i18n keys for the outcome notification travel *through the signal*
    rather than through a closure captured at call time: the receiving slot
    must be a bound method of a UI-thread QObject (see
    ``_run_maintenance_action``), so it cannot close over per-call state.
    """
    # ok, done_key, failed_key
    done = Signal(bool, str, str)

    def __init__(self, func, done_key: str, failed_key: str, parent=None):
        super().__init__(parent)
        self._func = func
        self._done_key = done_key
        self._failed_key = failed_key

    def run(self) -> None:
        try:
            ok = bool(self._func())
        except Exception:
            ok = False
        self.done.emit(ok, self._done_key, self._failed_key)


class QSystrayApp(QBaseDesktopApp):
    new_status = Signal(object)

    logger: Logger

    app: QApplication
    tray_icon: QSystemTrayIcon
    menu: QMenu
    dbus_bus: MessageBus

    last_device_status: dict[str, dict[str, dict[str, str|int]]]

    def __init__(self, app: QApplication, log_level: int):
        super().__init__(app)

        self.logger = logging.getLogger('SystrayApp')
        self.logger.setLevel(log_level)

        self.app = app

        pixmap = get_tray_pixmap(None, color=_tray_icon_color())
        self.tray_icon = QSystemTrayIcon(QIcon(pixmap), parent=self.app)
        self.tray_icon.setToolTip('Arctis Sound Manager')

        from arctis_sound_manager.gui.shortcut_controller import ShortcutController
        self._shortcuts = ShortcutController(self)
        self._shortcuts.notify.connect(self._show_notification)
        self.app.aboutToQuit.connect(self._shortcuts.close)

        # One tray item, created here and never destroyed. The battery % used to
        # live in a second item that was hidden whenever the level became
        # unknown — which is what happens the moment the headset powers off, and
        # hide() on a QSystemTrayIcon destroys the KStatusNotifierItem behind
        # it. A click already in flight from the tray host then ran
        # KStatusNotifierItem::activate() on freed memory and took the whole app
        # down (#194). The level now changes this item's *icon* (see
        # get_tray_pixmap) and nothing else, so there is no longer a moment at
        # which the thing the tray host is holding a reference to goes away.

        # React immediately when the systray_show_battery toggle changes: the
        # setting is written to the daemon's settings file (a different process),
        # so watch that file and refresh the battery item on change — otherwise
        # it would only update on the next device-status change (#119).
        self._settings_file = str(SETTINGS_FOLDER / 'general_settings.yaml')
        self._settings_watcher = QFileSystemWatcher()
        if Path(self._settings_file).is_file():
            self._settings_watcher.addPath(self._settings_file)
        self._settings_watcher.fileChanged.connect(self._on_settings_file_changed)

        lang_code, _ = locale.getdefaultlocale()
        lang_code = lang_code.split('_')[0] if lang_code else 'en'

        self.last_device_status = {}
        DbusWrapper.show_splash()

        self._sonar_applier = SonarPresetApplier(self)
        self._sonar_applier.done.connect(self._on_sonar_preset_applied)

        # Automatic Sonar Game preset per detected game (opt-in; the toggle on
        # the Sonar page is read from disk each tick, so no cross-widget wiring).
        self._game_preset_watcher = None
        try:
            from arctis_sound_manager.gui.game_preset_watcher import GamePresetWatcher
            self._game_preset_watcher = GamePresetWatcher(self)
            self._game_preset_watcher.notify.connect(self._show_notification)
            self._game_preset_watcher.start()
        except Exception as e:
            self.logger.warning("Automatic game preset unavailable: %s", e)

        # Keep references to in-flight maintenance workers (service restarts)
        # so PySide6 doesn't GC a running QThread out from under itself.
        self._maintenance_workers: list = []

        self.menu = QMenu()
        # Connect signals once on the persistent menu object
        self.menu.aboutToShow.connect(self.start_polling)
        self.menu.aboutToHide.connect(self.stop_polling)
        self.tray_icon.setContextMenu(self.menu)
        # Left single-click on the tray icon opens the main window (launching it
        # the first time, raising it on later clicks). Right-click still shows
        # the context menu.
        self.tray_icon.activated.connect(self._on_tray_activated)
        self.menu_setup()
        self.do_polling = False

        # Watch for the package being upgraded underneath this process. Files
        # on disk change during a `pacman -Syu`; this process keeps running the
        # code it loaded at startup, and would otherwise go on doing so until
        # the next reboot — reporting a version it is not executing. The poll
        # lives here, not on the main window: the window is only built when
        # someone opens it, and a tray that never had one never noticed an
        # upgrade at all.
        self._staleness_timer = QTimer(self)
        self._staleness_timer.setInterval(60 * 1000)
        self._staleness_timer.timeout.connect(self._check_upgraded_under_us)
        self._staleness_timer.start()

        # ChatMix OSD: the tray is the one ASM process that is always running,
        # so it is the one that can show the dial moving mid-game. Settings are
        # cached here and refreshed by the settings watcher above, rather than
        # re-parsed on every volume event a turning dial fires.
        self._refresh_chatmix_osd_settings()
        self._chatmix_watcher = ChatMixWatcher(
            self.is_stopping,
            lambda: self._chatmix_osd_enabled,
            lambda: self._chatmix_channels,
            lambda: self._master_osd_enabled,
            parent=self,
        )
        # The tooltip shows the ChatMix balance too (like GG's device tile):
        # the watcher already reads the mix on every change, reuse it.
        self._chatmix_levels: dict | None = None
        self._chatmix_watcher.volumes_changed.connect(self._on_mix_levels)
        self._chatmix_watcher.start()
        if self._chatmix_osd_enabled or self._master_osd_enabled:
            enable_gnome_extension_once()

        self.new_status.connect(self.on_new_status)
        self.dbus_poll_thread = Thread(target=self.poll_dbus_thread, daemon=True)
        self.dbus_poll_thread.start()

    def start_polling(self):
        # Rebuild the menu NOW, before the popup window is created by Qt.
        # This avoids calling menu.clear() while the popup Wayland surface is
        # already alive (which causes a use-after-free SIGSEGV in Qt Wayland).
        self.menu_setup()
        self.do_polling = True

    def stop_polling(self):
        self.do_polling = False

    def poll_dbus_thread(self):
        # One event loop and one bus connection for the thread's whole life
        # (PersistentBus): a connection per poll was a bus connect every 2 s
        # with the menu open, every 30 s with it closed.
        loop = asyncio.new_event_loop()
        bus = PersistentBus()
        last_bg = 0.0
        next_telemetry = 0.0
        try:
            while not self.is_stopping():
                if monotonic() >= next_telemetry:
                    next_telemetry = monotonic() + _TELEMETRY_CHECK_INTERVAL
                    loop.run_until_complete(self.telemetry_poll(bus))
                if self.do_polling:
                    loop.run_until_complete(self.dbus_poll(bus))
                    sleep(2)
                else:
                    # Background refresh so the battery-% tray icon stays current
                    # even with the menu closed (#119). Stays responsive to
                    # do_polling by looping every 0.5 s and only polling on the
                    # slower _BG_POLL_INTERVAL cadence.
                    now = monotonic()
                    if now - last_bg >= _BG_POLL_INTERVAL:
                        last_bg = now
                        loop.run_until_complete(self.dbus_poll(bus))
                    sleep(.5)
        finally:
            bus.close()
            loop.close()

    async def dbus_poll(self, bus: PersistentBus | None = None):
        """Fetch the status once. *bus*: the poll thread's kept connection;
        without one (the first fetch at start) a connection is opened and
        closed for this call."""
        self.logger.debug('Polling dbus...')

        own = bus is None
        if own:
            bus = PersistentBus()
        try:
            reply = await bus.call(Message(
                destination=DBUS_BUS_NAME,
                path=DBUS_STATUS_OBJECT_PATH,
                interface=DBUS_STATUS_INTERFACE_NAME,
                member='GetStatus',
                message_type=MessageType.METHOD_CALL
            ), 5.0)

            if reply is None:
                self.logger.error('Error getting status: no reply')
                return

            if reply.message_type == MessageType.ERROR:
                self.logger.error('Error getting status: %s', reply.body)
                return

            self.new_status.emit(json.loads(reply.body[0]) or {})
        except Exception as e:
            self.logger.error('Error polling dbus: %s', e)
        finally:
            if own:
                bus.close()

    async def telemetry_poll(self, bus: PersistentBus) -> None:
        """Send the opt-in daily ping from the tray.

        The Headset page sends it too, but the window is only built when it is
        first opened: without this, whoever never opens it is never counted.
        """
        try:
            if not telemetry.is_due():
                return
            reply = await bus.call(Message(
                destination=DBUS_BUS_NAME,
                path=DBUS_SETTINGS_OBJECT_PATH,
                interface=DBUS_SETTINGS_INTERFACE_NAME,
                member='GetSettings',
                message_type=MessageType.METHOD_CALL
            ), 5.0)
            if reply is None or reply.message_type == MessageType.ERROR:
                return
            settings = json.loads(reply.body[0]) or {}
            # Same rule as the Headset page: no headset, nothing to report.
            if settings.get('generic_device') is None and settings.get('device_name'):
                telemetry.maybe_send(settings['device_name'],
                                     str(settings.get('product_id', '')))
        except Exception as e:
            self.logger.debug('Telemetry check failed: %s', e)

    def on_new_status(self, status: dict[str, dict[str, dict[str, str|int]]]):
        if self.last_device_status == status:
            return

        self.last_device_status = status
        self._update_tray_icon(status)
        # Do NOT call menu_setup() here: the menu popup window may already be
        # visible (Wayland surface exists) and clear()-ing it while paint events
        # are queued causes a use-after-free SIGSEGV in QWaylandWindow.
        # menu_setup() is called in start_polling() instead, just before Qt
        # creates the popup surface.

    def _on_settings_file_changed(self, path: str) -> None:
        # Settings are written atomically (temp + rename), which drops the
        # watch — re-add it, then refresh the battery item from the last status.
        if path not in self._settings_watcher.files() and Path(path).is_file():
            self._settings_watcher.addPath(path)
        self._update_tray_icon(self.last_device_status)
        self._refresh_chatmix_osd_settings()
        # Clips switched on while no window was ever built: its shortcut and
        # capture live in the window's Clips page, so build it (hidden) now.
        # Deferred: this runs inside the file watcher's callback.
        if getattr(self, '_main_app', None) is None:
            QTimer.singleShot(0, self.arm_background_pages)

    def _refresh_chatmix_osd_settings(self) -> None:
        data = _read_general_settings_file()
        self._chatmix_osd_enabled = bool(data.get('systray_chatmix_osd', True))
        self._master_osd_enabled = bool(data.get('systray_master_osd', False))
        channels = data.get('chatmix_channels')
        self._chatmix_channels = list(channels) if isinstance(channels, list) and channels else ['game']

    def _update_tray_icon(self, status: dict) -> None:
        """Repaint the single tray item: the ASM logo, with the battery % under
        it when a level is known and the setting is on (#119), in the colour
        from systray_icon_color (#130).

        Called on every status update and on every settings-file change
        (_on_settings_file_changed), so a colour change or a toggle takes effect
        live without restarting the tray.

        setIcon() and nothing else. There is deliberately no show()/hide() here:
        the item is created once in __init__ and lives for the life of the
        process, because destroying it under an in-flight click is what crashed
        ASM in #194. "No battery to show" is now a different picture, not a
        missing tray item.
        """
        color = _tray_icon_color()

        pct = None
        if _show_battery_in_tray():
            pct = self._extract_battery_percent(status)

        self._last_tooltip_args = (status, pct)
        try:
            self.tray_icon.setIcon(QIcon(get_tray_pixmap(pct, color=color)))
            self.tray_icon.setToolTip(self._tooltip_text(status, pct, self._mix_line()))
        except Exception as e:
            self.logger.debug('Could not update the tray icon: %s', e)

    @Slot(object)
    def _on_mix_levels(self, levels) -> None:
        if levels is None:
            return
        self._chatmix_levels = levels
        args = getattr(self, '_last_tooltip_args', None)
        if args is not None:
            try:
                self.tray_icon.setToolTip(self._tooltip_text(*args, self._mix_line()))
            except Exception as e:  # noqa: BLE001
                self.logger.debug('Could not update the tray tooltip: %s', e)

    def _mix_line(self) -> str | None:
        levels = getattr(self, '_chatmix_levels', None)
        if not levels:
            return None
        from arctis_sound_manager.pactl import summarize_mix
        return chatmix_tooltip_line(summarize_mix(levels, list(self._chatmix_channels)))

    @staticmethod
    def _tooltip_text(status: dict, pct: int | None, mix_line: str | None = None) -> str:
        """"Arctis — 95%", or each earbud instead where the headset reports
        them (the combined level is just their minimum), plus the case:
        "Arctis — L 95% · R 100% · Case 42%"."""
        from arctis_sound_manager.battery_summary import buds_text, case_percent

        if pct is None:
            text = 'Arctis Sound Manager'
        else:
            text = f'Arctis — {buds_text(status) or f"{pct}%"}'
        case = case_percent(status) if _show_battery_in_tray() else None
        if case is not None:
            text += f' · {I18n.translate("ui", "headset_tile_case_battery_charge")} {case}%'
        if mix_line:
            text += '\n' + mix_line
        return text

    @staticmethod
    def _extract_battery_percent(status: dict) -> int | None:
        """Pull the headset battery percentage out of a GetStatus payload.

        Returns None when the headset is powered off: the wireless adapter
        keeps reporting a battery percentage even after the headset is
        switched off, so the percentage alone is not a reliable "present"
        signal. We therefore consult headset_power_status in the same status
        category via the shared power_status helper, which normalizes both
        the 'off' and 'offline' vocabularies used across device YAMLs (#124
        only handled 'off', missing Nova Pro Wireless/Elite/Omni and Arctis
        Pro Wireless, which report 'offline'). Original diagnosis and fix by
        @isaki (PR #125).

        When the profile reports a power status at all, only a confirmed ON
        shows the number: the Nova Elite's base answers 'standby' (0x04) for a
        headset that is switched off, with the level at 0, and the tray drew
        "0%" for it (#372, diagnosed by @ziggityzack). A profile with no power
        status keeps showing its level, as before #124.
        """
        if not isinstance(status, dict):
            return None
        for category in status.values():
            if not isinstance(category, dict):
                continue
            bat = category.get('headset_battery_charge')
            if isinstance(bat, dict) and bat.get('type') == 'percentage':
                power = category.get('headset_power_status')
                if isinstance(power, dict) and normalize_power_value(power.get('value')) != HeadsetPower.ON:
                    return None
                try:
                    return int(bat['value'])
                except (KeyError, TypeError, ValueError):
                    return None
        return None

    async def start(self):
        self.logger.info('Starting Systray app.')
        self.tray_icon.show()

        # start (not restart): just ensure filter-chain is up without cutting audio.
        sc.start("filter-chain")

        # Save the current default sink so sig_stop() can restore it.
        # The daemon owns redirect logic (redirect_audio_on_connect / on_disconnect).
        try:
            result = subprocess.run(
                ["pactl", "get-default-sink"], capture_output=True, text=True
            )
            self._previous_default_sink = result.stdout.strip()
        except FileNotFoundError:
            # pactl (pulseaudio-utils) missing — degrade gracefully instead of
            # crashing at startup (#117). Default-sink save/restore is skipped;
            # the system-deps check surfaces the missing package to the user.
            self.logger.warning(
                'pactl not found (install pulseaudio-utils) — '
                'skipping default-sink save/restore'
            )
            self._previous_default_sink = ''

        self.dbus_bus = await MessageBus().connect()

        # Pre-fetch status immediately so the tray menu shows headset info
        # on the very first click (without waiting for the 2s poll cycle).
        self.do_polling = True
        await self.dbus_poll()

        self.app.exec()

    def menu_setup(self) -> None:
        self.menu.clear()
        self._menu_actions = {}
        # Keep explicit Python refs to ALL QActions so PySide6 GC doesn't
        # destroy them before KDE dbusmenu reads them.
        self._menu_action_refs: list = []

        def _add(action):
            self._menu_action_refs.append(action)
            self.menu.addAction(action)
            return action

        def _sep():
            a = self.menu.addSeparator()
            self._menu_action_refs.append(a)
            return a

        # Open App
        self._menu_actions['open_app'] = _add(QAction(I18n.translate('ui', 'open_app')))
        self._menu_actions['open_app'].triggered.connect(self.open_main_window)

        # Profiles
        try:
            from arctis_sound_manager.profile_manager import Profile, active_profile_name
            _sep()
            profiles = Profile.list_all()
            if profiles:
                active = active_profile_name()
                for profile in profiles:
                    marker = "● " if profile.name == active else "    "
                    a = _add(QAction(f"{marker}{profile.name}"))
                    a.triggered.connect(lambda _=False, p=profile: self._on_tray_profile(p))
            else:
                _add(QAction(f"— {I18n.translate('ui', 'no_profiles_saved')} —"))
        except Exception as e:
            self.logger.error('profiles section failed: %s', e, exc_info=True)

        # EQ presets (nested submenu)
        try:
            mode = current_eq_mode()
            label = I18n.translate('ui', 'eq_presets') + f" ({('Sonar' if mode == 'sonar' else 'Custom EQ')})"
            eq_menu = QMenu(label)
            self._menu_action_refs.append(eq_menu)

            if mode == "custom":
                presets = list_custom_presets()
                if presets:
                    for preset_name in presets:
                        a = eq_menu.addAction(f"    {preset_name}")
                        self._menu_action_refs.append(a)
                        a.triggered.connect(
                            lambda _=False, n=preset_name: self._on_tray_eq_preset("custom", "", n)
                        )
                else:
                    eq_menu.addAction(f"— {I18n.translate('ui', 'no_presets_saved')} —")
            else:
                no_presets_label = f"— {I18n.translate('ui', 'no_presets_saved')} —"
                for ch_key, _ch_label in SONAR_CHANNELS:
                    ch_menu = QMenu(I18n.translate('ui', ch_key))
                    self._menu_action_refs.append(ch_menu)
                    favs = list_sonar_channel_presets(ch_key)
                    if favs:
                        active = get_sonar_active_preset(ch_key)
                        for preset_name in favs:
                            marker = "● " if preset_name == active else "    "
                            a = ch_menu.addAction(f"{marker}{preset_name}")
                            self._menu_action_refs.append(a)
                            a.triggered.connect(
                                lambda _=False, ch=ch_key, n=preset_name: self._on_tray_eq_preset("sonar", ch, n)
                            )
                    else:
                        ch_menu.addAction(no_presets_label)
                    eq_menu.addMenu(ch_menu)

            _sep()
            self.menu.addMenu(eq_menu)
        except Exception as e:
            self.logger.error('EQ presets section failed: %s', e, exc_info=True)

        # Per-game preset choice (only while a game is detected)
        try:
            self._add_game_preset_menu()
        except Exception as e:
            self.logger.error('game preset section failed: %s', e, exc_info=True)

        # Reclaim audio (move misrouted app streams back to the headset)
        _sep()
        self._menu_actions['reclaim_audio'] = _add(QAction(I18n.translate('ui', 'reclaim_audio')))
        self._menu_actions['reclaim_audio'].triggered.connect(self._on_reclaim_audio)

        # Output Routing (per-channel physical sink selection)
        try:
            import pulsectl
            import json as _json
            from pathlib import Path as _Path
            _outputs_file = _Path.home() / ".config" / "arctis_manager" / "channel_output_devices.json"
            _ch_outputs: dict = {}
            if _outputs_file.exists():
                try:
                    _ch_outputs = _json.loads(_outputs_file.read_text())
                except Exception:
                    pass

            from arctis_sound_manager.pw_utils import is_external_output_sink
            with pulsectl.Pulse("asm-tray-routing") as _pulse:
                _sinks = _pulse.sink_list()
            # ALSA and Bluetooth outputs, minus the SteelSeries headset (#134)
            _physical_sinks = [s for s in _sinks if is_external_output_sink(s)]

            _routing_menu = QMenu(I18n.translate('ui', 'output_routing'))
            self._menu_action_refs.append(_routing_menu)

            _ch_labels = [
                ("game", I18n.translate("ui", "game")),
                ("chat", I18n.translate("ui", "chat")),
                ("media", I18n.translate("ui", "media")),
            ]
            try:
                from arctis_sound_manager.settings import GeneralSettings
                if bool(GeneralSettings.read_from_file().aux_enabled):
                    _ch_labels.append(("aux", I18n.translate("ui", "aux")))
            except Exception:
                pass
            _default_label = I18n.translate("ui", "default_output")
            for _ch_key, _ch_label in _ch_labels:
                _ch_menu = QMenu(_ch_label)
                self._menu_action_refs.append(_ch_menu)
                _current_sink = _ch_outputs.get(_ch_key, "")

                _a_def = _ch_menu.addAction(("● " if not _current_sink else "    ") + _default_label)
                self._menu_action_refs.append(_a_def)
                _a_def.triggered.connect(
                    lambda _=False, ch=_ch_key: self._on_tray_channel_output(ch, "")
                )

                for _snk in _physical_sinks:
                    _nick = _snk.proplist.get("node.description") or _snk.proplist.get("node.nick") or _snk.name
                    _marker = "● " if _snk.name == _current_sink else "    "
                    _a = _ch_menu.addAction(f"{_marker}{_nick}")
                    self._menu_action_refs.append(_a)
                    _a.triggered.connect(
                        lambda _=False, ch=_ch_key, name=_snk.name: self._on_tray_channel_output(ch, name)
                    )

                _routing_menu.addMenu(_ch_menu)

            _sep()
            self.menu.addMenu(_routing_menu)
        except Exception as _e:
            self.logger.debug('Output routing section failed: %s', _e)

        shortcuts = _add(QAction(I18n.translate('ui', 'device_shortcuts') + '…'))
        # Leave the tray menu's activation handler before opening a modal dialog.
        shortcuts.triggered.connect(lambda: QTimer.singleShot(0, self._open_device_shortcuts))

        # Maintenance (restart the audio engine / ASM daemon without a
        # terminal — there is no systemctl/dinitctl service name a user can
        # discover on their own, and some fixes (regenerated PipeWire configs)
        # only take effect after a filter-chain restart).
        try:
            _maint_menu = QMenu(I18n.translate('ui', 'maintenance_menu'))
            self._menu_action_refs.append(_maint_menu)

            _a_engine = _maint_menu.addAction(I18n.translate('ui', 'restart_audio_engine'))
            self._menu_action_refs.append(_a_engine)
            _a_engine.triggered.connect(self._on_restart_audio_engine)

            _a_asm = _maint_menu.addAction(I18n.translate('ui', 'restart_asm'))
            self._menu_action_refs.append(_a_asm)
            _a_asm.triggered.connect(self._on_restart_asm)

            _a_regen = _maint_menu.addAction(I18n.translate('ui', 'regenerate_audio_configs'))
            self._menu_action_refs.append(_a_regen)
            _a_regen.triggered.connect(self._on_regenerate_audio_configs)

            # Not service actions: they stay enabled without a service manager.
            _a_report = _maint_menu.addAction(I18n.translate('ui', 'report_problem_now'))
            self._menu_action_refs.append(_a_report)
            _a_report.triggered.connect(self._on_report_problem_now)

            _a_probe = _maint_menu.addAction(I18n.translate('ui', 'probe_menu'))
            self._menu_action_refs.append(_a_probe)
            _a_probe.triggered.connect(self._on_open_probe_assistant)

            if not sc.manager_available():
                # No systemctl/dinitctl at all — grey the entries out instead of
                # letting them fail silently when clicked.
                _unavailable_tip = I18n.translate('ui', 'service_manager_unavailable')
                for _a in (_a_engine, _a_asm, _a_regen):
                    _a.setEnabled(False)
                    _a.setToolTip(_unavailable_tip)

            _sep()
            self.menu.addMenu(_maint_menu)
        except Exception as e:
            self.logger.error('Maintenance section failed: %s', e, exc_info=True)

        # Headset status (power only)
        for _, status_obj in self.last_device_status.items():
            if not status_obj:
                continue
            power = status_obj.get('headset_power_status')
            if power:
                _sep()
                self._menu_actions['headset_status'] = _add(QAction(
                    f"{I18n.translate('ui', 'headset_status')}: "
                    f"{I18n.translate('status_values', power['value'])}"
                ))

        _sep()

        # Exit
        self._menu_actions['exit'] = _add(QAction(I18n.translate('ui', 'exit')))
        self._menu_actions['exit'].triggered.connect(self.sig_stop)

    def _on_tray_profile(self, profile) -> None:
        from arctis_sound_manager.profile_manager import apply_profile
        apply_profile(profile)
        # Rebuild menu to update active marker
        self.menu_setup()
        # Note: EQ re-apply only happens when GUI is open

    def _on_tray_eq_preset(self, mode: str, channel: str, name: str) -> None:
        if mode == "custom":
            ok = apply_custom_preset(name)
            if not ok:
                self.logger.warning("Custom preset '%s' not found", name)
        else:
            if self._sonar_applier.is_running():
                return
            self.tray_icon.setToolTip(
                f"{I18n.translate('ui', 'applying_preset')} {name}"
            )
            self._sonar_applier.apply(channel, name)

    def _add_game_preset_menu(self) -> None:
        watcher = self._game_preset_watcher
        game = watcher.current_game if watcher is not None else None
        if game is None:
            return
        from arctis_sound_manager import game_presets as gp
        from PySide6.QtGui import QActionGroup
        if not gp.is_enabled():
            return
        has_entry, forced = gp.get_association(game.key)
        sub = QMenu(I18n.translate('ui', 'preset_for_game').format(game=game.title))
        self._menu_action_refs.append(sub)
        group = QActionGroup(sub)
        group.setExclusive(True)
        self._menu_action_refs.append(group)

        def _choice(label: str, checked: bool, automatic: bool, preset: str | None) -> None:
            a = sub.addAction(label)
            a.setCheckable(True)
            a.setChecked(checked)
            group.addAction(a)
            self._menu_action_refs.append(a)
            a.triggered.connect(
                lambda _=False, au=automatic, p=preset: self._on_game_preset_choice(game, p, au)
            )

        _choice(I18n.translate('ui', 'preset_automatic'), not has_entry, True, None)
        _choice(I18n.translate('ui', 'preset_do_not_change'), has_entry and forced is None, False, None)
        favs = list_sonar_channel_presets('game')
        if favs:
            sep = sub.addSeparator()
            self._menu_action_refs.append(sep)
        for name in favs:
            _choice(name, has_entry and forced == name, False, name)
        self.menu.addMenu(sub)

    def _on_game_preset_choice(self, game, preset: str | None, automatic: bool) -> None:
        try:
            from arctis_sound_manager import game_presets as gp
            gp.set_association(game.key, game.title, preset, automatic=automatic)
            if self._game_preset_watcher is not None:
                self._game_preset_watcher.association_changed()
        except Exception as e:
            self.logger.warning("Could not save game preset choice: %s", e)

    @Slot(str)
    def _show_notification(self, message: str) -> None:
        self.tray_icon.showMessage(
            "Arctis Sound Manager", message, QSystemTrayIcon.MessageIcon.Information, 4000
        )

    def _open_device_shortcuts(self) -> None:
        if not self.is_stopping():
            window = getattr(getattr(self, '_main_app', None), 'main_window', None)
            self._shortcuts.edit(window if window and window.isVisible() else None)

    def _on_reclaim_audio(self) -> None:
        try:
            from arctis_sound_manager.pw_utils import reclaim_misrouted_streams
            count, _names = reclaim_misrouted_streams()
            title = "Arctis Sound Manager"
            if count > 0:
                body = f"{count} — {I18n.translate('ui', 'reclaim_audio_done')}"
            else:
                body = I18n.translate('ui', 'reclaim_audio_none')
            self.tray_icon.showMessage(
                title, body, QSystemTrayIcon.MessageIcon.Information, 4000,
            )
        except Exception as e:
            self.logger.error('_on_reclaim_audio failed: %s', e, exc_info=True)

    def _run_maintenance_action(self, func, progress_key: str, done_key: str, failed_key: str) -> None:
        """Run *func* (a zero-arg callable returning bool) in the background
        and report the outcome via tray notifications — success and failure
        both surfaced, never a silent no-op. *func* must go through
        service_control exclusively (never call systemctl/dinitctl/pipewire
        directly) so it works identically on systemd and dinit.

        The ``manager_available()`` check here is defense-in-depth: menu_setup()
        already disables the triggering QAction when no service manager is
        present, but the menu is only rebuilt when it opens, so re-check here
        too rather than relying solely on that stale-by-construction state.
        """
        title = "Arctis Sound Manager"
        if not sc.manager_available():
            self.tray_icon.showMessage(
                title, I18n.translate('ui', 'service_manager_unavailable'),
                QSystemTrayIcon.MessageIcon.Warning, 5000,
            )
            return

        self.tray_icon.showMessage(
            title, I18n.translate('ui', progress_key),
            QSystemTrayIcon.MessageIcon.Information, 3000,
        )

        # `done` MUST be connected to a bound method of self (a QObject living
        # in the UI thread) so Qt resolves the AutoConnection to a
        # QueuedConnection and runs the slot on the UI thread. Connecting a
        # local function instead gives a context-less functor, which Qt treats
        # as a DirectConnection — the slot would then run in the worker thread
        # and call tray_icon.showMessage() off the UI thread (issue #126
        # territory). Hence the outcome keys ride on the signal rather than
        # being captured in a closure.
        worker = _ServiceActionWorker(func, done_key, failed_key)
        self._maintenance_workers.append(worker)
        worker.done.connect(self._on_maintenance_done)
        # Drop our reference only once run() has actually returned: `done` is
        # emitted from inside run(), so releasing it there could destroy a
        # still-running QThread ("Destroyed while thread is still running").
        # Same split as _SafeModeResetWorker in gui/sonar_page.py.
        worker.finished.connect(self._on_maintenance_worker_finished)
        worker.start()

    @Slot(bool, str, str)
    def _on_maintenance_done(self, ok: bool, done_key: str, failed_key: str) -> None:
        """Report a maintenance action's outcome — runs on the UI thread."""
        key = done_key if ok else failed_key
        icon = (QSystemTrayIcon.MessageIcon.Information if ok
                else QSystemTrayIcon.MessageIcon.Warning)
        self.tray_icon.showMessage(
            "Arctis Sound Manager", I18n.translate('ui', key), icon, 4000,
        )

    @Slot()
    def _on_maintenance_worker_finished(self) -> None:
        """Release finished workers (UI thread, after their run() returned).

        Sweeps by ``isFinished()`` rather than identifying the emitter through
        ``sender()``: sender() is only meaningful inside a genuine Qt signal
        emission, and a maintenance action is a rare, user-triggered event, so
        there is at most a handful of workers to scan.
        """
        still_running = []
        for worker in self._maintenance_workers:
            if worker.isFinished():
                worker.deleteLater()
            else:
                still_running.append(worker)
        self._maintenance_workers = still_running

    def _on_restart_audio_engine(self) -> None:
        # The common case: apply a regenerated filter-chain config without
        # touching the daemon or pipewire itself.
        def _do() -> bool:
            # Restarting the engine still tears the channels down for a few
            # seconds. Put the apps back afterwards rather than leaving them
            # wherever PipeWire parked them, which is how a maintenance action
            # ended up silently moving the user's game to another channel.
            from arctis_sound_manager.audio_reconfig import audio_reconfiguration
            with audio_reconfiguration():
                return sc.restart("filter-chain", timeout=20)

        self._run_maintenance_action(
            _do,
            'restart_audio_engine_progress', 'restart_audio_engine_done', 'restart_audio_engine_failed',
        )

    def _on_report_problem_now(self) -> None:
        """Snapshot the live audio state, then open the report dialog with it.

        The snapshot is taken here, at click time and before the dialog builds
        its text, so the report shows what was playing while the problem was
        happening instead of an idle system (#444).
        """
        try:
            from arctis_sound_manager.bug_reporter import collect_live_snapshot
            from arctis_sound_manager.gui.report_dialog import ReportBugDialog
            snapshot = collect_live_snapshot()
            self._report_dialog = ReportBugDialog(live_snapshot=snapshot)
            self._report_dialog.show()
        except Exception as e:
            self.logger.error('Report a problem now failed: %s', e, exc_info=True)

    def _on_open_probe_assistant(self) -> None:
        """Open the "Help map your headset" probe assistant."""
        try:
            from arctis_sound_manager.gui.probe_dialog import ProbeDialog
            self._probe_dialog = ProbeDialog(status=self.last_device_status or None)
            self._probe_dialog.show()
        except Exception as e:
            self.logger.error('Probe assistant failed: %s', e, exc_info=True)

    def _on_restart_asm(self) -> None:
        def _do() -> bool:
            services = ["arctis-manager", "filter-chain"]
            # Only include arctis-video-router if it was actually running —
            # restarting (and thereby starting) a service the user never
            # enabled would be a surprise side effect.
            if sc.is_active("arctis-video-router"):
                services.append("arctis-video-router")
            # Restarting arctis-manager destroys and recreates the Arctis_*
            # loopbacks, so this displaces streams exactly like a filter-chain
            # restart does and needs the same put-them-back pass.
            from arctis_sound_manager.audio_reconfig import audio_reconfiguration
            with audio_reconfiguration():
                return sc.restart(*services, timeout=20)

        self._run_maintenance_action(
            _do, 'restart_asm_progress', 'restart_asm_done', 'restart_asm_failed',
        )

    def _on_regenerate_audio_configs(self) -> None:
        def _do() -> bool:
            # check_and_fix_stale_configs() is the same repair routine the
            # daemon runs at startup and the GUI runs when the Sonar page
            # opens: it regenerates any Sonar EQ / HeSuVi filter-chain config
            # that is missing or stale (including calling
            # ensure_sonar_eq_configs() internally when in Sonar EQ mode).
            # We restart filter-chain unconditionally afterwards regardless
            # of whether anything was actually detected as stale, since the
            # user explicitly asked for "regenerate configs" — a restart is
            # the whole point of the button.
            #
            # If needs_pw_restart comes back True (a rare legacy-install
            # migration that removes a duplicate static HeSuVi node), we
            # deliberately do NOT restart pipewire itself here: that remains
            # reserved for the normal GUI/daemon startup path, since
            # restarting pipewire tears down every audio client system-wide —
            # far more disruptive than what this button promises.
            from arctis_sound_manager.sonar_to_pipewire import \
                check_and_fix_stale_configs
            check_and_fix_stale_configs()
            from arctis_sound_manager.audio_reconfig import audio_reconfiguration
            with audio_reconfiguration():
                return sc.restart("filter-chain", timeout=20)

        self._run_maintenance_action(
            _do, 'regenerate_audio_configs_progress', 'regenerate_audio_configs_done',
            'regenerate_audio_configs_failed',
        )

    def _on_tray_channel_output(self, channel: str, sink_name: str) -> None:
        try:
            import json as _json
            from pathlib import Path as _Path
            _outputs_file = _Path.home() / ".config" / "arctis_manager" / "channel_output_devices.json"
            _ch_outputs: dict = {}
            if _outputs_file.exists():
                try:
                    _ch_outputs = _json.loads(_outputs_file.read_text())
                except Exception:
                    pass
            if sink_name:
                _ch_outputs[channel] = sink_name
            else:
                _ch_outputs.pop(channel, None)
            _outputs_file.parent.mkdir(parents=True, exist_ok=True)
            _tmp = _outputs_file.with_suffix(".tmp")
            _tmp.write_text(_json.dumps(_ch_outputs))
            _tmp.replace(_outputs_file)
        except Exception as e:
            self.logger.warning("Failed to save channel output: %s", e)
        self.menu_setup()

    @Slot(bool, str, str)
    def _on_sonar_preset_applied(self, ok: bool, channel: str, name: str) -> None:
        if ok:
            self.tray_icon.setToolTip("Arctis Sound Manager")
            self.menu_setup()
            try:
                if hasattr(self, '_main_app'):
                    self._main_app._equalizer_page._sonar_page.notify_external_preset_change(
                        channel, name
                    )
            except Exception as e:
                self.logger.warning("Could not refresh sonar page after tray apply: %s", e)
        else:
            self.tray_icon.setToolTip(
                f"{I18n.translate('ui', 'preset_apply_failed')}: {name}"
            )

    def is_stopping(self):
        return hasattr(self, '_stopping') and self._stopping

    def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        # Trigger = left single-click. Open (or raise) the main GUI window.
        # Context (right-click) is handled by the attached context menu.
        #
        # Hand the work back to the event loop instead of doing it here. This
        # slot runs inside KStatusNotifierItem::activate() — a D-Bus call the
        # tray host is still on the stack for. Building the main window is slow
        # enough that Qt processes events underneath it, and a status poll that
        # lands there hides the battery item, which deletes the very
        # KStatusNotifierItem whose activate() we are standing in. Returning
        # into freed memory killed the whole app with SIGSEGV: window, tray
        # icon and all, which reads from the outside as "it just closed".
        if reason == QSystemTrayIcon.ActivationReason.Trigger:
            QTimer.singleShot(0, self.open_main_window)

    def _ensure_main_app(self):
        """The one main window, built at most once.

        `hasattr(self, '_main_app')` alone was not a guard: the attribute is
        only set once QMainApp() returns, and building it takes seconds during
        which Qt keeps processing events. A tray click or a "show" from a
        second asm-gui landing in that gap saw no window and built another —
        two windows, two Clips pages, two rolling captures, two Alt+F bindings
        saving to the same file name (one truncating the other into a
        one-second clip), and a capture nobody could stop because only the
        last-assigned window was reachable from here. So the build is fenced by
        a flag, and a caller that arrives mid-build gets None and must come
        back once the build is done.
        """
        app = getattr(self, '_main_app', None)
        if app is not None:
            return app
        if getattr(self, '_building_main_app', False):
            return None
        self._building_main_app = True
        try:
            self._main_app = QMainApp(self.app, self.logger.level, shortcuts=self._shortcuts)
        finally:
            self._building_main_app = False
        return self._main_app

    def arm_background_pages(self) -> None:
        """Build the main window, hidden, when a page has work to do while
        the window is closed — today that is Clips (global shortcut, rolling
        capture). Nothing is built when the feature is off.

        This is the only background build: the window is no longer prebuilt
        for a quicker first open (it cost ~120 MB of resident memory in a tray
        that is mostly never opened). Every other path that needs the window
        goes through open_main_window(), which builds it on demand, or guards
        on `_main_app` being absent.
        """
        if getattr(self, '_main_app', None) is not None or self.is_stopping():
            return
        try:
            from arctis_sound_manager.gui import clips_setup
            clips = clips_setup.clips_active()
        except Exception:  # noqa: BLE001 — no answer means no Clips
            clips = False
        if not clips:
            # Device shortcuts do not need any of the window's pages.
            self._shortcuts.reload()
            return
        self._ensure_main_app()

    def open_main_window(self):
        building = getattr(self, '_main_app', None) is None
        if building:
            # The build takes seconds; say so rather than look frozen.
            QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
            QApplication.processEvents()
        try:
            app = self._ensure_main_app()
        finally:
            if building:
                QApplication.restoreOverrideCursor()
        if app is None:
            # Asked while the window is still being built (see
            # _ensure_main_app). Show it once that finishes rather than build
            # a second one.
            from PySide6.QtCore import QTimer
            QTimer.singleShot(200, self.open_main_window)
            return

        app.main_window.show()
        app.main_window.raise_()
        app.main_window.activateWindow()

    def _check_upgraded_under_us(self) -> None:
        """Restart on an upgrade that landed while this process was running."""
        from arctis_sound_manager.runtime_staleness import upgraded_under_us
        new_version = upgraded_under_us()
        if not new_version:
            return
        self.restart_on_new_code(f"upgraded to {new_version}")

    def restart_on_new_code(self, reason: str) -> None:
        """Replace this process with one running the code now on disk.

        Reached from the staleness poll above and from the package scriptlet
        knocking on the single-instance socket (`asm-gui --restart`). The poll
        stops first: the answer cannot change back. The window, when it was built, has
        things to release before the exec (the capture's portal session, the
        encoder) and knows how — hand it over. A tray whose window was never
        opened has nothing of the sort and restarts directly: that is the
        common case, and calling the window's method on the tray there is
        what crashed every tray on the 1.4.28 upgrade (#277).
        """
        timer = getattr(self, '_staleness_timer', None)
        if timer is not None:
            timer.stop()
        main_app = getattr(self, '_main_app', None)
        if main_app is not None:
            main_app.restart_on_new_code(reason)
            return
        self.logger.info("%s — restarting on the new code", reason)
        from arctis_sound_manager.runtime_staleness import restart_gui
        restart_gui()

    def import_preset_url(self, url: str) -> None:
        """Handle an arctis-asm:// deep link — dispatch to the preset or theme import flow."""
        from arctis_sound_manager.gui.theme_share import is_theme_link

        if is_theme_link(url):
            self._import_theme_url(url)
            return

        self.open_main_window()
        from PySide6.QtCore import QTimer

        def _open_dialog():
            from arctis_sound_manager.gui.preset_import_dialog import PresetImportDialog
            parent = self._main_app.main_window if hasattr(self, '_main_app') else None
            dlg = PresetImportDialog("game", parent)
            dlg._url_edit.setText(url)
            QTimer.singleShot(100, dlg._on_import)
            dlg.exec()

        QTimer.singleShot(300, _open_dialog)

    def _import_theme_url(self, url: str) -> None:
        """Handle an arctis-asm://import-theme deep link: save + apply the theme."""
        self.open_main_window()
        from PySide6.QtCore import QTimer
        from PySide6.QtWidgets import QMessageBox

        def _do_import():
            from arctis_sound_manager.gui.theme import save_user_theme
            from arctis_sound_manager.gui.theme_share import ThemeImportError, decode_theme_link

            parent = self._main_app.main_window if hasattr(self, '_main_app') else None
            try:
                parsed = decode_theme_link(url)
                theme_id = save_user_theme(parsed["name"], parsed["colors"])
                if hasattr(self, '_main_app'):
                    if hasattr(self._main_app, '_device_page'):
                        self._main_app._device_page.refresh_theme_combo(theme_id)
                    self._main_app._apply_theme(theme_id)
                QMessageBox.information(
                    parent,
                    I18n.translate("ui", "theme_import_success_title"),
                    I18n.translate("ui", "theme_import_success_msg").format(name=parsed["name"]),
                )
            except ThemeImportError as e:
                QMessageBox.critical(
                    parent,
                    I18n.translate("ui", "theme_import_error_title"),
                    str(e),
                )
            except Exception as e:
                self.logger.warning("Failed to import theme from URL: %s", e)
                QMessageBox.critical(
                    parent,
                    I18n.translate("ui", "theme_import_error_title"),
                    str(e),
                )

        QTimer.singleShot(300, _do_import)

    def stop_on_signal(self) -> None:
        """SIGTERM/SIGINT: quit without waiting on the services (#478).

        At logout systemd sends SIGTERM to the tray while it holds the
        daemon's own stop job back until the tray is gone
        (``arctis-manager.service`` is ordered ``Before=`` it). A blocking
        ``systemctl stop arctis-manager`` from here then waits on a job that
        waits on us, until systemd SIGKILLs the tray 10 s later — on every
        logout and shutdown. The stop is queued instead, and the steps that
        only make sense once the daemon is down (re-asserting the redirect
        target) are left to the daemon's own shutdown redirect.
        """
        self._stop_without_waiting = True
        self.sig_stop()

    @Slot()
    def sig_stop(self):
        if self.is_stopping():
            return
        no_wait = getattr(self, '_stop_without_waiting', False)

        if hasattr(self, '_main_app'):
            self._main_app.sig_stop()

        self._stopping = True
        self.logger.debug('Received shutdown signal, shutting down.')

        # On quit we either restore the pre-ASM default sink (so EasyEffects or
        # hardware takes over), or — when the user switched "redirect on
        # disconnect" on — route to their chosen device. The daemon's own
        # shutdown redirect already did the latter; it is re-asserted below as
        # a safety net once the services are stopped.
        #
        # With the redirect on, the pre-ASM default is never restored, even
        # when the chosen device cannot be found: that default was captured
        # when the tray started, possibly hours earlier, and on one machine it
        # was a S/PDIF jack with nothing plugged in. Restoring it after "HDMI 0"
        # (the TV's nick while it was off) matched no sink made that jack the
        # configured default, and every stream followed it. The target is
        # resolved like the daemon does (redirect_target): the device, the
        # node.name it last resolved to, the Output channel's device, the best
        # other output.
        redirect_target_name = ''
        redirect_on = False
        try:
            from arctis_sound_manager.settings import GeneralSettings
            gs = GeneralSettings.read_from_file()
            redirect_on = gs.redirect_audio_on_disconnect is True
            if redirect_on and not no_wait:
                import pulsectl
                from arctis_sound_manager.redirect_target import resolve_for_settings
                with pulsectl.Pulse('asm-quit-redirect') as _p:
                    target = resolve_for_settings(gs, _p.sink_list())
                redirect_target_name = target.sink or ''
                if gs.redirect_audio_on_disconnect_device and not target.is_users_choice:
                    self.logger.warning(
                        'redirect device %r matches no output; quitting to %r instead',
                        gs.redirect_audio_on_disconnect_device, redirect_target_name or None)
        except Exception as exc:
            self.logger.debug('could not resolve redirect-on-disconnect device: %r', exc)

        prev = getattr(self, '_previous_default_sink', '')
        if not redirect_on and prev and not prev.startswith(('Arctis_', 'effect_input.')):
            try:
                subprocess.run(
                    ["pactl", "set-default-sink", prev], capture_output=True, timeout=2
                )
            except FileNotFoundError:
                pass  # pactl gone (pulseaudio-utils) — nothing to restore
            except subprocess.TimeoutExpired:
                # PipeWire not answering (#349): leave the default where it
                # is rather than let the timeout kill the tray before quit().
                self.logger.warning('pactl set-default-sink %s timed out', prev)

        # Stop all ASM services and schedule a pipewire restart
        # so the system behaves as if ASM was not installed.
        # sc.stop() applies a timeout internally and never raises (returns False
        # on timeout/missing manager), so no try/except is needed.
        if no_wait:
            sc.stop("arctis-manager", "arctis-video-router", "filter-chain",
                    timeout=3, no_block=True)
            ok = True
        else:
            ok = sc.stop("arctis-manager", "arctis-video-router", "filter-chain", timeout=10)
        if not ok and sc.detect_init() == "systemd":
            # Fallback: a hung unit may need SIGKILL. No portable dinit equivalent,
            # so this stays a direct systemctl call guarded to systemd only.
            self.logger.warning("service stop failed/timed out — killing services")
            # --signal: `systemctl kill` sends SIGTERM by default, which a
            # unit that ignored the stop has already had (#349).
            try:
                subprocess.run(
                    ["systemctl", "--user", "kill", "--signal=SIGKILL",
                     "arctis-manager.service", "arctis-video-router.service", "filter-chain"],
                    capture_output=True, timeout=5,
                )
            except subprocess.TimeoutExpired:
                self.logger.warning("systemctl kill timed out")
        if redirect_target_name:
            # Redirect-on-disconnect is configured. The daemon's shutdown
            # redirect (CoreEngine.stop) already pointed the default at the
            # chosen device *before* removing the Arctis sinks, so the orphaned
            # streams follow it immediately. Skip the pipewire restart here — it
            # would tear the graph down and bounce audio off the target for a
            # few seconds. Re-assert the default synchronously as a safety net;
            # no restart means the switch is instant.
            try:
                subprocess.run(
                    ["pactl", "set-default-sink", redirect_target_name],
                    capture_output=True, timeout=2,
                )
            except FileNotFoundError:
                pass  # pactl gone (pulseaudio-utils) — daemon redirect stands
            except subprocess.TimeoutExpired:
                self.logger.warning('pactl set-default-sink %s timed out', redirect_target_name)
        # No PipeWire restart on the way out, whatever the redirect setting.
        # This used to bounce pipewire, wireplumber and pipewire-pulse "so
        # the graph comes back without ASM's configs" — but the daemon and
        # the filter-chain service are already stopped above, so there is
        # nothing left to drop, and the bounce itself was the damage: every
        # client's PipeWire fd cut at once (plasmashell crashes in
        # QSocketNotifier on that, taking the panel and the launcher with
        # it), a Bluetooth headset dropped and re-paired, and the quantum
        # and codec the user had settled on reset in the process. Exit must
        # leave the audio server exactly as it found it.

        self.app.quit()
