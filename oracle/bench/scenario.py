"""Bench scenarios: fake applications that hold a stream open the whole run."""
from __future__ import annotations

import os
import subprocess


def _player(props: dict[str, str], env_extra: dict[str, str], env: dict[str, str],
            log: str) -> subprocess.Popen:
    prop = "{ " + " ".join(f'{k} = "{v}"' for k, v in props.items()) + " }"
    e = dict(env)
    e.update(env_extra)
    e["ORACLE_ROLE"] = "app"
    # An endless stream of silence: raw s16 stereo read from /dev/zero.
    return subprocess.Popen(
        ["pw-cat", "--playback", "--raw", "--rate", "48000", "--channels", "2",
         "--format", "s16", "--properties", prop, "-"],
        stdin=open("/dev/zero", "rb"), stdout=open(log, "ab"), stderr=subprocess.STDOUT,
        env=e, start_new_session=True)


def start_streams(env: dict[str, str], logs_dir: str) -> list[subprocess.Popen]:
    """A browser-like app (classified Media) and a Steam-launched game (Game)."""
    return [
        _player({"application.name": "Firefox", "application.process.binary": "firefox",
                 "media.role": "Music", "node.name": "bench_firefox_stream"}, {}, env,
                os.path.join(logs_dir, "app-firefox.log")),
        _player({"application.name": "Bench Game", "application.process.binary": "bench-game",
                 "media.role": "Game", "node.name": "bench_game_stream"},
                {"SteamGameId": "480", "SteamAppId": "480"}, env,
                os.path.join(logs_dir, "app-game.log")),
    ]
