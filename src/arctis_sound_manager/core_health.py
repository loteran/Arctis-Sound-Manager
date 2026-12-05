# Copyright (C) 2022 Giacomo Furlan (elegos) — original work
# Copyright (C) 2026 loteran — modifications
# SPDX-License-Identifier: GPL-3.0-or-later

"""Audio-health reporting: the JSON health
snapshot served over D-Bus, the audio-service restart helper and the periodic
health tick. Split out of core.py to keep the engine class readable; the methods are unchanged.
"""

import asyncio
import json
import time
from arctis_sound_manager.audio_actions import get_queue


class HealthMixin:
    # -- audio health (stalled PipeWire detection / repair) -----------------
    def get_audio_health(self):
        """The daemon's AudioHealth, created on first use."""
        health = getattr(self, "_audio_health", None)
        if health is None:
            from arctis_sound_manager.audio_health import AudioHealth
            health = AudioHealth(restart_fn=self._restart_audio_service)
            self._audio_health = health
        return health

    @staticmethod
    def _restart_audio_service(what: str) -> bool:
        """Restart one audio service through the single service-control entry
        point. Only filter-chain and wireplumber: never pipewire itself."""
        from arctis_sound_manager import service_control
        if what not in ("filter-chain", "wireplumber"):
            raise ValueError(f"refusing to restart {what!r}")
        # force: the repair must really restart, not be absorbed by the
        # filter-chain coalescing window (#233).
        if what == "filter-chain":
            return service_control.restart(what, force=True)
        return service_control.restart(what)

    def audio_health_json(self) -> str:
        """Payload of D-Bus GetHealth / HealthChanged."""
        health = self.get_audio_health()
        if self.device_config is None and self.usb_device is None:
            headset = "absent"
        else:
            try:
                headset = "online" if self.is_device_online() else "offline"
            except Exception:  # noqa: BLE001
                headset = "offline"
        transport = getattr(self, "usb_transport_active", None)
        return json.dumps({
            "pipewire": health.state,
            "filter_chain": getattr(self, "_filter_chain_state", "unknown"),
            "transport": transport if transport in ("libusb", "hidraw") else None,
            "headset": headset,
            "consecutive_failures": health.consecutive_failures,
            "last_repair": health.last_repair_json(),
            "settings_findings": list(getattr(self, "_settings_findings", []) or []),
        })

    async def _audio_health_tick(self, pw_ok: bool) -> None:
        """Feed one watchdog tick to AudioHealth and run any repair it asks for."""
        loop = asyncio.get_running_loop()
        health = self.get_audio_health()
        try:
            count, _ = get_queue().stats()
            health.record_pulse_timeouts(count)
            step = health.record_pw_dump(
                pw_ok, auto_repair=bool(getattr(self.general_settings, "auto_repair_audio", True)))
            if step:
                await loop.run_in_executor(None, health.run_step, step, True)
            # Probing the unit spawns systemctl: every 30 s is plenty while
            # healthy, every tick once something looks wrong.
            now = time.monotonic()
            if (not pw_ok or now - getattr(self, "_fc_probe_at", 0.0) >= 30.0
                    or getattr(self, "_filter_chain_state", "unknown") == "unknown"):
                from arctis_sound_manager import service_control
                self._fc_probe_at = now
                active = await loop.run_in_executor(None, service_control.is_active, "filter-chain")
                self._filter_chain_state = "ok" if active else "down"
        except Exception as exc:  # noqa: BLE001 - never crash the watchdog
            self.logger.warning("audio health tick failed: %r", exc)
