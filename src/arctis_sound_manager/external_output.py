# Copyright (C) 2026 loteran
# SPDX-License-Identifier: GPL-3.0-or-later

"""The Output channel's real device: passthrough, stuck sinks, card profiles.

Three things about an external sink (HDMI/TV, a sound card, a speaker) that
ASM's Output channel has to get right, and that have nothing to do with the
EQ itself:

* **Passthrough.** With the Passthrough toggle on, the apps of the Output
  channel are moved by the router straight onto the device. A filter-chain can
  only carry PCM at its own channel count, so going through it folded 7.1 to
  stereo and made Dolby/DTS bitstream impossible. This module only answers
  "is it on, and which sink is the device"; the moves belong to
  ``scripts/video_router.py`` and the link teardown to
  ``sonar_to_pipewire.ensure_physical_output_links``.
* **A sink left in passthrough mode.** A bitstream session reconfigures the
  sink's ports to a single IEC958 port, and nothing puts them back once the
  stream is gone: WirePlumber only reconfigures a target for links it made
  itself, and ASM's are raw ``pw-link``. The sink then has no named ports, ASM
  cannot link anything and the channel stays silent.
* **The card profile.** A desktop leaves an HDMI card on ``hdmi-stereo`` even
  when the TV takes 7.1, which folds everything ASM sends it. The card is
  switched to its widest available profile, once, unless the user opted out.

Everything pure is split from the pulsectl / ``pw-cli`` calls so it can be
tested on pw-dump-shaped data.
"""
from __future__ import annotations

import json
import logging
import re
import time
from pathlib import Path

from arctis_sound_manager.pw_utils import (
    _pw_run, is_asm_internal_stream, profile_family, resolve_device_name,
    sink_candidates,
)

log = logging.getLogger(__name__)

# The Output channel's own sink (a filter-chain): apps routed to "Output" sit
# here, or on the device itself while Passthrough is on.
OUTPUT_EQ_SINK = "effect_input.sonar-output-eq"


# ── The Passthrough toggle ───────────────────────────────────────────────────

def _cfg_dir() -> Path:
    # Resolved at call time so tests that redirect Path.home() see it move.
    return Path.home() / ".config" / "arctis_manager"


def passthrough_file() -> Path:
    return _cfg_dir() / "sonar_output_passthrough.json"


def load_output_passthrough() -> bool:
    try:
        return bool(json.loads(passthrough_file().read_text()).get("enabled", False))
    except (OSError, ValueError, AttributeError):
        return False


def save_output_passthrough(enabled: bool) -> None:
    path = passthrough_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"enabled": bool(enabled)}))


# general_settings.yaml is re-read by the router on every pulse event; parsing
# YAML each time is wasted work for a value that changes a few times a year.
_setting_cache: dict = {"key": None, "value": ""}


def read_external_output_setting() -> str:
    """``external_output_device`` (a node.nick or name), cached on the file's mtime."""
    path = _cfg_dir() / "settings" / "general_settings.yaml"
    try:
        st = path.stat()
    except OSError:
        return ""
    key = (str(path), st.st_mtime_ns, st.st_size)
    if _setting_cache["key"] == key:
        return _setting_cache["value"]
    value = ""
    try:
        from ruamel.yaml import YAML
        raw = YAML(typ="safe").load(path) or {}
        candidate = raw.get("external_output_device")
        value = candidate if isinstance(candidate, str) else ""
    except Exception:  # noqa: BLE001 — unreadable settings mean "auto-detect"
        value = ""
    _setting_cache.update(key=key, value=value)
    return value


def pick_external_sink(sinks, setting: str):
    """The sink the Output channel targets: the saved choice, else auto-detect.

    *setting* is the saved ``external_output_device`` (nick or node.name). A
    saved choice that is absent resolves to nothing rather than to some other
    device. With no choice, the first non-SteelSeries ALSA/Bluetooth sink,
    HDMI first — the headset is never picked on its own (#139).
    """
    sinks = list(sinks)
    if setting:
        for s in sinks:
            if setting in (s.name, s.proplist.get("node.nick", "")):
                return s
        # Saved as a node.name under another card profile (no nick, e.g. a
        # Bluetooth speaker): the same device.
        renamed = resolve_device_name(setting, sink_candidates(sinks))
        return next((s for s in sinks if s.name == renamed), None) if renamed else None
    candidates = [
        s for s in sinks
        if (s.name.startswith("alsa_output") or s.name.startswith("bluez_output"))
        and s.proplist.get("device.vendor.id", "") != "0x1038"
    ]
    hdmi = next((s for s in candidates if "hdmi" in s.name.lower()), None)
    return hdmi or (candidates[0] if candidates else None)


