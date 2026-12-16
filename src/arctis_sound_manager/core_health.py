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



# How long a note about a fix the start-up check made stays on screen, counted
# from the first time a GUI showed it (GetHealth is only polled while the page
# is visible). It explains a setting that changed under the user; past that it
# is clutter, and the log and bug reports still carry it.
SETTINGS_FIX_NOTE_SECONDS = 300.0


def current_settings_findings(engine) -> list[str]:
    """The settings notes to show now: the fixes the start-up check made, plus
    the notes about absent devices that still hold (_recheck_settings_live)."""
    findings = [f for f in (getattr(engine, "_settings_findings", []) or [])
                if isinstance(f, str)]
    live = getattr(engine, "_settings_live_findings", None)
    if isinstance(live, list):
        findings += [f for f in live if isinstance(f, str)]
    return findings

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
            "settings_findings": current_settings_findings(self),
        })

    async def _audio_health_tick(self, pw_ok: bool, graph: list | None = None) -> None:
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
            # When the tick's graph shows every ASM filter-chain node loaded the
            # service is running by definition: no spawn at all.
            now = time.monotonic()
            graph_ok = False
            if pw_ok and graph:
                from arctis_sound_manager.sonar_to_pipewire import filter_chain_graph_healthy
                graph_ok = filter_chain_graph_healthy(graph)
            if graph_ok:
                self._filter_chain_state = "ok"
            elif (not pw_ok or now - getattr(self, "_fc_probe_at", 0.0) >= 30.0
                    or getattr(self, "_filter_chain_state", "unknown") == "unknown"):
                from arctis_sound_manager import service_control
                self._fc_probe_at = now
                active = await loop.run_in_executor(None, service_control.is_active, "filter-chain")
                self._filter_chain_state = "ok" if active else "down"
            live = getattr(self, "_settings_live_findings", None)
            if isinstance(live, list) and live:
                await loop.run_in_executor(None, self._recheck_settings_live)
        except Exception as exc:  # noqa: BLE001 - never crash the watchdog
            self.logger.warning("audio health tick failed: %r", exc)

    def note_settings_findings_seen(self) -> None:
        """Called on each GetHealth: start the fix notes' clock at the first
        one, drop the notes once SETTINGS_FIX_NOTE_SECONDS have passed."""
        if not getattr(self, "_settings_findings", None):
            return
        now = time.monotonic()
        seen = getattr(self, "_settings_findings_seen_at", None)
        if seen is None:
            self._settings_findings_seen_at = now
        elif now - seen >= SETTINGS_FIX_NOTE_SECONDS:
            self._settings_findings = []
            self._settings_findings_seen_at = None

    def _recheck_settings_live(self) -> None:
        """Re-evaluate the notes about absent devices and drop those that no
        longer hold. At boot an HDMI output can appear seconds after the
        daemon's one-off settings check, and a headset can be plugged in later:
        the start-up answer stayed on the Channels page all session."""
        now = time.monotonic()
        if now - getattr(self, "_settings_live_at", 0.0) < 10.0:
            return
        self._settings_live_at = now
        from arctis_sound_manager import settings_sanity
        connected_ids, sink_ids = self._settings_live_inputs()
        fresh = [f.message for f in settings_sanity.live_findings(
            self.general_settings, connected_ids, sink_ids)]
        if fresh != self._settings_live_findings:
            gone = [m for m in self._settings_live_findings if m not in fresh]
            self._settings_live_findings = fresh
            for m in gone:
                self.logger.info("settings sanity: no longer true: %s", m)
