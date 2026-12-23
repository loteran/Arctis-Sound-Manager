# Copyright (C) 2022 Giacomo Furlan (elegos) — original work
# Copyright (C) 2026 loteran — modifications
# SPDX-License-Identifier: GPL-3.0-or-later

import asyncio
import json
import logging
import threading
from concurrent.futures import ThreadPoolExecutor

from dbus_next.aio.message_bus import MessageBus
from dbus_next.constants import MessageType
from dbus_next.message import Message
import shiboken6
from PySide6.QtCore import QObject, Signal, SignalInstance

from arctis_sound_manager.constants import (DBUS_BUS_NAME,
                                            DBUS_CONFIG_INTERFACE_NAME,
                                            DBUS_CONFIG_OBJECT_PATH,
                                            DBUS_SETTINGS_INTERFACE_NAME,
                                            DBUS_SETTINGS_OBJECT_PATH,
                                            DBUS_STATUS_INTERFACE_NAME,
                                            DBUS_STATUS_OBJECT_PATH)


class PersistentBus:
    """One session-bus connection kept by a polling loop for its whole life.

    The GUI's pollers (status, settings, health, the tray) used to open a
    connection for every call: at rest that was some thirty connections a
    minute on the session bus (the #469 class, seen by the behaviour oracle
    and in a user's report, #479). A poller now keeps one; any error drops
    it and the next call opens a fresh one, so a daemon or bus restart still
    recovers. Bound to the event loop it is first used on: each poller keeps
    a single loop for as long as it runs.
    """

    def __init__(self, connect_timeout: float = 5.0):
        self._bus = None
        self._connect_timeout = connect_timeout

    async def call(self, message: Message, timeout: float):
        if self._bus is None or not self._bus.connected:
            self.close()
            # connect() can hang when the bus address points at a stale
            # socket (graphical session crashed): cap it.
            self._bus = await asyncio.wait_for(
                MessageBus().connect(), timeout=self._connect_timeout)
        try:
            return await asyncio.wait_for(self._bus.call(message), timeout=timeout)
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        bus, self._bus = self._bus, None
        if bus is not None:
            try:
                bus.disconnect()
            except Exception:
                pass


async def status_call(bus: PersistentBus, member: str, timeout: float = 5.0) -> dict | None:
    """Call a no-argument JSON method on the daemon's STATUS interface over
    *bus*. None when unreachable, unimplemented or not a JSON object."""
    try:
        reply = await bus.call(Message(
            destination=DBUS_BUS_NAME,
            path=DBUS_STATUS_OBJECT_PATH,
            interface=DBUS_STATUS_INTERFACE_NAME,
            member=member,
            message_type=MessageType.METHOD_CALL,
        ), timeout)
        if reply is None or reply.message_type == MessageType.ERROR:
            return None
        data = json.loads(reply.body[0])
        return data if isinstance(data, dict) else None
    except Exception as e:
        logging.getLogger('DbusWrapper').debug('%s unavailable: %s', member, e)
        return None


def call_status_method(member: str, timeout: float = 5.0) -> dict | None:
    """Blocking call of a no-argument JSON method on the daemon's STATUS interface.

    Returns the decoded dict, or None when the daemon is unreachable, does not
    implement *member* (older daemon) or answers something that is not a JSON
    object. Never raises and never logs above debug: callers use None to
    degrade silently (e.g. hide the health strip). One-shot: opens and closes
    its own connection — a loop calling it should keep a PersistentBus.
    """
    async def _call() -> dict | None:
        bus = PersistentBus(connect_timeout=timeout)
        try:
            return await status_call(bus, member, timeout)
        finally:
            bus.close()
    return asyncio.run(_call())


