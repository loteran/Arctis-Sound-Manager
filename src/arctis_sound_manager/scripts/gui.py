# Copyright (C) 2022 Giacomo Furlan (elegos) — original work
# Copyright (C) 2026 loteran — modifications
# SPDX-License-Identifier: GPL-3.0-or-later

import asyncio
import logging
import os
import re
import signal
import sys
from argparse import ArgumentParser

log = logging.getLogger(__name__)


_DISPLAYLESS_PLATFORMS = {'offscreen', 'minimal', 'vnc'}


def _requested_platform(argv, environ) -> str:
    """Qt platform name asked for by ``-platform`` on argv, else the env var."""
    for i, arg in enumerate(argv):
        if arg in ('-platform', '--platform') and i + 1 < len(argv):
            return argv[i + 1]
        for prefix in ('-platform=', '--platform='):
            if arg.startswith(prefix):
                return arg[len(prefix):]
    return environ.get('QT_QPA_PLATFORM', '')


def _check_display_or_exit(argv=None) -> None:
    """Refuse to start cleanly on a system with no graphical session.

    Without DISPLAY or WAYLAND_DISPLAY, Qt aborts with an opaque XCB error
    and a giant traceback. We pre-check and emit a focused message instead,
    so users running the GUI from SSH, a TTY, or a too-early autostart hook
    know exactly what's wrong and how to fix it.
    """
    if os.environ.get('DISPLAY') or os.environ.get('WAYLAND_DISPLAY'):
        return
    platform = _requested_platform(sys.argv[1:] if argv is None else argv,
                                   os.environ)
    # "offscreen:foo=bar;..." carries plugin options after a colon.
    if platform.split(';')[0].split(':')[0] in _DISPLAYLESS_PLATFORMS:
        return
    sys.stderr.write(
        "asm-gui: cannot start — no graphical session is active.\n"
        "\n"
        "Neither $DISPLAY (X11 / XLibre / Xorg) nor $WAYLAND_DISPLAY (Wayland)\n"
        "is set in this shell. asm-gui needs a running desktop session.\n"
        "\n"
        "Common causes:\n"
        "  1. Launched from a TTY or SSH without display forwarding.\n"
        "     Open a terminal inside your desktop session, or use ssh -X.\n"
        "  2. Autostart fired before the compositor was ready (typical on\n"
        "     minimal WMs like i3/openbox/XLibre on Artix + dinit).\n"
        "     Re-login, or run `asm-gui --systray &` once the WM is up.\n"
        "  3. asm-setup has not been run yet — run it from your desktop\n"
        "     session to configure autostart and PipeWire configs.\n"
        "\n"
        "Headless/CI only: set QT_QPA_PLATFORM=offscreen.\n"
    )
    sys.exit(2)


def _xcb_cursor_help(environ=os.environ, find_library=None) -> str | None:
    """The advice to print when Qt is about to abort on a missing libxcb-cursor.

    Qt >= 6.5 refuses to load its xcb plugin without libxcb-cursor.so.0, and
    it does not raise: QApplication() calls abort(), so the ``except`` around
    it never runs and the menu launch just "does not open". The distro
    PySide6 packages depend on the library; a pip-installed PySide6 (the only
    option on Ubuntu 24.04 / Mint 22) does not, and a Mint 22 user hit exactly
    that. Only checked when Qt will actually pick xcb — a Wayland session
    never loads it.
    """
    platform = environ.get('QT_QPA_PLATFORM', '').split(';')[0].split(':')[0]
    if platform and platform != 'xcb':
        return None
    if not platform and environ.get('WAYLAND_DISPLAY'):
        return None
    if find_library is None:
        import ctypes.util
        find_library = ctypes.util.find_library
    if find_library('xcb-cursor'):
        return None
    return (
        "asm-gui: cannot start — libxcb-cursor0 is missing.\n"
        "Qt needs it to open a window on X11. Install it, then start ASM again:\n"
        "      Debian/Ubuntu/Mint : sudo apt install libxcb-cursor0\n"
        "      Fedora/Nobara      : sudo dnf install xcb-util-cursor\n"
        "      Arch/Cachy         : sudo pacman -S xcb-util-cursor\n"
    )


_QT_ABI_VERSION_RE = re.compile(r"QtPrivate_(\d+)_(\d+)(?:_(\d+))?")
_MISSING_MODULE_RE = re.compile(r"No module named '(PySide6[\w.]*)'")


