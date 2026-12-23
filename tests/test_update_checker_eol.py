# Copyright (C) 2026 loteran
# SPDX-License-Identifier: GPL-3.0-or-later
"""PPA that can no longer serve a retired Ubuntu series: detection and wording."""
import gzip
import urllib.error
from datetime import date, datetime, timedelta, timezone

import pytest

import arctis_sound_manager.update_checker as uc

CSV = (
    "version,codename,series,created,release,eol,eol-server,eol-esm\n"
    "24.04 LTS,Noble Numbat,noble,2023-10-26,2024-04-25,2029-05-31,2029-05-31,2034-04-25\n"
    "25.10,Questing Quokka,questing,2025-04-17,2025-10-09,2026-07-09\n"
    "99.04,Future Fox,future,2090-01-01,2090-04-01,2095-01-01\n"
)

PACKAGES = (
    "Package: other\nVersion: 9.9.9-1\n\n"
    "Package: arctis-sound-manager\nVersion: 1.7.18-1~noble1\nArchitecture: all\n\n"
    "Package: arctis-sound-manager\nVersion: 1.7.19-1~noble1\nArchitecture: all\n"
)


@pytest.fixture(autouse=True)
def _reset():
    uc.reset_ppa_stuck_cache()
    yield
    uc.reset_ppa_stuck_cache()


def _osr(tmp_path, text):
    p = tmp_path / "os-release"
    p.write_text(text)
    return p


def test_os_release_ubuntu(tmp_path):
    p = _osr(tmp_path, 'ID=ubuntu\nVERSION_CODENAME=noble\nUBUNTU_CODENAME=noble\n')
    assert uc.ubuntu_codename(p) == "noble"


def test_os_release_mint_uses_ubuntu_codename(tmp_path):
    p = _osr(tmp_path, 'ID=linuxmint\nID_LIKE="ubuntu debian"\nVERSION_CODENAME=wilma\nUBUNTU_CODENAME=noble\n')
    assert uc.ubuntu_codename(p) == "noble"


def test_os_release_not_ubuntu(tmp_path):
    assert uc.ubuntu_codename(_osr(tmp_path, "ID=arch\nID_LIKE=\n")) is None
    assert uc.ubuntu_codename(_osr(tmp_path, "ID=debian\nVERSION_CODENAME=bookworm\n")) is None
    assert uc.ubuntu_codename(tmp_path / "missing") is None


def test_eol_past_future_missing(tmp_path):
    csv = tmp_path / "ubuntu.csv"
    csv.write_text(CSV)
    today = date(2026, 12, 16)
    assert uc.series_is_eol("questing", today, csv) is True
    assert uc.series_is_eol("noble", today, csv) is False
    assert uc.series_is_eol("future", today, csv) is False
    assert uc.series_is_eol("unknown", today, csv) is None
    assert uc.series_is_eol("questing", today, tmp_path / "nope.csv") is None
    assert uc._series_label("questing", csv) == "Ubuntu 25.10"
    assert uc._series_label("noble", csv) == "Ubuntu 24.04"
    assert uc._series_label("zzz", csv) == "Ubuntu zzz"


def test_parse_packages_takes_newest_and_strips_suffix():
    assert uc.parse_ppa_packages(PACKAGES) == "1.7.19"
    assert uc.parse_ppa_packages("Package: other\nVersion: 1.0\n") is None


class _Resp:
    def __init__(self, data): self._d = data
    def read(self): return self._d
    def __enter__(self): return self
    def __exit__(self, *a): return False


def test_fetch_ppa_version(monkeypatch):
    monkeypatch.setattr(uc.urllib.request, "urlopen",
                        lambda *a, **k: _Resp(gzip.compress(PACKAGES.encode())))
    assert uc.fetch_ppa_version("noble") == "1.7.19"

    def _404(*a, **k):
        raise urllib.error.HTTPError("u", 404, "nf", {}, None)
    monkeypatch.setattr(uc.urllib.request, "urlopen", _404)
    assert uc.fetch_ppa_version("oracular") == ""

    def _500(*a, **k):
        raise urllib.error.HTTPError("u", 500, "err", {}, None)
    monkeypatch.setattr(uc.urllib.request, "urlopen", _500)
    assert uc.fetch_ppa_version("noble") is None

    def _down(*a, **k):
        raise OSError("offline")
    monkeypatch.setattr(uc.urllib.request, "urlopen", _down)
    assert uc.fetch_ppa_version("noble") is None