def passthrough_sink_name(sinks) -> str | None:
    """node.name of the device the Output channel's apps go to while
    Passthrough is on. None when it is off, or the device is not in the graph
    (a TV switched off): the apps then stay on the Output EQ, whose own
    fallback keeps them audible."""
    if not load_output_passthrough():
        return None
    sink = pick_external_sink(sinks, read_external_output_setting())
    return sink.name if sink is not None else None


# ── Sinks stuck in passthrough mode ──────────────────────────────────────────

def _info(obj: dict) -> dict:
    return obj.get("info") or {}


def _params(obj: dict) -> dict:
    return _info(obj).get("params") or {}


def _is_input(entry) -> bool:
    return isinstance(entry, dict) and str(entry.get("direction", "")).lower() == "input"


def passthrough_state(data: list, sink_name: str) -> str:
    """``"none"`` | ``"active"`` | ``"stuck"`` for the sink *sink_name*.

    ``none``: absent, or not in passthrough mode. ``active``: in passthrough
    mode with an application stream linked — a bitstream session in progress,
    to be left strictly alone. ``stuck``: in passthrough mode with nothing but
    ASM's own plumbing (or nothing) linked — the aftermath of a session.
    """
    node = _find_sink(data, sink_name)
    if node is None:
        return "none"
    in_pt = any(_is_input(e) and str(e.get("mode", "")).lower() == "passthrough"
                for e in _params(node).get("PortConfig") or [])
    if not in_pt:
        return "none"
    names = {o.get("id"): (_info(o).get("props") or {}).get("node.name", "")
             for o in data if o.get("type") == "PipeWire:Interface:Node"}
    for link in data:
        if link.get("type") != "PipeWire:Interface:Link":
            continue
        info = _info(link)
        if info.get("input-node-id") != node["id"]:
            continue
        # Any link from something that is not ASM's own chain is an app.
        if not is_asm_internal_stream(names.get(info.get("output-node-id"), "")):
            return "active"
    return "stuck"


def _find_sink(data: list, name: str) -> dict | None:
    for obj in data or []:
        if obj.get("type") != "PipeWire:Interface:Node":
            continue
        props = _info(obj).get("props") or {}
        if props.get("media.class") == "Audio/Sink" and props.get("node.name") == name:
            return obj
    return None


# Per stuck sink: (monotonic time of the last attempt, delay before the next).
# One kick per incident, then an increasing pause, so a sink that will not come
# back can never turn into a loop of subprocesses.
_reset_state: dict[str, tuple[float, float]] = {}
_RESET_FIRST_BACKOFF_S = 15.0
_RESET_MAX_BACKOFF_S = 300.0

# 0.1 s of stereo s16 silence at 48 kHz.
_SILENCE_BYTES = 19200


def _play_silence(sink_name: str) -> None:
    """Play a very short PCM silence to *sink_name* through WirePlumber."""
    pw_cat = _pw_run(
        ["pw-cat", "-p", "--raw", "--target", sink_name, "--rate", "48000",
         "--channels", "2", "--format", "s16", "-"],
        input=bytes(_SILENCE_BYTES), capture_output=True, timeout=3)
    return pw_cat


def reset_stuck_sinks(data: list, names) -> int:
    """Get every sink of *names* left in passthrough mode back to ``dsp``.

    Writing ``PortConfig`` directly does not hold: WirePlumber's session item
    still believes the sink is in passthrough and re-applies its cached config
    on the next reconfigure, putting it straight back. What does hold is letting
    WirePlumber do it: a very short, WirePlumber-routed PCM stream of silence
    makes it reconfigure the sink for PCM itself.

    Only for a sink in passthrough mode with no application stream linked (a
    live bitstream is never touched), once per incident and then with a growing
    pause. Returns how many sinks were kicked.
    """
    now = time.monotonic()
    done = 0
    for name in sorted({n for n in names if n}):
        if passthrough_state(data, name) != "stuck":
            _reset_state.pop(name, None)
            continue
        last, delay = _reset_state.get(name, (None, _RESET_FIRST_BACKOFF_S))
        if last is not None and now - last < delay:
            continue
        if last is None:
            log.info("%s was left in passthrough mode with nothing linked to it — "
                     "letting WirePlumber reconfigure it with a short silence", name)
        _reset_state[name] = (now, min(delay * 2, _RESET_MAX_BACKOFF_S))
        try:
            _play_silence(name)
            done += 1
        except Exception as exc:  # noqa: BLE001 — retried after the pause
            log.debug("could not reconfigure %s: %r", name, exc)
    return done