class DbusWrapper(QObject):
    sig_status = Signal(object)
    # GetHealth payload (dict), or None when the daemon has no GetHealth.
    sig_health = Signal(object)
    sig_settings = Signal(object)
    # Emitted with True the first time a request succeeds, and with False when
    # a streak of consecutive failures suggests the daemon is no longer
    # responding. Lets the UI surface a banner instead of just stalling.
    sig_daemon_alive = Signal(bool)

    logger = logging.getLogger('DbusWrapper')
    _executor = ThreadPoolExecutor(max_workers=4)
    _CONNECT_TIMEOUT_SECONDS = 5.0
    _CALL_TIMEOUT_SECONDS = 5.0
    _DEAD_AFTER_FAILURES = 3

    def __init__(self, parent: QObject|None = None):
        super().__init__(parent)
        self._consecutive_failures = 0
        self._last_alive_state: bool | None = None
        # Shared with the poll thread through a plain dict so that the destroyed
        # handler never touches the (dying) QObject itself.
        health_state: dict = {'stop': None}
        self._health_state = health_state
        self.destroyed.connect(lambda *_: DbusWrapper._set_stop(health_state))

    @staticmethod
    def _set_stop(state: dict) -> None:
        ev = state.get('stop')
        if ev is not None:
            ev.set()

    def _record_success(self):
        self._consecutive_failures = 0
        if self._last_alive_state is not True:
            self._last_alive_state = True
            self.sig_daemon_alive.emit(True)

    def _record_failure(self):
        self._consecutive_failures += 1
        if self._consecutive_failures >= self._DEAD_AFTER_FAILURES and self._last_alive_state is not False:
            self._last_alive_state = False
            self.sig_daemon_alive.emit(False)

    def stop(self):
        self.logger.info("Stopping D-Bus wrapper...")
        self._stopping = True

    def request_status(self, one_time = False, frequency_seconds: int = 1) -> None:
        if hasattr(self, '_stopping'):
            del self._stopping
        self._executor.submit(self.request_status_thread, frequency_seconds=0 if one_time else frequency_seconds)

    # Health polling runs on its own daemon thread rather than the shared
    # 4-worker executor: the status/settings pollers already occupy workers
    # for the whole GUI lifetime and a third endless loop could starve one-shot
    # calls queued behind them.
    _HEALTH_RETRY_WITHOUT_METHOD_SECONDS = 30

    def request_health(self, frequency_seconds: int = 2) -> None:
        """Poll GetHealth and emit sig_health (None if the daemon lacks it).

        Idempotent while a poll is running; stop_health() ends it promptly and
        a later call starts a fresh one.
        """
        cur = self._health_state.get('stop')
        thread = getattr(self, '_health_thread', None)
        if cur is not None and not cur.is_set() and thread is not None and thread.is_alive():
            return
        stop = threading.Event()
        self._health_state['stop'] = stop
        self._health_thread = threading.Thread(
            target=self._health_loop, args=(frequency_seconds, stop),
            name='asm-health-poll', daemon=True)
        self._health_thread.start()

    def stop_health(self) -> None:
        self._set_stop(self._health_state)

    def _health_loop(self, frequency_seconds: int, stop: threading.Event) -> None:
        # One loop and one bus connection for the whole poll (PersistentBus).
        loop = asyncio.new_event_loop()
        bus = PersistentBus()
        try:
            while not stop.is_set():
                data = loop.run_until_complete(status_call(bus, 'GetHealth'))
                # Never signal after stop, nor on a QObject destroyed on the Qt side.
                if stop.is_set() or not shiboken6.isValid(self):
                    return
                try:
                    self.sig_health.emit(data)
                except RuntimeError:
                    return
                stop.wait(frequency_seconds if data is not None
                          else self._HEALTH_RETRY_WITHOUT_METHOD_SECONDS)
        finally:
            bus.close()
            loop.close()

    @staticmethod
    def request_repair_audio(callback) -> None:
        """Call RepairAudio (can take ~10 s) off the UI thread; callback(dict)
        receives {'ok', 'steps', 'error'} and runs on that worker thread."""
        def _run() -> None:
            result = call_status_method('RepairAudio', timeout=40.0)
            callback(result if result is not None
                     else {'ok': False, 'steps': [], 'error': 'unavailable'})
        threading.Thread(target=_run, name='asm-repair-audio', daemon=True).start()

    def request_settings(self, one_time = False, frequency_seconds: int = 1) -> None:
        if hasattr(self, '_stopping'):
            del self._stopping
        self._executor.submit(self.request_settings_thread, frequency_seconds=0 if one_time else frequency_seconds)

    @staticmethod
    def request_list_options(list_name: str, qt_signal: SignalInstance):
        DbusWrapper._executor.submit(DbusWrapper.request_list_options_thread, list_name=list_name, qt_signal=qt_signal)

    @staticmethod
    def request_list_options_thread(list_name: str, qt_signal: SignalInstance):
        asyncio.run(DbusWrapper.request_list_options_async(list_name, qt_signal))

    @staticmethod
    async def request_list_options_async(list_name: str, qt_signal: SignalInstance):
        dbus_bus = None
        try:
            dbus_bus = await MessageBus().connect()
            reply = await dbus_bus.call(Message(
                destination=DBUS_BUS_NAME,
                path=DBUS_SETTINGS_OBJECT_PATH,
                interface=DBUS_SETTINGS_INTERFACE_NAME,
                member='GetListOptions',
                message_type=MessageType.METHOD_CALL,
                signature='s',
                body=[list_name],
            ))

            if reply is None:
                DbusWrapper.logger.error('Error getting settings: no reply')

            elif reply.message_type == MessageType.ERROR:
                DbusWrapper.logger.error('Error getting settings: %s', reply.body)

            else:
                obj = {'name': list_name, 'list': json.loads(reply.body[0]) or []}
                qt_signal.emit(obj)
        except Exception as e:
            DbusWrapper.logger.error('Error in request_list_options: %s', e)
        finally:
            if dbus_bus is not None:
                dbus_bus.disconnect()

    @staticmethod
    def send_eq_command(bands: list[int]) -> None:
        DbusWrapper._executor.submit(DbusWrapper.send_eq_command_thread, bands=bands)

    @staticmethod
    def send_eq_command_thread(bands: list[int]):
        asyncio.run(DbusWrapper.send_eq_command_async(bands))

    @staticmethod
    async def send_eq_command_async(bands: list[int]):
        dbus_bus = None
        try:
            dbus_bus = await MessageBus().connect()
            await dbus_bus.call(Message(
                destination=DBUS_BUS_NAME,
                path=DBUS_SETTINGS_OBJECT_PATH,
                interface=DBUS_SETTINGS_INTERFACE_NAME,
                member='SendEqCommand',
                message_type=MessageType.METHOD_CALL,
                signature='s',
                body=[json.dumps(bands)],
            ))
        except Exception as e:
            DbusWrapper.logger.error('Error in send_eq_command: %s', e)
        finally:
            if dbus_bus is not None:
                dbus_bus.disconnect()

    @staticmethod
    def get_eq_bands(qt_signal: SignalInstance) -> None:
        DbusWrapper._executor.submit(DbusWrapper.get_eq_bands_thread, qt_signal=qt_signal)

    @staticmethod
    def get_eq_bands_thread(qt_signal: SignalInstance):
        asyncio.run(DbusWrapper.get_eq_bands_async(qt_signal))

    @staticmethod
    async def get_eq_bands_async(qt_signal: SignalInstance):
        dbus_bus = None
        try:
            dbus_bus = await MessageBus().connect()
            reply = await dbus_bus.call(Message(
                destination=DBUS_BUS_NAME,
                path=DBUS_SETTINGS_OBJECT_PATH,
                interface=DBUS_SETTINGS_INTERFACE_NAME,
                member='GetEqBands',
                message_type=MessageType.METHOD_CALL,
            ))
            if reply and reply.message_type == MessageType.METHOD_RETURN:
                qt_signal.emit(json.loads(reply.body[0]))
        except Exception as e:
            DbusWrapper.logger.error('Error in get_eq_bands: %s', e)
        finally:
            if dbus_bus is not None:
                dbus_bus.disconnect()

    @staticmethod
    def show_splash() -> None:
        DbusWrapper._executor.submit(DbusWrapper.show_splash_thread)

    @staticmethod
    def show_splash_thread():
        asyncio.run(DbusWrapper.show_splash_async())

    @staticmethod
    async def show_splash_async():
        dbus_bus = None
        try:
            dbus_bus = await MessageBus().connect()
            await dbus_bus.call(Message(
                destination=DBUS_BUS_NAME,
                path=DBUS_SETTINGS_OBJECT_PATH,
                interface=DBUS_SETTINGS_INTERFACE_NAME,
                member='ShowSplash',
                message_type=MessageType.METHOD_CALL,
            ))
        except Exception as e:
            DbusWrapper.logger.debug('ShowSplash: %s', e)
        finally:
            if dbus_bus is not None:
                dbus_bus.disconnect()

    @staticmethod
    def change_setting(name: str, value: int|bool|str) -> None:
        DbusWrapper._executor.submit(DbusWrapper.change_setting_thread, name=name, value=value)

    @staticmethod
    def change_setting_thread(name: str, value: int|bool|str):
        asyncio.run(DbusWrapper.change_setting_async(name, value))

    @staticmethod
    async def change_setting_async(name: str, value: int|bool|str):
        dbus_bus = None
        try:
            dbus_bus = await MessageBus().connect()
            await dbus_bus.call(Message(
                destination=DBUS_BUS_NAME,
                path=DBUS_SETTINGS_OBJECT_PATH,
                interface=DBUS_SETTINGS_INTERFACE_NAME,
                member='SetSetting',
                message_type=MessageType.METHOD_CALL,
                signature='ss',
                body=[name, json.dumps(value)],
            ))
        except Exception as e:
            DbusWrapper.logger.error('Error in change_setting: %s', e)
        finally:
            if dbus_bus is not None:
                dbus_bus.disconnect()

    @staticmethod
    def set_weather_settings(enabled: bool, location: str, units: str, callback) -> None:
        """Call SetWeatherSettings D-Bus method and invoke callback(result_dict)."""
        DbusWrapper._executor.submit(
            DbusWrapper._set_weather_thread, enabled=enabled, location=location,
            units=units, callback=callback,
        )

    @staticmethod
    def _set_weather_thread(enabled: bool, location: str, units: str, callback) -> None:
        asyncio.run(DbusWrapper._set_weather_async(enabled, location, units, callback))

    @staticmethod
    async def _set_weather_async(enabled: bool, location: str, units: str, callback) -> None:
        dbus_bus = None
        try:
            dbus_bus = await MessageBus().connect()
            reply = await dbus_bus.call(Message(
                destination=DBUS_BUS_NAME,
                path=DBUS_SETTINGS_OBJECT_PATH,
                interface=DBUS_SETTINGS_INTERFACE_NAME,
                member='SetWeatherSettings',
                message_type=MessageType.METHOD_CALL,
                signature='bss',
                body=[enabled, location, units],
            ))
            result = json.loads(reply.body[0]) if reply.body else {"ok": False}
            callback(result)
        except Exception as e:
            DbusWrapper.logger.error('Error in set_weather_settings: %s', e)
            callback({"ok": False, "error": str(e)})
        finally:
            if dbus_bus is not None:
                dbus_bus.disconnect()

    def request_status_thread(self, frequency_seconds: int):
        asyncio.run(self.dbus_request_async(
            self.sig_status,
            frequency_seconds,
            DBUS_BUS_NAME,
            DBUS_STATUS_OBJECT_PATH,
            DBUS_STATUS_INTERFACE_NAME,
            'GetStatus',
        ))

    def request_settings_thread(self, frequency_seconds: int):
        asyncio.run(self.dbus_request_async(
            self.sig_settings,
            frequency_seconds,
            DBUS_BUS_NAME,
            DBUS_SETTINGS_OBJECT_PATH,
            DBUS_SETTINGS_INTERFACE_NAME,
            'GetSettings',
        ))

    async def dbus_request_async(self, sig: SignalInstance, freq: int, destination: str, path: str, interface: str, member: str):
        # One connection for the whole poll, not one per call (PersistentBus).
        bus = PersistentBus(connect_timeout=self._CONNECT_TIMEOUT_SECONDS)
        try:
            while not hasattr(self, '_stopping'):
                try:
                    reply = await bus.call(Message(
                        destination=destination,
                        path=path,
                        interface=interface,
                        member=member,
                        message_type=MessageType.METHOD_CALL
                    ), self._CALL_TIMEOUT_SECONDS)

                    if reply is None:
                        self.logger.error('Error getting settings: no reply')
                        self._record_failure()
                    elif reply.message_type == MessageType.ERROR:
                        self.logger.error('Error getting settings: %s', reply.body)
                        self._record_failure()
                    else:
                        sig.emit(json.loads(reply.body[0]) or {})
                        self._record_success()
                except asyncio.TimeoutError:
                    self.logger.warning(
                        f'D-Bus {member} timed out after {self._CALL_TIMEOUT_SECONDS}s — daemon unresponsive?'
                    )
                    self._record_failure()
                except Exception as e:
                    self.logger.error('Error in dbus_request: %s', e)
                    self._record_failure()

                if freq == 0:
                    return

                # Not time.sleep: the loop must keep serving the connection.
                await asyncio.sleep(freq)
        finally:
            bus.close()

    @staticmethod
    def reload_configs() -> None:
        """Tell the daemon to re-scan USB and re-configure virtual sinks."""
        DbusWrapper._executor.submit(DbusWrapper._reload_configs_thread)

    @staticmethod
    def _reload_configs_thread() -> None:
        asyncio.run(DbusWrapper._reload_configs_async())

    @staticmethod
    async def _reload_configs_async() -> None:
        dbus_bus = None
        try:
            dbus_bus = await MessageBus().connect()
            await dbus_bus.call(Message(
                destination=DBUS_BUS_NAME,
                path=DBUS_CONFIG_OBJECT_PATH,
                interface=DBUS_CONFIG_INTERFACE_NAME,
                member='ReloadConfigs',
                message_type=MessageType.METHOD_CALL,
            ))
        except Exception as e:
            DbusWrapper.logger.error('Error in reload_configs: %s', e)
        finally:
            if dbus_bus is not None:
                dbus_bus.disconnect()

    @staticmethod
    async def _apply_channel_outputs_async() -> None:
        dbus_bus = None
        try:
            dbus_bus = await MessageBus().connect()
            await dbus_bus.call(Message(
                destination=DBUS_BUS_NAME,
                path=DBUS_CONFIG_OBJECT_PATH,
                interface=DBUS_CONFIG_INTERFACE_NAME,
                member='ApplyChannelOutputs',
                message_type=MessageType.METHOD_CALL,
            ))
        except Exception as e:
            DbusWrapper.logger.error('Error in apply_channel_outputs: %s', e)
        finally:
            if dbus_bus is not None:
                dbus_bus.disconnect()

    @staticmethod
    def apply_channel_outputs() -> None:
        """Ask the daemon to re-link the channels to their saved devices.

        The daemon owns routing: only it has the device_state the enforcement
        passes resolve the headset through, so calling them in this process
        would link nothing at all.
        """
        DbusWrapper._executor.submit(
            lambda: asyncio.run(DbusWrapper._apply_channel_outputs_async())
        )

    @staticmethod
    async def _recreate_loopbacks_async() -> None:
        dbus_bus = None
        try:
            dbus_bus = await MessageBus().connect()
            await dbus_bus.call(Message(
                destination=DBUS_BUS_NAME,
                path=DBUS_CONFIG_OBJECT_PATH,
                interface=DBUS_CONFIG_INTERFACE_NAME,
                member='RecreateLoopbacks',
                message_type=MessageType.METHOD_CALL,
            ))
        except Exception as e:
            DbusWrapper.logger.error('Error in recreate_loopbacks: %s', e)
        finally:
            if dbus_bus is not None:
                dbus_bus.disconnect()

    @staticmethod
    def recreate_loopbacks() -> None:
        """Tell the daemon to recreate the Arctis_* virtual-sink loopbacks
        (fresh pw-loopback processes) so they relink to the freshly recreated
        Sonar EQ nodes. Fire-and-forget, off the UI thread."""
        DbusWrapper._executor.submit(
            lambda: asyncio.run(DbusWrapper._recreate_loopbacks_async())
        )

    @staticmethod
    def recreate_loopbacks_sync() -> bool:
        """Synchronous variant for worker threads that must sequence
        'restart filter-chain → wait for EQ node → recreate loopbacks → restore
        streams'. Blocks until the D-Bus call completes. Returns False on error.
        MUST be called off the Qt UI thread (e.g. from an _ApplyWorker)."""
        try:
            asyncio.run(DbusWrapper._recreate_loopbacks_async())
            return True
        except Exception as e:
            DbusWrapper.logger.error('Error in recreate_loopbacks_sync: %s', e)
            return False

    @staticmethod
    async def _recreate_loopbacks_game_media_async() -> None:
        dbus_bus = None
        try:
            dbus_bus = await MessageBus().connect()
            await dbus_bus.call(Message(
                destination=DBUS_BUS_NAME,
                path=DBUS_CONFIG_OBJECT_PATH,
                interface=DBUS_CONFIG_INTERFACE_NAME,
                member='RecreateLoopbacksGameMedia',
                message_type=MessageType.METHOD_CALL,
            ))
        except Exception as e:
            DbusWrapper.logger.error('Error in recreate_loopbacks_game_media: %s', e)
        finally:
            if dbus_bus is not None:
                dbus_bus.disconnect()

    @staticmethod
    def recreate_loopbacks_game_media() -> None:
        """Recreate only Game and Media loopbacks (Chat is preserved).
        Fire-and-forget, off the UI thread."""
        DbusWrapper._executor.submit(
            lambda: asyncio.run(DbusWrapper._recreate_loopbacks_game_media_async())
        )

    @staticmethod
    def recreate_loopbacks_game_media_sync() -> bool:
        """Synchronous variant: recreate Game+Media only, Chat stays alive.
        Keeps Arctis_Chat in Discord's device list across filter-chain restarts.
        MUST be called off the Qt UI thread."""
        try:
            asyncio.run(DbusWrapper._recreate_loopbacks_game_media_async())
            return True
        except Exception as e:
            DbusWrapper.logger.error('Error in recreate_loopbacks_game_media_sync: %s', e)
            return False

    @staticmethod
    async def _recreate_loopback_single_async(channel: str) -> None:
        dbus_bus = None
        try:
            dbus_bus = await MessageBus().connect()
            await dbus_bus.call(Message(
                destination=DBUS_BUS_NAME,
                path=DBUS_CONFIG_OBJECT_PATH,
                interface=DBUS_CONFIG_INTERFACE_NAME,
                member='RecreateLoopbackSingle',
                message_type=MessageType.METHOD_CALL,
                signature='s',
                body=[channel],
            ))
        except Exception as e:
            DbusWrapper.logger.error('Error in recreate_loopback_single: %s', e)
        finally:
            if dbus_bus is not None:
                dbus_bus.disconnect()

    @staticmethod
    def recreate_loopback_single_sync(channel: str) -> bool:
        """Synchronous variant: recreate only the given channel's loopback.

        Use this when a single EQ channel's preset was applied, so the sibling
        channel's audio stream is not interrupted. MUST be called off the Qt UI
        thread (e.g. from an _ApplyWorker)."""
        try:
            asyncio.run(DbusWrapper._recreate_loopback_single_async(channel))
            return True
        except Exception as e:
            DbusWrapper.logger.error('Error in recreate_loopback_single_sync: %s', e)
            return False

    @staticmethod
    async def _reset_filter_chain_safe_mode_async() -> None:
        dbus_bus = None
        try:
            dbus_bus = await MessageBus().connect()
            await dbus_bus.call(Message(
                destination=DBUS_BUS_NAME,
                path=DBUS_CONFIG_OBJECT_PATH,
                interface=DBUS_CONFIG_INTERFACE_NAME,
                member='ResetFilterChainSafeMode',
                message_type=MessageType.METHOD_CALL,
            ))
        except Exception as e:
            DbusWrapper.logger.error('Error in reset_filter_chain_safe_mode: %s', e)
        finally:
            if dbus_bus is not None:
                dbus_bus.disconnect()

    @staticmethod
    def reset_filter_chain_safe_mode_sync() -> bool:
        """Clear filter-chain safe mode via the daemon so EQ is re-enabled (#88).

        MUST be called off the Qt UI thread (the daemon restarts the
        filter-chain service, which blocks)."""
        try:
            asyncio.run(DbusWrapper._reset_filter_chain_safe_mode_async())
            return True
        except Exception as e:
            DbusWrapper.logger.error('Error in reset_filter_chain_safe_mode_sync: %s', e)
            return False

    @staticmethod
    async def _apply_spatial_audio_async() -> None:
        dbus_bus = None
        try:
            dbus_bus = await MessageBus().connect()
            await dbus_bus.call(Message(
                destination=DBUS_BUS_NAME,
                path=DBUS_CONFIG_OBJECT_PATH,
                interface=DBUS_CONFIG_INTERFACE_NAME,
                member='ApplySpatialAudio',
                message_type=MessageType.METHOD_CALL,
            ))
        except Exception as e:
            DbusWrapper.logger.error('Error in apply_spatial_audio: %s', e)
        finally:
            if dbus_bus is not None:
                dbus_bus.disconnect()

    @staticmethod
    def apply_spatial_audio() -> None:
        """Tell the daemon to regenerate the HeSuVi chains from the saved
        Immersion/Distance/speaker levels (#169). It sets value-only changes on
        the running chain and restarts the filter-chain only for a change of
        shape.

        The GUI can't write these confs itself (no device registered in its
        process). Fire-and-forget, off the UI thread; the daemon self-guards so
        a no-op change (e.g. the Spatial Audio toggle, which leaves
        Immersion/Distance untouched) triggers no restart."""
        DbusWrapper._executor.submit(
            lambda: asyncio.run(DbusWrapper._apply_spatial_audio_async())
        )

    @staticmethod
    async def _regenerate_hesuvi_async() -> None:
        dbus_bus = None
        try:
            dbus_bus = await MessageBus().connect()
            await dbus_bus.call(Message(
                destination=DBUS_BUS_NAME,
                path=DBUS_CONFIG_OBJECT_PATH,
                interface=DBUS_CONFIG_INTERFACE_NAME,
                member='RegenerateHesuvi',
                message_type=MessageType.METHOD_CALL,
            ))
        except Exception as e:
            DbusWrapper.logger.error('Error in regenerate_hesuvi: %s', e)
        finally:
            if dbus_bus is not None:
                dbus_bus.disconnect()

    @staticmethod
    def regenerate_hesuvi_sync() -> bool:
        """Ask the daemon to rewrite the HeSuVi conf(s) from saved state —
        picking up e.g. a new Volume Boost — without restarting anything (#237).

        MUST be called off the Qt UI thread. Blocking but restart-free: the
        caller (an Apply-All worker) restarts the filter-chain itself right
        after writing the EQ confs, and that one restart reloads both."""
        try:
            asyncio.run(DbusWrapper._regenerate_hesuvi_async())
            return True
        except Exception as e:
            DbusWrapper.logger.error('Error in regenerate_hesuvi_sync: %s', e)
            return False
