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


def test_calls_serialised_until_first_one_went_through(tmp_path, monkeypatch):
    """#467: on a stopped distrobox container, parallel wrappers race on one
    fifo. Until a call has succeeded, they must not overlap."""
    marker = tmp_path / "busy"
    log = tmp_path / "overlap"
    mod = _load(tmp_path, monkeypatch,
                f'if [ -e {marker} ]; then echo overlap >> {log}; fi\n'
                f'touch {marker}; sleep 0.3; rm -f {marker}\necho "{{}}"\n')

    async def three():
        return await asyncio.gather(*(mod._run(a, "--json") for a in ("status", "preset", "route")))

    results = asyncio.run(three())
    assert all(code == 0 for code, _, _ in results)
    assert mod._cli_ready is True
    # The first call ran alone; the two after it may overlap each other.
    assert not log.exists() or log.read_text().count("overlap") <= 1


def test_failed_container_start_keeps_serialising(tmp_path, monkeypatch):
    mod = _load(tmp_path, monkeypatch, 'echo "Container Setup Failure!" >&2\nexit 1\n')
    asyncio.run(mod._run("status", "--json"))
    assert mod._cli_ready is False


# distrobox 2.0's exported wrapper: exit code flattened to 1, one line added.
_DBX2 = ('echo "asm-cli: daemon unreachable" >&2\n'
         'echo "2026/12/28 13:17:21 failed to execute enter command: failed to enter the '
         'container: error running the interactive command :exit status 3" >&2\nexit 1\n')


def test_distrobox_2_does_not_hide_asm_clis_error(tmp_path, monkeypatch):
    mod = _load(tmp_path, monkeypatch, _DBX2)
    assert asyncio.run(mod._json("status", "--json")) == (None, "asm-cli: daemon unreachable")
    assert asyncio.run(mod.Plugin().set_volume("game", 50)) == {
        "ok": False, "error": "asm-cli: daemon unreachable"}


def test_an_answer_with_exit_code_1_is_still_an_answer(tmp_path, monkeypatch):
    mod = _load(tmp_path, monkeypatch, 'echo "{}"\necho note >&2\nexit 1\n')
    assert asyncio.run(mod._json("status", "--json")) == ({}, "")