def destroy_links_from(data: list, node_name: str) -> int:
    """Destroy every link leaving the node *node_name*. Returns how many."""
    ids = {o["id"] for o in data or []
           if o.get("type") == "PipeWire:Interface:Node"
           and (_info(o).get("props") or {}).get("node.name") == node_name}
    destroyed = 0
    for obj in data or []:
        if obj.get("type") != "PipeWire:Interface:Link":
            continue
        if _info(obj).get("output-node-id") in ids:
            try:
                _pw_run(["pw-cli", "destroy", str(obj["id"])],
                        capture_output=True, timeout=2)
                destroyed += 1
            except Exception as exc:  # noqa: BLE001 — may already be gone
                log.debug("destroy link %s failed: %r", obj.get("id"), exc)
    return destroyed


# ── Card profile: the widest one the device offers ───────────────────────────

def profile_channels(profile_name: str) -> int | None:
    """Output channels of a card profile name, None when it does not say.

    ``output:hdmi-stereo`` 2, ``output:hdmi-surround`` 6 (PulseAudio's 5.1),
    ``output:hdmi-surround71`` / ``analog-surround-71`` 8. Only the output part
    of a combined ``output:...+input:...`` profile counts.
    """
    out = next((p for p in profile_name.split("+") if p.startswith("output:")), None)
    if out is None:
        return None
    m = re.search(r"surround-?(\d)(\d)", out)
    if m:
        return int(m.group(1)) + int(m.group(2))
    if "surround" in out:
        return 6
    if "stereo" in out:
        return 2
    if "mono" in out:
        return 1
    return None


def pick_wider_profile(profiles, active: str) -> str | None:
    """The available profile with the most channels, if wider than *active*.

    *profiles* is ``(name, available)`` pairs. Only profiles of the active
    one's family qualify — the same connector, another layout — so an HDMI card
    never lands on its second output, ``pro-audio`` or an S/PDIF encoder
    profile.
    """
    current = profile_channels(active)
    if current is None or "iec958" in active:
        return None
    family = profile_family(active)
    best, best_ch = None, current
    for name, available in profiles:
        if not available or name == active or "iec958" in name:
            continue
        ch = profile_channels(name)
        if ch is None or profile_family(name) != family:
            continue
        if ch > best_ch:
            best, best_ch = name, ch
    return best


def _profile_usable(card, profile) -> bool:
    """A profile the card marks available, none of whose output ports is down."""
    if not getattr(profile, "available", 1):
        return False
    ports = [p for p in getattr(card, "port_list", []) or []
             if str(getattr(p, "direction", "")) == "output"
             and any(q.name == profile.name for q in getattr(p, "profile_list", []) or [])]
    return not ports or any(str(getattr(p, "available", "")) != "no" for p in ports)


def is_arctis_card(card) -> bool:
    props = getattr(card, "proplist", None) or {}
    return ("SteelSeries" in card.name
            or props.get("device.vendor.id", "") in ("0x1038", "1038"))


# One attempt per (card, profile) for the life of the process. If the user
# puts the card back on stereo by hand it is their decision, not something to
# undo every five seconds; the setting is the way to opt out for good.
_profile_attempts: set[tuple[str, str]] = set()

# How often the watchdog may look at the cards.
_PROFILE_CHECK_INTERVAL_S = 30.0
_last_profile_check = 0.0


def max_channels_enabled() -> bool:
    try:
        from arctis_sound_manager.settings import GeneralSettings
        return bool(GeneralSettings.read_from_file().external_max_channels)
    except Exception:  # noqa: BLE001 — default on, as the setting is
        return True


