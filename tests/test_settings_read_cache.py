import os
import time

import pytest

from arctis_sound_manager import settings as S


@pytest.fixture
def gfile(tmp_path, monkeypatch):
    monkeypatch.setattr(S, 'SETTINGS_FOLDER', tmp_path)
    S._YAML_CACHE.clear()
    f = tmp_path / 'general_settings.yaml'
    f.write_text('pipewire_quantum: 1024\n')
    old = time.time() - 60
    os.utime(f, (old, old))
    return f


@pytest.fixture
def parses(monkeypatch):
    calls = []
    orig = S._load_yaml_with_backup

    def spy(path, *, logger):
        calls.append(path)
        return orig(path, logger=logger)

    monkeypatch.setattr(S, '_load_yaml_with_backup', spy)
    return calls


def test_unchanged_file_parsed_once(gfile, parses):
    for _ in range(5):
        S.GeneralSettings.read_from_file()
    assert len(parses) == 1


def test_content_change_reparses(gfile, parses):
    S.GeneralSettings.read_from_file()
    gfile.write_text('pipewire_quantum: 2048\n')
    old = time.time() - 30
    os.utime(gfile, (old, old))
    assert S.GeneralSettings.read_from_file().pipewire_quantum == 2048
    assert len(parses) == 2


def test_mtime_only_change_reparses(gfile, parses):
    S.GeneralSettings.read_from_file()
    t = time.time() - 30
    os.utime(gfile, (t, t))
    S.GeneralSettings.read_from_file()
    assert len(parses) == 2


def test_inode_change_same_size_and_mtime_reparses(gfile, parses, tmp_path):
    S.GeneralSettings.read_from_file()
    st = os.stat(gfile)
    other = tmp_path / 'other'
    other.write_text('pipewire_quantum: 2048\n')  # same size
    os.utime(other, ns=(st.st_atime_ns, st.st_mtime_ns))
    other.replace(gfile)
    assert S.GeneralSettings.read_from_file().pipewire_quantum == 2048
    assert len(parses) == 2


def test_returned_objects_independent(gfile):
    a = S.GeneralSettings.read_from_file()
    a.oled_display_order.append('zzz')
    a.pipewire_quantum = 0
    b = S.GeneralSettings.read_from_file()
    assert b.pipewire_quantum == 1024
    assert 'zzz' not in b.oled_display_order


def test_in_process_write_invalidates(gfile, parses):
    gs = S.GeneralSettings.read_from_file()
    gs.pipewire_quantum = 2048
    gs.write_to_file()
    assert S._YAML_CACHE.get(gfile) is None
    assert S.GeneralSettings.read_from_file().pipewire_quantum == 2048


def test_recent_mtime_not_trusted(gfile, parses):
    os.utime(gfile, None)  # now
    S.GeneralSettings.read_from_file()
    S.GeneralSettings.read_from_file()
    assert len(parses) == 2


def test_corrupt_file_not_cached(gfile, parses):
    gfile.write_text('a: [unclosed\n')
    old = time.time() - 60
    os.utime(gfile, (old, old))
    S.GeneralSettings.read_from_file()
    assert (gfile.parent / 'general_settings.yaml.broken').exists()
    assert gfile not in S._YAML_CACHE
    gfile.write_text('pipewire_quantum: 2048\n')
    os.utime(gfile, (old, old))
    assert S.GeneralSettings.read_from_file().pipewire_quantum == 2048


def test_missing_file_defaults(gfile):
    gfile.unlink()
    assert S.GeneralSettings.read_from_file() is not None
