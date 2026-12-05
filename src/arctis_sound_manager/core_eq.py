# Copyright (C) 2022 Giacomo Furlan (elegos) — original work
# Copyright (C) 2026 loteran — modifications
# SPDX-License-Identifier: GPL-3.0-or-later

"""Hardware EQ handling: re-applying the stored curve, sending a custom EQ,
selecting the custom preset, flattening and reconciling the on-device EQ mode,
and the EQ band file. Split out of core.py; the methods are unchanged.
"""

import json
import time
from pathlib import Path


# ASM's slider scale, shared by every family: ten integer steps of half a
# decibel, 20 being 0 dB. Families differ only in what they call 0 dB
# (hardware_eq_zero), which send_eq_command shifts onto afterwards.
EQ_BAND_MIN = 0
EQ_BAND_MAX = 40
EQ_BAND_COUNT = 10
EQ_BAND_ZERO = 20


def eq_band_bounds(range_db: int = 10) -> tuple[int, int]:
    """Slider bounds for a family whose curve reaches ±range_db.

    Most go to ±10 dB, which is the 0-40 scale above. The Elite family takes
    ±12 (its eqBand gain range, and what GG sends it, #327): same half-decibel
    steps and the same 20 = 0 dB, so its scale simply runs -4 to 44 and a
    curve saved on one headset still means the same decibels on another.
    """
    return EQ_BAND_ZERO - 2 * range_db, EQ_BAND_ZERO + 2 * range_db


def sanitise_eq_bands(bands, logger, range_db: int = 10) -> list[int] | None:
    """Ten in-domain integers, or None when the input cannot be trusted.

    The D-Bus surface checked that the payload was a list of ten items and
    nothing else, then persisted it and sent it on: an out-of-domain value was
    shifted by hardware_eq_zero and written to real headset firmware, and
    eq_bands.json replayed it at every daemon start (CHA-13). Both the D-Bus
    entry point and send_eq_command go through here, so a hand-edited or
    restored eq_bands.json is covered by the same check as a live call.
    """
    if not isinstance(bands, (list, tuple)) or len(bands) != EQ_BAND_COUNT:
        logger.warning("custom EQ: expected %d bands, got %r — not sending",
                       EQ_BAND_COUNT, bands)
        return None

    low, high = eq_band_bounds(range_db)
    cleaned: list[int] = []
    clamped = False
    for band in bands:
        # bool is an int in Python; a True here would silently mean 1.
        if isinstance(band, bool) or not isinstance(band, (int, float)):
            logger.warning("custom EQ: band value %r is not a number — not sending",
                           band)
            return None
        value = int(round(band))
        if value < low or value > high:
            clamped = True
            value = max(low, min(high, value))
        cleaned.append(value)

    if clamped:
        logger.warning(
            "custom EQ: band values outside %d-%d were clamped before reaching "
            "the headset (got %r)", low, high, list(bands),
        )
    return cleaned