def _qt_import_help(exc: ImportError) -> str:
    """The advice to print when PySide6 will not import.

    Two unrelated failures land in the same ``except`` and they have opposite
    fixes, which is why this is worth telling apart rather than printing one
    paragraph for both:

    - **The Qt libraries are missing.** Nothing to load. Installing the
      platform plugin is the fix, and that is the message this function has
      always printed.
    - **They are present but were built against a different Qt.** The loader
      finds the library, then fails on a symbol: ``undefined symbol:
      _ZN14QObjectPrivateC2E16QtPrivate_6_11_2, version Qt_6_PRIVATE_API``.
      PySide6 is compiled against Qt's private ABI, so the two must be the
      *same* version, not merely both installed. Installing more packages
      changes nothing here — a user reported doing exactly that, and reasonably
      concluded the app was broken.

    On a rolling distro the second one is almost always a partial upgrade
    (``pacman -S <one package>`` rather than ``-Syu``), or a pip-installed
    PySide6 in ~/.local shadowing the distro one it does not match.
    """
    text = str(exc)

    # A third case: the Python module itself is absent, not the Qt
    # libraries under it. Ubuntu 24.04 / Mint 22 ship no python3-pyside6.*
    # at all, so pip is the only source there — the Wayland advice below
    # sent those users after a package that changes nothing.
    missing = exc.name or ""
    m = _MISSING_MODULE_RE.search(text)
    if m:
        missing = m.group(1)
    if missing == "PySide6":
        return (
            f"asm-gui: PySide6 is not installed ({exc}).\n"
            "  Ubuntu 24.04, Linux Mint 22, Pop!_OS 24.04 (no PySide6 package):\n"
            "      sudo apt install python3-pip\n"
            "      pip3 install --user --break-system-packages pyside6\n"
            "  Ubuntu 25.04+, Debian 13 : sudo apt install python3-pyside6.qtwidgets\n"
            "  Fedora/Nobara : sudo dnf install python3-pyside6\n"
            "  Arch/Cachy    : sudo pacman -S pyside6\n"
        )
    if missing.startswith("PySide6."):
        # Debian splits PySide6 per Qt module (#163): one can be missing
        # while the rest import fine.
        package = "python3-pyside6." + missing.split(".", 1)[1].lower()
        return (
            f"asm-gui: a PySide6 module is missing ({exc}).\n"
            f"  Debian/Ubuntu : sudo apt install {package}\n"
        )

    if "undefined symbol" not in text:
        return (
            f"asm-gui: failed to import PySide6 ({exc}).\n"
            "  - On Wayland-only distros, install the platform plugin:\n"
            "      Fedora/Nobara : sudo dnf install qt6-qtwayland\n"
            "      Arch/Cachy    : sudo pacman -S qt6-wayland\n"
            "      Debian/Ubuntu : sudo apt install qt6-wayland\n"
            "  - On X11, install qt6-base / python3-pyside6.qtwidgets.\n"
        )

    wanted = ""
    m = _QT_ABI_VERSION_RE.search(text)
    if m:
        wanted = ".".join(part for part in m.groups() if part)

    out = [
        f"asm-gui: PySide6 and Qt6 do not match ({exc}).\n",
        "\n",
        "PySide6 loaded, then failed on a Qt symbol: it was built against a\n",
    ]
    out.append(
        f"different Qt6 than the one installed (it wants Qt {wanted}).\n" if wanted
        else "different Qt6 than the one installed.\n"
    )
    out += [
        "Installing extra Qt packages will NOT fix this — the two have to be\n",
        "the same version.\n",
        "\n",
        "  1. Upgrade the whole system, not single packages. A partial upgrade\n",
        "     is the usual cause:\n",
        "      Arch/Cachy    : sudo pacman -Syu\n",
        "      Fedora/Nobara : sudo dnf upgrade\n",
        "      Debian/Ubuntu : sudo apt update && sudo apt full-upgrade\n",
        "\n",
        "  2. If it persists, check you are not running a pip copy of PySide6\n",
        "     on top of the distro one:\n",
        "      python -c 'import PySide6; print(PySide6.__file__)'\n",
        "     A path under ~/.local means pip's copy is shadowing the packaged\n",
        "     one. Remove it: pip uninstall pyside6 pyside6-essentials\n",
    ]
    return "".join(out)


