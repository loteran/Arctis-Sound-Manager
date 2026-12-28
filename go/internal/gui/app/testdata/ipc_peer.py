"""The Python side of the single-instance socket, for the Go IPC test.

    PYTHONPATH=src python3 ipc_peer.py restart          runtime_staleness.request_gui_restart()
    PYTHONPATH=src python3 ipc_peer.py handoff MSG      gui.hand_off_to_running_instance(QLocalSocket, MSG)
    PYTHONPATH=src python3 ipc_peer.py serve            a QLocalServer answering like gui.py's
                                                        _on_new_connection; prints what it read

Run with TMPDIR set to a private directory (the socket lives there).
"""
import os
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
mode = sys.argv[1]
if mode == "restart":
    from arctis_sound_manager.runtime_staleness import request_gui_restart
    print("1" if request_gui_restart() else "0")
    sys.exit(0)

from PySide6.QtCore import QCoreApplication  # noqa: E402
from PySide6.QtNetwork import QLocalServer, QLocalSocket  # noqa: E402

app = QCoreApplication([])
from arctis_sound_manager.scripts import gui  # noqa: E402

if mode == "handoff":
    print("1" if gui.hand_off_to_running_instance(QLocalSocket, sys.argv[2].encode()) else "0")
elif mode == "serve":
    server = gui.claim_instance_server(QLocalServer, QLocalSocket, b"show")
    print("listening", flush=True)
    server.waitForNewConnection(10000)
    conn = server.nextPendingConnection()
    conn.waitForReadyRead(300)
    data = bytes(conn.readAll())
    conn.write(b"ok")
    conn.flush()
    conn.waitForBytesWritten(300)
    conn.disconnectFromServer()
    print(data.decode(), flush=True)
    server.close()