NOW = datetime(2026, 12, 16, tzinfo=timezone.utc)


def _ago(days):
    return (NOW - timedelta(days=days)).isoformat().replace("+00:00", "Z")


def test_cannot_deliver_version_compare_and_grace():
    # PPA behind, release old enough -> stuck
    assert uc.ppa_cannot_deliver("q", "1.7.19", _ago(10), NOW, ppa_version="1.2.8") is True
    # PPA up to date -> fine
    assert uc.ppa_cannot_deliver("q", "1.7.19", _ago(10), NOW, ppa_version="1.7.19") is False
    # missing series dir -> stuck
    assert uc.ppa_cannot_deliver("q", "1.7.19", _ago(10), NOW, ppa_version="") is True
    # within grace period -> never stuck
    assert uc.ppa_cannot_deliver("q", "1.7.19", _ago(1), NOW, ppa_version="1.2.8") is False
    # unknown release date -> conservative
    assert uc.ppa_cannot_deliver("q", "1.7.19", None, NOW, ppa_version="1.2.8") is False


def test_network_error_is_not_stuck(monkeypatch):
    monkeypatch.setattr(uc, "fetch_ppa_version", lambda c: None)
    assert uc.ppa_cannot_deliver("noble", "1.7.19", _ago(10), NOW) is False


def _patch_system(monkeypatch, tmp_path, osrelease, csv=CSV):
    monkeypatch.setattr(uc, "_OS_RELEASE", _osr(tmp_path, osrelease))
    f = tmp_path / "ubuntu.csv"
    if csv is not None:
        f.write_text(csv)
    monkeypatch.setattr(uc, "_UBUNTU_CSV", f)


def test_stuck_by_eol_offline_and_command_switched(monkeypatch, tmp_path):
    _patch_system(monkeypatch, tmp_path, "ID=ubuntu\nVERSION_CODENAME=questing\n")
    monkeypatch.setattr(uc, "installed_package_name", lambda m: "arctis-sound-manager")
    info = uc.ppa_stuck_info(allow_network=False)
    assert info is not None and info.reason == "eol" and info.series_label == "Ubuntu 25.10"
    cmd = uc.package_manager_command(uc.InstallMethod.APT)
    assert "_all" in cmd and "apt upgrade" not in cmd and "asm-setup" in cmd


def test_supported_series_unchanged(monkeypatch, tmp_path):
    _patch_system(monkeypatch, tmp_path, "ID=ubuntu\nVERSION_CODENAME=noble\n")
    monkeypatch.setattr(uc, "installed_package_name", lambda m: "arctis-sound-manager")
    assert uc.ppa_stuck_info(allow_network=False) is None
    assert uc.package_manager_command(uc.InstallMethod.APT) == \
        "sudo apt update && sudo apt upgrade arctis-sound-manager && asm-setup"


def test_non_ubuntu_never_stuck(monkeypatch, tmp_path):
    _patch_system(monkeypatch, tmp_path, "ID=debian\nVERSION_CODENAME=bookworm\n")
    called = []
    monkeypatch.setattr(uc, "fetch_ppa_version", lambda c: called.append(c))
    assert uc.ppa_stuck_info("1.7.19", _ago(10)) is None
    assert not called


def test_stuck_by_ppa_signal_when_no_csv(monkeypatch, tmp_path):
    _patch_system(monkeypatch, tmp_path, "ID=ubuntu\nVERSION_CODENAME=questing\n", csv=None)
    monkeypatch.setattr(uc, "fetch_ppa_version", lambda c: "1.2.8")
    monkeypatch.setattr(uc, "datetime", type("D", (datetime,), {"now": classmethod(lambda c, tz=None: NOW)}))
    info = uc.ppa_stuck_info("1.7.19", _ago(10))
    assert info is not None and info.reason == "ppa"
    assert info.series_label == "Ubuntu questing"


def test_network_down_falls_back_without_caching_unknown(monkeypatch, tmp_path):
    _patch_system(monkeypatch, tmp_path, "ID=ubuntu\nVERSION_CODENAME=noble\n")
    monkeypatch.setattr(uc, "fetch_ppa_version", lambda c: None)
    assert uc.ppa_stuck_info("1.7.19", _ago(10)) is None
    monkeypatch.setattr(uc, "fetch_ppa_version", lambda c: "1.2.8")
    # the earlier "no" was a definite answer for this session (cached)
    assert uc.ppa_stuck_info("1.7.19", _ago(10)) is None