class EqMixin:
    def _apply_stored_eq(self) -> bool:
        """Replay the saved custom curve at init, the way the sliders send it.

        This used to write [0x06, 0x33] + gains itself — the Nova Pro Wireless'
        report id and opcode, hardcoded. send_eq_command() stopped doing that
        for #146, but this path kept its own copy: on a parametric family the
        restored curve went out as a frame the headset doesn't recognise and
        was discarded, so the EQ only ever took effect if the user touched a
        slider after the daemon started. Going through send_eq_command() means
        one encoder for both paths.
        """
        eq_file = Path.home() / '.config' / 'arctis_manager' / 'eq_bands.json'
        if not eq_file.exists():
            return False
        try:
            bands = json.loads(eq_file.read_text())
            if isinstance(bands, list) and len(bands) == 10:
                if self.send_eq_command([int(b) for b in bands]):
                    self.logger.info("Custom EQ applied from eq_bands.json")
                    return True
        except Exception as e:
            self.logger.warning(f"Failed to apply stored EQ: {e}")
        return False

    def send_eq_command(self, bands: list[int]) -> bool:
        """Push the 10-band EQ to the headset. Returns False if it has none.

        The command bytes come from the device profile: they used to be
        hardcoded to [0x06, 0x33] — the Nova Pro Wireless' report id and
        opcode — and sent to whatever was connected. On every other family
        that is not a valid command, so the headset discarded it without a
        word and the custom EQ silently did nothing (#146). Sending it anyway
        is worse than not sending it: it makes a dead control look alive.
        """
        if self.device_config is None:
            return False

        bands = sanitise_eq_bands(bands, self.logger,
                                  self.device_config.hardware_eq_range_db)
        if bands is None:
            return False

        endpoint = self.get_command_endpoint_address()

        eq_format = self.device_config.hardware_eq_format
        if eq_format:
            # Parametric families (Nova 7 Gen 2 and friends): the curve is
            # described band by band and sent over three frames, the last of
            # which commits it. ASM's sliders are 0-40 with 20 = 0 dB, half a
            # decibel per step, which is the -10..+10 dB the hardware takes.
            from arctis_sound_manager.hardware_eq import BAND_LAYOUTS, ENCODERS

            encoder = ENCODERS.get(eq_format)
            if encoder is None:
                self.logger.error("Unknown hardware EQ format %r for %s",
                                  eq_format, self.device_config.name)
                return False
            options = dict(self.device_config.hardware_eq_options)
            # Some families need the device to breathe between the name frame
            # and the bands: GG raises its inter-command delay to 600 ms there
            # (and its USB timeout to 1200 ms) for the Nova 5 and the GameBuds.
            # Sending both back to back risks the curve not landing.
            frame_delay = options.pop('frame_delay_ms', 0) / 1000
            layout = BAND_LAYOUTS.get(self.device_config.hardware_eq_band_layout)
            if layout is None:
                self.logger.error("Unknown hardware EQ band layout %r for %s",
                                  self.device_config.hardware_eq_band_layout,
                                  self.device_config.name)
                return False
            frames = encoder(layout([(b - 20) / 2 for b in bands]), **options)
            feature_size = self.device_config.hardware_eq_feature_report_size
            for index, frame in enumerate(frames):
                if index and frame_delay:
                    time.sleep(frame_delay)
                if feature_size:
                    self.send_feature_report(frame, feature_size)
                else:
                    self.send_command(frame, endpoint)
            self._select_custom_eq_preset(endpoint)
            return True

        command = self.device_config.hardware_eq_command
        if not command:
            self.logger.info(
                "%s has no on-device equaliser ASM can drive — custom EQ not sent.",
                self.device_config.name,
            )
            return False

        # Shift ASM's 0-40 sliders onto whatever this family calls 0 dB.
        shift = self.device_config.hardware_eq_zero - 20
        self.send_command(list(command) + [b + shift for b in bands], endpoint)
        self._select_custom_eq_preset(endpoint)
        return True

    def _select_custom_eq_preset(self, endpoint: int) -> None:
        """Make the curve just written the one the headset actually applies.

        On the Nova Pro Wireless and the Nova Pro Wired GameDAC, writing the
        ten gains only fills the Custom slot: the headset keeps applying
        whichever preset is *selected*, and ASM selects Flat during
        `device_init` so its own Sonar EQ is the only thing colouring the
        sound. The result was a custom EQ that could be seen and not heard —
        the DAC screen drew the curve as the sliders moved while nothing
        changed audibly, because Flat was still the active preset.

        Selecting Custom here rather than in `device_init` keeps the neutral
        default for anyone who never touches these sliders: with no
        eq_bands.json, `_apply_stored_eq()` returns before reaching this, so
        the headset stays on Flat exactly as before.

        Families whose write already activates the curve (the parametric ones
        carry `preset_type` in the frame itself, and declare no such opcode)
        leave `preset_select` unset and are untouched.
        """
        if self.device_config is None:
            return
        select = self.device_config.hardware_eq_preset_select
        if not select:
            return
        # The two equalisers are mutually exclusive: in Sonar mode the on-device
        # curve must stay flat whoever asked for a write, so the switch to
        # Custom is gated on the mode rather than on the caller being polite.
        if self._read_eq_mode_is_sonar():
            return
        self.send_command(
            list(select) + [self.device_config.hardware_eq_custom_preset_id],
            endpoint,
        )

    def _flatten_hardware_eq(self) -> bool:
        """Take the on-device equaliser out of the signal path.

        Sonar mode does its equalising in software, in the filter chain; a
        curve still active in the headset would stack on top of it, so the
        hardware side has to be neutral for the Sonar curve to be the only
        thing shaping the sound.

        Families with a preset command switch to their Flat preset, which
        leaves the stored custom curve untouched in its slot. The others have
        no such command, so they get a curve that is flat — ASM keeps
        eq_bands.json as the source of truth and writes the real curve back
        when the mode returns to Custom.
        """
        if self.device_config is None or not self.has_hardware_eq():
            return False

        select = self.device_config.hardware_eq_preset_select
        if select:
            self.send_command(
                list(select) + [self.device_config.hardware_eq_flat_preset_id],
                self.get_command_endpoint_address(),
            )
            return True

        # 20 is 0 dB on ASM's 0-40 slider scale; send_eq_command shifts it onto
        # whatever this family calls zero.
        return self.send_eq_command([20] * 10)

    def reconcile_hardware_eq_mode(self) -> bool:
        """Make the on-device equaliser match the active EQ mode.

        `.eq_mode` is written from four places — both mode toggles, a profile
        being restored, and the Sonar-forcing path in equalizer_page — and
        adding a D-Bus call to each of them would be four call sites to keep in
        step, the drift this codebase keeps getting bitten by. Reconciling from
        the status poll instead covers every writer, including a file edited by
        hand, and sends nothing while the mode is unchanged.

        Returns True when a write was issued.
        """
        if self.device_config is None or not self.has_hardware_eq():
            return False

        mode = 'sonar' if self._read_eq_mode_is_sonar() else 'custom'
        if mode == self._applied_eq_mode:
            return False

        applied = (self._flatten_hardware_eq() if mode == 'sonar'
                   else self._apply_stored_eq())
        # Remember the mode either way: a family with no stored curve has
        # nothing to apply, and retrying every two seconds would be pointless.
        self._applied_eq_mode = mode
        if applied:
            self.logger.info("On-device EQ set for %s mode", mode)
        return applied

    def has_hardware_eq(self) -> bool:
        """True when this headset exposes an EQ the custom band sliders drive."""
        return bool(self.device_config and (self.device_config.hardware_eq_command
                                            or self.device_config.hardware_eq_format))

    def _update_eq_band_file(self, index: int, raw_value: int) -> None:
        eq_file = Path.home() / '.config' / 'arctis_manager' / 'eq_bands.json'
        try:
            bands = json.loads(eq_file.read_text()) if eq_file.exists() else [20] * 10
            if 0 <= index <= 9:
                bands[index] = raw_value
                eq_file.write_text(json.dumps(bands))
                self.logger.info(f'EQ band {index} updated to raw={raw_value} ({(raw_value - 20) * 0.5:+.1f} dB)')
        except Exception as e:
            self.logger.warning(f'Failed to update EQ band file: {e}')