def _import_qt_or_exit():
    """Import PySide6, telling a missing Qt apart from a mismatched one.

    See :func:`_qt_import_help` for why those two need different advice.
    """
    try:
        from PySide6.QtCore import QTimer
        from PySide6.QtNetwork import QLocalServer, QLocalSocket
        from PySide6.QtWidgets import QApplication, QDialog
        return QTimer, QLocalServer, QLocalSocket, QApplication, QDialog
    except ImportError as e:
        help_text = _qt_import_help(e)
        sys.stderr.write(help_text)
        _notify_desktop("Arctis Sound Manager cannot start", help_text)
        sys.exit(3)


def _notify_desktop(title: str, body: str) -> None:
    """Best-effort desktop notification, for failures before Qt exists.

    Launched from the menu, stderr goes nowhere: the app just "does not
    open" and the user has nothing to report. notify-send needs no Qt.
    """
    import shutil
    import subprocess

    notify_send = shutil.which("notify-send")
    if not notify_send:
        return
    try:
        subprocess.run([notify_send, "--urgency=critical", "--app-name=asm-gui", title, body],
                       timeout=5, check=False,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        pass


from arctis_sound_manager.runtime_staleness import (  # noqa: E402
    GUI_RESTART_COMMAND,
    GUI_SERVER_NAME,
)

_SERVER_NAME = GUI_SERVER_NAME

# Basename of the installed desktop entry, without ".desktop". This is the
# identity the XDG portals key their per-application state to — see where it is
# applied in main().
DESKTOP_ENTRY_NAME = "ArctisManager"


def hand_off_to_running_instance(local_socket_cls, message: bytes,
                                 reply_timeout_ms: int = 5000) -> bool:
    """Give *message* to the instance that already owns this session.

    Returns True when there was one — the caller must then exit without
    starting a GUI of its own.

    A connection that gets *accepted* is proof enough that another instance is
    there: connecting to a Unix socket no process listens on is refused, it
    does not hang. So once we are connected we hand the command over and get
    out of the way, however long the reply takes.

    Waiting for "ok" is only about how quickly it was picked up. The command is
    already sitting in the socket buffer, and the running instance reads it
    once it catches up, whether or not we are still there to hear it.
    """
    socket = local_socket_cls()
    socket.connectToServer(_SERVER_NAME)
    if not socket.waitForConnected(1500):
        return False
    socket.write(message)
    socket.flush()
    socket.waitForBytesWritten(1000)
    socket.waitForReadyRead(reply_timeout_ms)
    socket.disconnectFromServer()
    return True


def claim_instance_server(local_server_cls, local_socket_cls, message: bytes):
    """Listen on the single-instance socket as the instance that owns it.

    Returns the listening server, or None when another instance won the race
    and has been handed *message* instead — the caller must then exit.

    listen() first, and reach for ``removeServer()`` only once it has refused.
    removeServer() unlinks the socket file whether or not somebody is listening
    on it, so calling it up front is how a live instance loses its socket to a
    launch that raced it — and how the session ends up with two GUIs.
    """
    server = local_server_cls()
    if server.listen(_SERVER_NAME):
        return server
    # Refused: either a live instance claimed the name in the moment between
    # our connect being refused and now, or the file was left behind by an
    # instance that was killed. Ask before assuming the second one.
    if hand_off_to_running_instance(local_socket_cls, message):
        return None
    local_server_cls.removeServer(_SERVER_NAME)
    if not server.listen(_SERVER_NAME):
        log.warning(
            "Could not listen on the single-instance socket (%s) — a later "
            "launch will not be able to reach this window.",
            server.errorString(),
        )
    return server


def main():
    parser = ArgumentParser()
    parser.add_argument('--systray', action='store_true',
                        help='Start systray without opening window (for autostart at login)')
    parser.add_argument('--verbose', '-v', action='count', default=0, help='Increase verbosity (up to -vvvv)')
    parser.add_argument('--no-enforce-systemd', action='store_true', help='Do not enforce systemd unit')
    parser.add_argument('--restart', action='store_true',
                        help='Ask the running GUI to restart on the code now on disk '
                             '(used by package upgrades); starts nothing if none is running')
    parser.add_argument('url', nargs='?', default=None,
                        help='arctis-asm:// URL to handle (invoked by xdg-open)')
    args = parser.parse_args()

    # Before Qt is even imported: this runs from a package scriptlet as the
    # user, with no display to open. Exit 1 when no GUI answered so a human
    # at the prompt can tell "restarted" from "nothing was running".
    if args.restart:
        from arctis_sound_manager.runtime_staleness import request_gui_restart
        sys.exit(0 if request_gui_restart() else 1)

    # Activity counters for the bug report's behaviour check (in memory only).
    from arctis_sound_manager import watch
    watch.install('gui')

    # Default base level depends on -v flags (CRITICAL→…→DEBUG), but ARCTIS_LOG_LEVEL
    # always wins so users can crank verbosity for bug reports without restarting the GUI.
    base_level = logging.CRITICAL
    for _ in range(args.verbose):
        base_level -= 10
    if base_level < logging.DEBUG:
        base_level = logging.DEBUG

    from arctis_sound_manager.log_setup import resolve_level
    log_level = resolve_level(default=base_level)
    logging.basicConfig(level=log_level, format='%(name)20s %(levelname)8s | %(message)s')

    _check_display_or_exit()
    QTimer, QLocalServer, QLocalSocket, QApplication, QDialog = _import_qt_or_exit()

    xcb_help = _xcb_cursor_help()
    if xcb_help:
        sys.stderr.write(xcb_help)
        _notify_desktop("Arctis Sound Manager cannot start", xcb_help)
        sys.exit(4)

    from arctis_sound_manager.bug_reporter import read_crash_report, write_crash_report
    from arctis_sound_manager.gui.systray_app import QSystrayApp
    from arctis_sound_manager.systemd import ensure_systemd_unit

    try:
        app = QApplication(sys.argv)
    except Exception as e:
        sys.stderr.write(
            f"asm-gui: QApplication() failed to initialize ({e}).\n"
            "  - Check that the Qt platform plugin matches your session "
            "(WAYLAND_DISPLAY → wayland, DISPLAY → xcb).\n"
            "  - Try forcing a backend: QT_QPA_PLATFORM=xcb asm-gui\n"
        )
        sys.exit(4)

    # ── Desktop identity ──────────────────────────────────────────────────────
    #
    # The portals identify an application by its desktop entry, and Qt only
    # reports one when it is told which. Without this the session ran as app id
    # "" — KDE logged "Could not register app ID: App info not found for ''" —
    # and both portal features that key their state to the app id failed
    # silently:
    #
    #   * ScreenCast restore tokens are stored per app, so the token saved
    #     after every capture never restored: the screen picker appeared on
    #     every single clip, forever, instead of once.
    #   * GlobalShortcuts binds per app, so the shortcut was granted by the
    #     user and then never routed back — Alt+F did nothing at all.
    #
    # The name must match the installed entry (ArctisManager.desktop) with no
    # extension; anything else is as good as none.
    app.setDesktopFileName(DESKTOP_ENTRY_NAME)
    app.setApplicationName("Arctis Sound Manager")

    # ── Crash handler ─────────────────────────────────────────────────────────
    def _gui_crash_handler(exc_type, exc_value, exc_tb):
        write_crash_report(exc_type, exc_value, exc_tb, source='gui')
        sys.__excepthook__(exc_type, exc_value, exc_tb)
    sys.excepthook = _gui_crash_handler

    # ── Single-instance guard ──────────────────────────────────────────────────
    # This used to give up after 500 ms of silence, delete the socket file and
    # start a second full GUI. At login that is exactly what happens: the first
    # instance starts listening immediately but does not reach its event loop
    # until the tray, D-Bus and PipeWire setup are done, several seconds later.
    # The second launch — the systemd user unit and the desktop entry (or the
    # desktop's session restore) fire within a second of each other — connected,
    # heard nothing back, took the socket away and ran a whole second GUI
    # alongside the first. Two windows opening one after the other, two tray
    # icons, both driving the same daemon.
    if args.url:
        msg = b"url:" + args.url.encode()
    else:
        msg = b"show" if not args.systray else b"alive"
    if hand_off_to_running_instance(QLocalSocket, msg):
        return

    # ── First instance: start systray + IPC server ────────────────────────────
    server = claim_instance_server(QLocalServer, QLocalSocket, msg)
    if server is None:
        return

    app.setQuitOnLastWindowClosed(False)
    q_object = QSystrayApp(app, log_level)

    def _on_new_connection():
        conn = server.nextPendingConnection()
        if conn:
            conn.waitForReadyRead(300)
            data = bytes(conn.readAll())
            conn.write(b"ok")
            conn.flush()
            conn.waitForBytesWritten(300)
            conn.disconnectFromServer()
            if data == b"show":
                q_object.open_main_window()
            elif data.startswith(b"url:"):
                url = data[4:].decode(errors="replace")
                q_object.import_preset_url(url)
            elif data == GUI_RESTART_COMMAND:
                # A package upgrade just landed (asm-gui --restart from its
                # scriptlet). Same exec as the staleness poll, without the
                # up-to-a-minute wait — and without depending on the poll.
                q_object.restart_on_new_code("asked to by the package upgrade")

    server.newConnection.connect(_on_new_connection)

    # ── Startup dialogs: one at a time, and in front ─────────────────────────
    # Every dialog below is created without a parent — at 300ms the main window
    # may not exist yet — and an unparented dialog is exactly what KDE/Wayland
    # and GNOME hand to focus-stealing prevention: it opens *behind* the main
    # window. ASM then looks completely frozen, because it is waiting on a
    # modal nobody can see. Two people reported that as their first contact
    # with ASM (discussion #17), one of them force-killing the GUI over it.
    #
    # Two things were wrong. The dialogs never asked for the foreground, and
    # they were scheduled to collide: exec() runs a nested event loop, so the
    # other timers keep firing while one is up, and the udev (2500ms) and deps
    # (2500ms) dialogs stack modals on top of whatever is already open.
    #
    # So: queue them, run one at a time, and raise each one once it is mapped
    # (raise_() before the window exists does nothing, hence the 0ms timer
    # firing from inside exec()'s own loop).
    _dialog_queue: list = []
    _dialog_busy: list = []

    def _exec_foreground(dlg) -> int:
        def _to_front() -> None:
            dlg.raise_()
            dlg.activateWindow()
        QTimer.singleShot(0, _to_front)
        return dlg.exec()

    def _drain_dialogs() -> None:
        if _dialog_busy:
            return
        _dialog_busy.append(True)
        try:
            while _dialog_queue:
                _dialog_queue.pop(0)()
        finally:
            _dialog_busy.clear()

    def _queue_dialog(delay_ms: int, show) -> None:
        """Show `show` after delay_ms, once every earlier dialog is closed."""
        def _due() -> None:
            _dialog_queue.append(show)
            _drain_dialogs()
        QTimer.singleShot(delay_ms, _due)

    # ── First-run setup (pipx installs that never ran asm-setup) ──────────────
    # Distro packages (deb/rpm/AUR) install /etc/xdg/autostart/asm-first-run.desktop
    # which auto-runs asm-setup on first login. Pipx installs don't get that, so
    # the user has to either run asm-setup manually OR end up with broken audio.
    # Detect the missing flag and trigger setup from inside the GUI itself.
    from pathlib import Path as _Path
    setup_done_flag = _Path.home() / ".config" / "arctis_manager" / ".setup_done"
    setup_was_missing = not setup_done_flag.exists()
    if setup_was_missing:
        from arctis_sound_manager.gui.first_run_dialog import FirstRunDialog
        def _first_run():
            _exec_foreground(FirstRunDialog())
        _queue_dialog(300, _first_run)

    # ── Crash report from previous session ────────────────────────────────────
    crash = read_crash_report()
    if crash:
        from arctis_sound_manager.gui.report_dialog import ReportBugDialog
        def _show_crash():
            _exec_foreground(ReportBugDialog(traceback_str=crash.get('traceback'), is_crash=True))
        _queue_dialog(1500, _show_crash)

    # ── udev rules check ──────────────────────────────────────────────────────
    # Run AFTER the first-run dialog has had time to install rules (delay 2500ms
    # vs 300ms for first-run). On a normal launch (setup already done), this
    # fires at 500ms as before.
    from arctis_sound_manager.udev_checker import get_udev_rules_status
    udev_delay_ms = 2500 if setup_was_missing else 500
    def _check_udev():
        status = get_udev_rules_status()
        if status == 'ok':
            return
        if status == 'missing':
            from arctis_sound_manager.gui.udev_dialog import UdevRulesDialog
            _exec_foreground(UdevRulesDialog())
        elif status == 'outdated':
            # Rules file exists but new device YAMLs added PIDs not yet in it.
            # Silently re-write — one pkexec prompt from the OS, no Qt dialog.
            import shutil
            import subprocess
            cli = shutil.which('asm-cli')
            if cli:
                subprocess.run([cli, 'udev', 'write-rules', '--force', '--reload'], check=False)
            else:
                from arctis_sound_manager.gui.udev_dialog import UdevRulesDialog
                _exec_foreground(UdevRulesDialog())
    _queue_dialog(udev_delay_ms, _check_udev)

    # ── Telemetry consent (first launch only) ─────────────────────────────────
    from arctis_sound_manager.telemetry import get_consent, set_consent
    if get_consent() is None:
        from arctis_sound_manager.gui.telemetry_dialog import TelemetryConsentDialog
        def _ask_telemetry():
            set_consent(_exec_foreground(TelemetryConsentDialog()) == QDialog.Accepted)
        _queue_dialog(2000, _ask_telemetry)

    # ── System deps self-healing dialog (Phase 4 of ASM_PLAN_DEPS_CHECK) ──
    # Re-runs the system_deps_checker registry shared with --verify-setup;
    # if any BLOCKING or DEGRADED dep is missing, offers a one-click pkexec
    # install per matching distro. The OPTIONAL `gh` CLI never triggers
    # the dialog. Skip-marker written by the user is honoured so we don't
    # nag on every launch — it expires automatically on ASM upgrade.
    def _check_deps():
        from arctis_sound_manager.gui.system_deps_dialog import (
            SystemDepsDialog, should_show_dialog,
        )
        if should_show_dialog():
            _exec_foreground(SystemDepsDialog())
    _queue_dialog(2500, _check_deps)

    # -- Preset sync (new Sonar presets added since install) ------------------
    def _general_toggle(key: str) -> bool:
        """A toggle from general_settings.yaml, True if unset or unreadable.

        The GUI process reads the shared settings file directly, the same way
        the tray reads ``systray_show_battery``: this runs before any settings
        object is around, and holding one just for a boolean is not worth it.
        """
        try:
            from arctis_sound_manager.constants import SETTINGS_FOLDER
            from ruamel.yaml import YAML
            f = SETTINGS_FOLDER / 'general_settings.yaml'
            if f.is_file():
                data = YAML(typ='safe').load(f.read_text(encoding='utf-8')) or {}
                return bool(data.get(key, True))
        except Exception:
            pass
        return True

    def _announce_new_presets_enabled() -> bool:
        """Whether to show the preset-sync dialog (setting, default True).

        The GUI process reads the shared settings file directly, the same way
        the tray reads ``systray_show_battery``: this runs before any settings
        object is around, and holding one just for a boolean is not worth it.

        Defaults to True on any error, including a missing or unreadable file.
        An announcement nobody asked to silence is a smaller problem than a
        silent one somebody did.
        """
        try:
            from arctis_sound_manager.constants import SETTINGS_FOLDER
            from ruamel.yaml import YAML
            f = SETTINGS_FOLDER / 'general_settings.yaml'
            if f.is_file():
                data = YAML(typ='safe').load(f.read_text(encoding='utf-8')) or {}
                return bool(data.get('preset_sync_announce', True))
        except Exception:
            pass
        return True

    def _announce_new_presets(filenames: list, versions: list) -> None:
        """Say what arrived, and where it came from.

        A silent download leaves people wondering whether the list grew or they
        misremembered it, so this names the presets and the SteelSeries GG
        release they were taken from. Informational only — they are already
        installed by the time this runs.

        Can be turned off with the ``preset_sync_announce`` setting (issue #228),
        for people who would rather a tray app never opened a window at them.
        The log line below is written either way, so switching the dialog off
        loses nothing: it is the only record of *which* presets arrived, since
        the dialog itself shows at most fifteen of them.
        """
        from arctis_sound_manager.i18n import I18n
        from PySide6.QtCore import Qt
        from PySide6.QtWidgets import QMessageBox

        def _pretty(f: str) -> str:
            # "Halo_ Campaign Evolved [Game].json" → "Halo_ Campaign Evolved"
            stem = f[:-5] if f.endswith(".json") else f
            return stem.rsplit(" [", 1)[0]

        names = sorted(_pretty(f) for f in filenames)
        log.info("Preset sync: %d new preset(s) available: %s",
                 len(names), ", ".join(names))

        if not _announce_new_presets_enabled():
            log.info("Preset sync: announcement disabled by preset_sync_announce.")
            return

        shown = names[:15]
        body = "\n".join(f"  • {n}" for n in shown)
        if len(names) > len(shown):
            body += "\n  " + I18n.translate("ui", "preset_sync_and_more").format(
                count=len(names) - len(shown))

        title = I18n.translate("ui", "preset_sync_title")
        header = I18n.translate("ui", "preset_sync_body").format(count=len(names))
        if versions:
            header += "\n" + I18n.translate("ui", "preset_sync_from_gg").format(
                versions=", ".join(versions))

        def _show() -> None:
            box = QMessageBox()
            box.setWindowTitle(title)
            box.setText(header)
            box.setInformativeText(body)
            box.setIcon(QMessageBox.Information)
            box.setStandardButtons(QMessageBox.Ok)
            # show() does not block, so the local name is the only thing holding
            # the dialog: without this it is garbage-collected on return and the
            # window vanishes before anyone sees it. Qt frees it on close.
            box.setAttribute(Qt.WA_DeleteOnClose)
            _announce_new_presets._box = box
            box.show()
            box.raise_()
            box.activateWindow()

        # The signal is emitted from PresetSyncWorker's thread, and this is a
        # plain function rather than a QObject slot — so Qt would run it right
        # there, building a widget outside the GUI thread. Hand it back to the
        # GUI thread by giving singleShot a context object that lives in it.
        QTimer.singleShot(0, q_object, _show)

    def _sync_presets():
        # Off: no request to GitHub at all; bundled and already downloaded
        # presets stay where they are (#370).
        if not _general_toggle('preset_sync_enabled'):
            log.info("Preset sync: disabled by preset_sync_enabled.")
            return
        from arctis_sound_manager.preset_sync import PresetSyncWorker
        # force=True: check on every launch, not once a day. New Sonar preset
        # packs land at unpredictable times, and with the daily cache alone a
        # check that ran shortly before a batch was published left the user
        # without it until the next day, with no way to ask for one.
        w = PresetSyncWorker(force=True)
        w.new_presets_added.connect(_announce_new_presets)
        w.finished.connect(w.deleteLater)
        _sync_presets._worker = w  # prevent GC until thread finishes
        w.start()

    QTimer.singleShot(6000, _sync_presets)

    # Open the window once the event loop is running.
    if args.url:
        _url_to_handle = args.url
        QTimer.singleShot(500, lambda: q_object.import_preset_url(_url_to_handle))
    elif not args.systray:
        QTimer.singleShot(0, q_object.open_main_window)
    else:
        # Tray-only start (the autostart path). The Clips page is what binds
        # the global shortcut and arms the rolling capture, and it only
        # existed once the window had been opened — so after every login
        # Alt+F did nothing and no clip was buffered until the user happened
        # to click the tray icon. Build the window without showing it when
        # Clips is on; a second later so the tray comes up first.
        QTimer.singleShot(1000, q_object.arm_background_pages)

    if not args.no_enforce_systemd:
        ensure_systemd_unit(True)

    timer = QTimer()
    timer.timeout.connect(lambda: None)
    timer.start(500)

    def stop_app(*_) -> None:
        q_object.stop_on_signal()
        if timer.isActive():
            timer.stop()
        server.close()
        QLocalServer.removeServer(_SERVER_NAME)

    signal.signal(signal.SIGINT, stop_app)
    signal.signal(signal.SIGTERM, stop_app)

    asyncio.run(q_object.start())

    # Leave without running the interpreter's teardown. Everything that
    # matters was closed by sig_stop (capture, portal session, D-Bus, the
    # single-instance server); what remains is GObject state — GStreamer,
    # Gio proxies — whose GLib signals kept firing into Python objects
    # mid-finalisation and crashed the process in _gi on every Exit. A
    # crash there is not cosmetic: the tray icon stays registered with
    # nobody behind it, and the compositor's end of the screencast is cut.
    logging.shutdown()
    os._exit(0)


if __name__ == '__main__':
    main()
