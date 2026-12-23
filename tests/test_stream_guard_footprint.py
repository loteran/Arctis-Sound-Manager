"""Guard the footprint of the small helper processes (asm-stream-guard)."""
import subprocess
import sys


def test_stream_guard_import_stays_lean():
    code = (
        "import sys, arctis_sound_manager.scripts.stream_guard\n"
        "bad = [m for m in ('pulsectl','asyncio','dbus_next','usb','PIL','ruamel','PySide6',"
        "'arctis_sound_manager.sonar_to_pipewire','arctis_sound_manager.core') if m in sys.modules]\n"
        "print(','.join(bad))"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == ""


def test_release_freed_heap_never_raises():
    from arctis_sound_manager.pw_utils import release_freed_heap
    release_freed_heap()