def widen_card_profiles(pulse, destinations, data: list | None = None) -> list[tuple[str, str]]:
    """Switch the cards behind *destinations* to their widest available profile.

    *destinations* are sink node.names (or nicks) of external devices ASM sends
    a channel to. Returns ``[(sink name before the switch, new profile)]``.
    Skips the headset's own card, a sink with a bitstream stream linked, and
    any (card, profile) already tried.
    """
    changed: list[tuple[str, str]] = []
    sinks = pulse.sink_list()
    cards = {c.index: c for c in pulse.card_list()}
    seen_cards: set[int] = set()
    for dest in destinations:
        sink = next((s for s in sinks if dest in (s.name, s.proplist.get("node.nick", ""))),
                    None)
        if sink is None:
            renamed = resolve_device_name(dest, sink_candidates(sinks))
            sink = next((s for s in sinks if s.name == renamed), None) if renamed else None
        card = cards.get(getattr(sink, "card", None)) if sink is not None else None
        if card is None or card.index in seen_cards or is_arctis_card(card):
            continue
        seen_cards.add(card.index)
        active = card.profile_active.name if card.profile_active else ""
        profiles = [(p.name, _profile_usable(card, p)) for p in card.profile_list]
        best = pick_wider_profile(profiles, active)
        if best is None or (card.name, best) in _profile_attempts:
            continue
        if data is not None and passthrough_state(data, sink.name) == "active":
            continue  # a bitstream is playing: the profile is not ours to move
        _profile_attempts.add((card.name, best))
        log.info("External output %s: card %s is on %s but offers %s (%d channels) — "
                 "switching so multichannel audio reaches the device unfolded",
                 sink.name, card.name, active, best, profile_channels(best))
        pulse.card_profile_set(card, best)
        changed.append((sink.name, best))
    return changed


def ensure_max_channels(destinations, data: list | None = None,
                        force: bool = False) -> bool:
    """Watchdog entry: widen the profiles of *destinations*' cards, then bring
    the Output conf to the new channel count. Rate-limited; True on a switch."""
    global _last_profile_check
    now = time.monotonic()
    if not force and now - _last_profile_check < _PROFILE_CHECK_INTERVAL_S:
        return False
    _last_profile_check = now
    destinations = [d for d in destinations if d]
    if not destinations or not max_channels_enabled():
        return False
    try:
        import pulsectl
        from arctis_sound_manager import shared_pulse
        with shared_pulse.connection() as pulse:
            changed = widen_card_profiles(pulse, destinations, data)
    except Exception as exc:  # noqa: BLE001 — never end a watchdog tick
        log.debug("external profile check failed: %r", exc)
        return False
    if changed:
        _follow_sink_rename([name for name, _ in changed])
    return bool(changed)


def _follow_sink_rename(old_names, timeout_s: float = 6.0) -> None:
    """After a profile switch the sink has a new name and channel count: wait
    for the old one to go and the new one to appear, then let the existing
    repair regenerate the Output conf (it resolves the setting's nick, so the
    new layout and target come with it) and reload the filter-chain once."""
    import pulsectl
    from arctis_sound_manager import sonar_to_pipewire as stp
    old = set(old_names)
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        time.sleep(0.5)
        try:
            from arctis_sound_manager import shared_pulse
            with shared_pulse.connection() as pulse:
                if not old & {s.name for s in pulse.sink_list()}:
                    break
        except Exception:  # noqa: BLE001
            pass
    time.sleep(0.5)  # let the new sink's ports settle before it is measured
    try:
        if stp.ensure_sonar_eq_configs():
            log.info("Output conf regenerated for the new profile; reloading the filter-chain")
            stp._restart_filter_chain()
    except Exception as exc:  # noqa: BLE001
        log.warning("could not follow the sink rename: %r", exc)


def external_destinations(data: list | None = None) -> list[str]:
    """External (non-headset) sinks ASM currently sends a channel to: the
    Output channel's device and any Game/Media/Aux destination other than the
    headset."""
    from arctis_sound_manager import sonar_to_pipewire as stp
    physical = {stp._get_physical_out_game(), stp._get_physical_out_chat(), ""}
    out = [stp._get_configured_external_output()]
    out += [stp.channel_destination(c, data) for c in stp.spatial_channels()]
    seen: list[str] = []
    for name in out:
        if name and name not in physical and name not in seen:
            seen.append(name)
    return seen


def ensure_max_channels_pass(data: list | None = None) -> bool:
    """Watchdog entry point: the rate limit comes before any graph reading."""
    if time.monotonic() - _last_profile_check < _PROFILE_CHECK_INTERVAL_S:
        return False
    if not max_channels_enabled():
        return False
    return ensure_max_channels(external_destinations(data), data)
