"""#467: the Decky backend copies asm-cli's stderr into the plugin log, once
per distinct failure (the panel polls while open)."""
import asyncio
import importlib.util
import logging
import sys
import types
from pathlib import Path

_MAIN = Path(__file__).resolve().parent.parent / "decky" / "main.py"


def _load(tmp_path, monkeypatch, script: str):
    fake = types.ModuleType("decky")
    fake.logger = logging.getLogger("decky-test")
    fake.DECKY_USER_HOME = str(tmp_path)
    monkeypatch.setitem(sys.modules, "decky", fake)
    bindir = tmp_path / ".local" / "bin"
    bindir.mkdir(parents=True)
    cli = bindir / "asm-cli"
    cli.write_text("#!/bin/sh\n" + script)
    cli.chmod(0o755)
    spec = importlib.util.spec_from_file_location("decky_main_under_test", _MAIN)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_failure_stderr_is_logged_once(tmp_path, monkeypatch, caplog):
    mod = _load(tmp_path, monkeypatch, 'echo "boom: daemon unreachable" >&2\nexit 3\n')
    with caplog.at_level(logging.WARNING, logger="decky-test"):
        for _ in range(3):
            code, _, err = asyncio.run(mod._run("status", "--json"))
    assert code == 3 and "boom" in err
    hits = [r for r in caplog.records if "boom: daemon unreachable" in r.getMessage()]
    assert len(hits) == 1
    assert "exit 3" in hits[0].getMessage()


def test_success_logs_nothing(tmp_path, monkeypatch, caplog):
    mod = _load(tmp_path, monkeypatch, 'echo "{}"\n')
    with caplog.at_level(logging.WARNING, logger="decky-test"):
        code, out, _ = asyncio.run(mod._run("status", "--json"))
    assert code == 0 and out.strip() == "{}"
    assert not caplog.records


def test_failure_logged_again_after_recovery(tmp_path, monkeypatch, caplog):
    mod = _load(tmp_path, monkeypatch, 'echo oops >&2\nexit 1\n')
    with caplog.at_level(logging.WARNING, logger="decky-test"):
        asyncio.run(mod._run("volume", "game", "50"))
        mod._logged(("volume",), 0, "", "")          # a success in between
        asyncio.run(mod._run("volume", "game", "50"))
    assert sum("oops" in r.getMessage() for r in caplog.records) == 2
