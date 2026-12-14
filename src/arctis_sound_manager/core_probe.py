# Copyright (C) 2022 Giacomo Furlan (elegos) — original work
# Copyright (C) 2026 loteran — modifications
# SPDX-License-Identifier: GPL-3.0-or-later

"""Settings readback and device probing: requesting/absorbing the headset's
settings readback, raw-response waiters, the probe_device diagnostics and the
hardware-EQ readback. Split out of core.py; the methods are unchanged.
"""

import asyncio
import threading
import time
import usb


class ProbeMixin:
    def _request_settings_readback(self) -> threading.Event | None:
        """Send the queries whose replies carry the device's current settings.

        Returns the event set once every reply has been absorbed, or None when
        the profile declares no readback.
        """
        if self.device_config is None or not self.device_config.settings_readback:
            return None
        endpoint = self.get_command_endpoint_address()
        self._readback_pending = set(range(len(self.device_config.settings_readback)))
        self._readback_late_wins = set()
        self._readback_done.clear()
        for index, readback in enumerate(self.device_config.settings_readback):
            try:
                self.send_command(list(readback.request), endpoint)
            except usb.core.USBError as e:
                # Not worth a retry: the settings simply stay at their defaults.
                self.logger.warning("Settings readback %s failed: %r",
                                    bytes(readback.request).hex(' '), e)
                continue
            if readback.feature:
                # The answer is not a frame on the listen loop: fetch it. The
                # same pause as the hardware EQ's feature readback, for the
                # firmware to fill the report in.
                time.sleep(0.2)
                reply = self.get_feature_report(readback.report_id, readback.size)
                if reply is not None:
                    self._absorb_settings_readback(reply)
                # Answered or not, nothing more will come for this one.
                self._readback_pending.discard(index)
        if not self._readback_pending:
            self._readback_done.set()
        return self._readback_done

    def _absorb_settings_readback(self, response: list[int]) -> None:
        """Adopt values the headset reports for settings the user never set.

        ASM pushes its own settings at every device init, which is right when
        the user has made a choice and wrong when they haven't: a headset
        configured elsewhere — in GG on a dual-boot, or from the device's own
        controls — got flattened to profile defaults the first time ASM ran.

        A value read back from the device therefore fills in blanks only. Once
        a setting exists in the user's settings file it is theirs, and nothing
        the headset reports may overwrite it, or a stale reply would fight
        every change they make.

        The exception is a base station (`settings_readback_wins`): it keeps
        its settings and has its own controls, so at start (and only then, see
        init_device) its reply is the current state and wins, as in GG. ASM
        writes every key to the settings file, so "in the file" never meant
        "chosen here" on an upgraded install (#359, #331).
        """
        if self.device_config is None or not self.device_config.settings_readback:
            return
        if not response:
            return

        for index, readback in enumerate(self.device_config.settings_readback):
            if not readback.matches(response):
                continue
            self._readback_pending.discard(index)
            if not self._readback_pending:
                self._readback_done.set()
            late = getattr(self, '_readback_late_wins', None)
            answered_late = isinstance(late, set) and index in late
            if answered_late:
                late.discard(index)
            device_wins = ((self._readback_wins_window is True or answered_late)
                           and getattr(self.device_config, 'settings_readback_wins', False) is True)
            values = readback.values_from(response)
            if device_wins:
                # What the base reported, kept or not: a setting that resets
                # on replug must show whether the base or ASM reset it (#376).
                self.logger.info("Settings readback from the base station: %s",
                                 ', '.join(f"{n}={v}" for n, v in values.items()))
            # Settings the profile marks `hidden` are values ASM keeps only to
            # write them back inside a frame (the GameBuds' call maps): the
            # user never chose them, so they always follow the device.
            hidden = {
                c.name
                for section in self.device_config.settings.values()
                for c in section if getattr(c, 'hidden', False) is True
            }
            for name, value in values.items():
                if not self._setting_accepts(name, value):
                    # Not a value of that setting (e.g. a level byte read
                    # while the headset is off): adopting it would push it
                    # back on the next replay (#400).
                    self.logger.debug("Readback %s=%s outside the profile's range, ignored",
                                      name, value)
                    continue
                if (self.device_settings.was_chosen_by_user(name) and not device_wins
                        and name not in hidden):
                    continue
                if self.device_settings.get(name, None) == value:
                    continue
                self.logger.info(
                    "Adopting %s=%s read back from the %s", name, value,
                    "base station" if device_wins else "headset (never set here)")
                if readback.silent:
                    # Stored, not written back: see SettingsReadback.
                    dict.__setitem__(self.device_settings.settings, name, value)
                else:
                    self.device_settings.settings[name] = value

    def _resolve_raw_response_waiters(self, response: list[int]) -> None:
        """Hand a raw listen-endpoint frame to whoever is awaiting its opcode.

        Called from listen_endpoint_loop for every frame it reads, alongside
        the existing status/settings-readback absorption — this is the same
        stream, just also usable for a one-shot request/response instead of
        only "update whatever's listening".
        """
        if not response or not self._raw_response_waiters:
            return
        futures = self._raw_response_waiters.pop(response[0], None)
        if not futures:
            return
        for future in futures:
            if not future.done():
                future.set_result(list(response))

    async def _await_raw_response(self, opcode: int, timeout: float = 2.0) -> list[int] | None:
        """Wait up to *timeout* seconds for a listen-endpoint frame starting
        with *opcode*. Returns None on timeout — the caller decides what that
        means (headset didn't reply vs. reply lost vs. no headset at all)."""
        future: asyncio.Future = asyncio.get_running_loop().create_future()
        self._raw_response_waiters.setdefault(opcode, []).append(future)
        try:
            return await asyncio.wait_for(future, timeout)
        except asyncio.TimeoutError:
            return None
        finally:
            waiters = self._raw_response_waiters.get(opcode)
            if waiters and future in waiters:
                waiters.remove(future)
                if not waiters:
                    del self._raw_response_waiters[opcode]

    async def probe_device(self, window: float = 0.6) -> dict:
        """Send the profile's read-only `probe_queries`; return every raw reply.

        For checking a layout read from SteelSeries' spec against a real
        headset in one pass, instead of one round trip per setting. Only
        queries are ever sent — frames that ask the device for its state and
        change nothing. Each query gets every listen-endpoint frame that
        arrives within *window* seconds, since its reply may begin with a
        report id or with the opcode depending on the family; frames the
        status polling would have produced anyway are left in, the decoder
        tells them apart. A `feature` query is answered by GET_REPORT.
        """
        config = self.device_config
        if config is None:
            return {'ok': False, 'error': 'no_device'}
        if not config.probe_queries:
            return {'ok': False, 'error': 'no_probe_queries'}
        result: dict = {'ok': True, 'device': config.name,
                        'product_id': f'{self.usb_device.idProduct:04x}'
                        if self.usb_device is not None else None,
                        'replies': []}
        hexed = lambda frame: ' '.join(f'{b & 0xFF:02x}' for b in frame)  # noqa: E731
        endpoint = self.get_command_endpoint_address()
        # No status poll inside the windows: on a family whose replies carry
        # no opcode its frames are indistinguishable from the probe's (#363).
        # Wait one window for a poll already sent to finish answering, and
        # forget its untagged requests so they cannot claim a probe reply.
        self._status_poll_paused = True
        try:
            await asyncio.sleep(window)
            self._untagged_requests_pending.clear()
            # Called on the class: tests drive this with a MagicMock engine.
            await ProbeMixin._run_probe_queries(self, config, endpoint, window, result, hexed)
        finally:
            self._status_poll_paused = False
        return result

    async def _run_probe_queries(self, config, endpoint, window, result, hexed) -> None:
        # How this family encodes an EQ band's gain, for the decoder to read
        # the eq_band fields with (the Nova 5's differs from the others').
        options = getattr(config, 'hardware_eq_options', None)
        gain_encoding = options.get('gain_encoding') if isinstance(options, dict) else None
        for query in config.probe_queries:
            entry: dict = {'name': query['name'], 'sent': hexed(query['frame']),
                           'fields': query['fields']}
            if gain_encoding:
                entry['gain_encoding'] = gain_encoding
            tap: list[list[int]] = []
            self._frame_taps.append(tap)
            try:
                if not self.send_command(list(query['frame']), endpoint):
                    entry['error'] = 'usb_write_error'
                await asyncio.sleep(window)
            finally:
                self._frame_taps.remove(tap)
            if query['reply'] == 'feature':
                reply = self.get_feature_report(query['report_id'], query['size'])
                entry['feature'] = hexed(reply) if reply is not None else None
            entry['frames'] = [hexed(f) for f in tap]
            result['replies'].append(entry)

    def has_hardware_eq_readback(self) -> bool:
        """True when this headset's profile declares how to read the
        parametric EQ curve back — only set for families whose spec was
        checked directly for the 0x32/0xA6 opcodes (#146)."""
        return bool(
            self.device_config
            and self.device_config.hardware_eq_format == 'parametric'
            and self.device_config.hardware_eq_readback is not None
        )

    async def read_hardware_eq(self, connection_type: int | None = None) -> dict:
        """Query the headset for the parametric EQ curve and preset name it
        currently has stored (issue #146 diagnostics).

        Distinguishes three outcomes a user pasting this into an issue needs
        told apart:
          - a conformant curve comes back matching what the sliders sent →
            the headset received and applied it; the bug is not in the write
            path or the firmware's application of it.
          - a reply comes back but decodes to something else (all zero,
            stuck at defaults, garbage) → the frame arrived but the headset
            did not adopt it as the active curve.
          - no reply at all (timeout) → the write likely never reached the
            headset either — a transport/USB problem, not an EQ one.

        Returns a JSON-serialisable dict; never raises for "no device" /
        "unsupported" / "no reply", only for a programming error.
        """
        if self.device_config is None:
            return {'ok': False, 'error': 'no_device'}
        if self.device_config.hardware_eq_feature_readback is not None:
            return await self._read_hardware_eq_feature()
        if not self.has_hardware_eq_readback():
            return {'ok': False, 'error': 'unsupported'}

        from arctis_sound_manager.hardware_eq import (decode_eq_preset_data,
                                                       decode_eq_preset_name)

        readback = self.device_config.hardware_eq_readback
        assert readback is not None  # has_hardware_eq_readback() just checked
        conn = readback.connection_type if connection_type is None else connection_type
        endpoint = self.get_command_endpoint_address()

        result: dict = {'ok': True, 'connection_type': conn}

        try:
            self.send_command([readback.band_query, conn], endpoint)
        except usb.core.USBError as e:
            return {'ok': False, 'error': f'usb_write_error: {e!r}'}
        band_response = await self._await_raw_response(readback.band_query)
        if band_response is None:
            result['bands'] = None
            result['bands_error'] = 'timeout'
        else:
            # Always carry the raw reply, decoded or not. Where band 1 starts
            # was first inferred from the spec's "TODO: remove after FW fix
            # missing byte" note and was off by one: the reply decoded into
            # ten plausible bands (8192 Hz, Q 34.30) that were pure phase
            # error. A real reply (#146) settled it at offset 2. Keep shipping
            # the hex — it is what let the offset be corrected from a user
            # report instead of believed.
            result['bands_raw'] = ' '.join(f'{b & 0xFF:02x}' for b in band_response)
            try:
                result['bands'] = [
                    {'frequency': b.frequency, 'gain_db': b.gain_db,
                     'q': b.q, 'filter_type': b.filter_type}
                    for b in decode_eq_preset_data(
                        band_response,
                        band_start=getattr(readback, 'band_start', 2),
                        gain_encoding=getattr(readback, 'gain_encoding', None)
                        or 'decibel_signed')
                ]
            except ValueError as e:
                result['bands'] = None
                result['bands_error'] = f'decode_error: {e}'

        try:
            self.send_command([readback.name_query, conn], endpoint)
        except usb.core.USBError as e:
            result['name'] = None
            result['name_error'] = f'usb_write_error: {e!r}'
            return result
        name_response = await self._await_raw_response(readback.name_query)
        if name_response is None:
            result['name'] = None
            result['name_error'] = 'timeout'
        else:
            result['name_raw'] = ' '.join(f'{b & 0xFF:02x}' for b in name_response)
            try:
                name, preset_type = decode_eq_preset_name(name_response)
                result['name'] = name
                result['preset_type'] = preset_type
            except ValueError as e:
                result['name'] = None
                result['name_error'] = f'decode_error: {e}'

        return result

    async def _read_hardware_eq_feature(self) -> dict:
        """read_hardware_eq() for the Nova Elite: GG's HIDOUTPUTFEATUREIN.

        The query (report id, 0x1A) goes out as an output report on the
        command endpoint, the answer is read as a feature report. Same result
        shape as the 0x32/0xA6 families, raw hex included: this reply has not
        been seen from real hardware yet.
        """
        from arctis_sound_manager.hardware_eq import decode_elite_eq_settings

        config = self.device_config
        report_id = config.hardware_eq_options.get('report_id', 0x01)
        if not self.send_command([report_id, config.hardware_eq_feature_readback],
                                 self.get_command_endpoint_address()):
            return {'ok': False, 'error': 'usb_write_error'}
        await asyncio.sleep(0.2)
        reply = self.get_feature_report(report_id, config.hardware_eq_feature_report_size)
        if reply is None:
            return {'ok': True, 'bands': None, 'bands_error': 'no_reply'}
        result: dict = {'ok': True,
                        'bands_raw': ' '.join(f'{b & 0xFF:02x}' for b in reply[:200])}
        try:
            decoded = decode_elite_eq_settings(reply)
        except ValueError as e:
            result['bands'] = None
            result['bands_error'] = f'decode_error: {e}'
            return result
        result['name'] = decoded['name']
        result['preset_type'] = decoded['slot']
        result['bands'] = [{'frequency': b.frequency, 'gain_db': b.gain_db,
                            'q': b.q, 'filter_type': b.filter_type}
                           for b in decoded['bands']]
        return result
